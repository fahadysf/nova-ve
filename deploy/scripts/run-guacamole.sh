#!/usr/bin/env bash
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"
ENV_FILE="${NOVA_VE_ENV_FILE:-/etc/nova-ve/backend.env}"
COMPOSE_FILE="${NOVA_VE_GUAC_COMPOSE_FILE:-${REPO_ROOT}/deploy/compose/guacamole-compose.yml}"
GUAC_PATCH_JS="${REPO_ROOT}/deploy/guacamole/nova-ve-guac-patch.js"
GUAC_FONT_DIR="${REPO_ROOT}/deploy/guacamole/fonts"

if [[ ! -f "${ENV_FILE}" ]]; then
  echo "Missing ${ENV_FILE}" >&2
  exit 1
fi

# shellcheck disable=SC1091
set -a && source "${ENV_FILE}" && set +a

if [[ -z "${GUACAMOLE_DB_PASSWORD:-}" ]]; then
  echo "GUACAMOLE_DB_PASSWORD is not set in ${ENV_FILE}" >&2
  exit 1
fi

state_dir="${GUACAMOLE_STATE_DIR:-/var/lib/nova-ve/guacamole}"
mkdir -p "${state_dir}"

# #512: one network timeout while pulling an image used to abort the whole
# install. Pull each install-time image with a bounded retry before using it,
# so transient registry/timeout failures recover instead of exiting.
# These mirror deploy/compose/guacamole-compose.yml (and the initdb image).
GUACDB_IMAGE="postgres:16-alpine"
GUACD_IMAGE="guacamole/guacd:1.6.0"
GUACAMOLE_IMAGE="guacamole/guacamole:1.6.0"
IMAGE_PULL_ATTEMPTS=3
IMAGE_PULL_DELAY=10

wait_for_container() {
  local service="$1"
  local timeout="${2:-30}"
  local start_ts
  start_ts="$(date +%s)"

  while true; do
    local container_id
    container_id="$(docker compose -f "${COMPOSE_FILE}" ps -q "${service}")"
    if [[ -n "${container_id}" ]]; then
      printf '%s\n' "${container_id}"
      return 0
    fi
    if (( "$(date +%s)" - start_ts >= timeout )); then
      return 1
    fi
    sleep 1
  done
}

wait_for_postgres() {
  local container_id="$1"
  local timeout="${2:-120}"
  local start_ts
  start_ts="$(date +%s)"

  while true; do
    if docker exec "${container_id}" pg_isready -U guacuser -d guacdb >/dev/null 2>&1; then
      return 0
    fi
    if (( "$(date +%s)" - start_ts >= timeout )); then
      return 1
    fi
    sleep 1
  done
}

pull_image_with_retry() {
  # Pull $1 unless already present, retrying transient failures (#512).
  local image="$1"
  local attempt
  if docker image inspect "${image}" >/dev/null 2>&1; then
    return 0
  fi
  for attempt in $(seq 1 "${IMAGE_PULL_ATTEMPTS}"); do
    if docker pull "${image}"; then
      return 0
    fi
    if (( attempt < IMAGE_PULL_ATTEMPTS )); then
      echo "pull ${image}: attempt ${attempt}/${IMAGE_PULL_ATTEMPTS} failed; retrying in ${IMAGE_PULL_DELAY}s" >&2
      sleep "${IMAGE_PULL_DELAY}"
    fi
  done
  echo "run-guacamole: failed to pull ${image} after ${IMAGE_PULL_ATTEMPTS} attempts; re-running is safe and will resume." >&2
  return 1
}

patch_guacamole_war() {
  # The exploded webapp lives in an ephemeral /tmp/catalina-base.* that is
  # regenerated on every container start, so patching it in place is wiped
  # by any restart. Patch the WAR so each deployment includes the client fixes.
  local container_id="$1"
  local war_path="/opt/guacamole/webapp/guacamole.war"

  local workdir
  workdir="$(mktemp -d)" || return 1
  trap 'rm -rf "${workdir}"' RETURN

  docker cp "${container_id}:${war_path}" "${workdir}/guacamole.war" || return 1

  local patch_rc=0
  python3 - "$workdir" "${GUAC_PATCH_JS}" <<'PYEOF' || patch_rc=$?
import hashlib
import re
import sys
import zipfile
from pathlib import Path

workdir, patch_js = sys.argv[1], sys.argv[2]
patch_name = "nova-ve-guac-patch.js"
tunnel_asset = "guacamole-common-js/all.min.js"
original_socket = b'new WebSocket(b+"?"+f,"guacamole")'
patched_socket = b'new WebSocket(b+"?"+f)'

# #525: the patch script is served with no Cache-Control, so browsers cache
# it heuristically. Stamp its content hash into the script tag so every
# change to the patch gets a fresh URL and no browser keeps the old copy.
patch_source = Path(patch_js).read_bytes()
patch_version = hashlib.sha256(patch_source).hexdigest()[:12]
patch_tag = f'<script src="{patch_name}?v={patch_version}"></script>'.encode()

def is_our_patch_tag(match):
    return match.group(1).startswith(patch_name.encode())

with zipfile.ZipFile(f"{workdir}/guacamole.war") as source:
    index = source.read("index.html")
    patched_index = re.sub(
        rb'<script src="([^"]*)"[^>]*></script>',
        lambda m: patch_tag if is_our_patch_tag(m) else m.group(0),
        index,
    )
    patched_index = patched_index.replace(b",target-densitydpi=medium-dpi", b"")
    patched_index = patched_index.replace(
        f'src="{tunnel_asset}"'.encode(),
        f'src="{tunnel_asset}?v=nova-ve-websocket"'.encode(),
    )
    if patch_tag not in patched_index:
        patched_index = patched_index.replace(b"</body>", patch_tag + b"</body>")

    # Guacamole accepts the tunnel without subprotocol negotiation. Some
    # network paths stall when the browser offers the named subprotocol.
    tunnel_js = source.read(tunnel_asset)
    if tunnel_js.count(original_socket) == 1:
        patched_tunnel = tunnel_js.replace(original_socket, patched_socket)
    elif original_socket not in tunnel_js and tunnel_js.count(patched_socket) == 1:
        patched_tunnel = tunnel_js
    else:
        sys.exit("Unexpected Guacamole WebSocket client in WAR")

    # Idempotence is by content: a WAR carrying an older copy of the patch
    # must be repacked, not skipped just because the entry exists.
    embedded_patch = source.read(patch_name) if patch_name in source.namelist() else None
    if patched_index == index and patched_tunnel == tunnel_js and embedded_patch == patch_source:
        sys.exit(10)

    replacements = {
        "index.html": patched_index,
        tunnel_asset: patched_tunnel,
        patch_name: patch_source,
    }
    with zipfile.ZipFile(f"{workdir}/guacamole-patched.war", "w", zipfile.ZIP_DEFLATED) as output:
        for entry in source.infolist():
            name = entry.filename
            data = replacements[name] if name in replacements else source.read(name)
            output.writestr(entry, data)
        if patch_name not in source.namelist():
            output.writestr(patch_name, patch_source)
PYEOF
  if [[ "${patch_rc}" -eq 10 ]]; then
    if docker exec "${container_id}" test -r "${war_path}"; then
      return 0
    fi
    docker exec -u 0 "${container_id}" chmod 0644 "${war_path}" || return 1
    return 3
  fi
  if [[ "${patch_rc}" -ne 0 ]]; then
    return 1
  fi

  # docker cp preserves the local file mode. Tomcat runs without root.
  chmod 0644 "${workdir}/guacamole-patched.war" || return 1
  docker cp "${workdir}/guacamole-patched.war" "${container_id}:${war_path}" || return 1
  return 3
}

install_guacd_fonts() {
  local container_id="$1"
  local target_dir="/usr/local/share/fonts/nova-ve"

  if [[ ! -d "${GUAC_FONT_DIR}" ]]; then
    echo "Missing ${GUAC_FONT_DIR}" >&2
    return 1
  fi

  docker exec -u 0 "${container_id}" sh -lc "mkdir -p '${target_dir}'"
  docker cp "${GUAC_FONT_DIR}/." "${container_id}:${target_dir}/"
  # docker cp preserves the local file mode. guacd runs without root.
  docker exec -u 0 "${container_id}" chmod -R u=rwX,go=rX "${target_dir}"
  docker exec -u 0 "${container_id}" sh -lc "fc-cache -f '${target_dir}' >/dev/null 2>&1 || fc-cache -f >/dev/null 2>&1"
}

pull_image_with_retry "${GUACDB_IMAGE}"
docker compose -f "${COMPOSE_FILE}" up -d --pull missing guacdb
guacdb_container="$(wait_for_container guacdb 30)"
schema_file="$(mktemp)"
trap 'rm -f "${schema_file}"' EXIT
if ! wait_for_postgres "${guacdb_container}" 120; then
  echo "guacdb did not become ready in time" >&2
  exit 1
fi

if [[ "$(docker exec "${guacdb_container}" psql -U guacuser -d guacdb -Atqc "select to_regclass('public.guacamole_entity')")" != "guacamole_entity" ]]; then
  pull_image_with_retry "${GUACAMOLE_IMAGE}"
  docker run --rm "${GUACAMOLE_IMAGE}" /opt/guacamole/bin/initdb.sh --postgresql > "${schema_file}"
  docker cp "${schema_file}" "${guacdb_container}":/tmp/guacdb.sql
  docker exec -i "${guacdb_container}" \
    psql -U guacuser -d guacdb -v ON_ERROR_STOP=1 -f /tmp/guacdb.sql >/dev/null
fi

pull_image_with_retry "${GUACD_IMAGE}"
docker compose -f "${COMPOSE_FILE}" up -d --pull missing
guacd_container="$(wait_for_container guacd 30)"
install_guacd_fonts "${guacd_container}"
guacamole_container="$(wait_for_container guacamole 30)"

war_rc=0
patch_guacamole_war "${guacamole_container}" || war_rc=$?
if [[ "${war_rc}" -eq 3 ]]; then
  # Freshly repacked WAR: restart the webapp so Tomcat re-explodes the
  # patched archive, then wait for it to answer again.
  echo "guacamole: WAR patched, restarting webapp to apply"
  docker compose -f "${COMPOSE_FILE}" restart guacamole >/dev/null
elif [[ "${war_rc}" -ne 0 ]]; then
  echo "guacamole: failed to patch the webapp" >&2
  exit "${war_rc}"
fi

published="$(docker compose -f "${COMPOSE_FILE}" port guacamole 8080)" || published=""
published="${published%%$'\n'*}"
if [[ ! "${published}" =~ ^.+:[0-9]+$ ]]; then
  echo "Guacamole has no published port for readiness checks. Check the compose configuration." >&2
  exit 1
fi
case "${published}" in
  0.0.0.0:*) published="127.0.0.1:${published##*:}" ;;
  '[::]:'*) published="[::1]:${published##*:}" ;;
esac

for _ in $(seq 1 60); do
  if curl --max-time 5 -fsS -o /dev/null "http://${published}/html5/"; then
    exit 0
  fi
  sleep 2
done
echo "Guacamole did not become ready at /html5/. Check the webapp container logs." >&2
exit 1
