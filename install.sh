#!/usr/bin/env bash
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
#
# nova-ve one-shot installer for fresh Ubuntu 26.04 LTS x86_64 hosts.
#
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh | sudo bash
# or:
#   wget -qO install.sh https://raw.githubusercontent.com/fahadysf/nova-ve/main/install.sh
#   sudo bash install.sh
#
# What it does (one-shot, idempotent):
#   1. Installs git + ca-certificates + curl + sudo (bootstrap dependencies).
#   2. Creates/reuses the dedicated nova-ve service user and clones
#      https://github.com/fahadysf/nova-ve.git into that user's checkout
#      (default /var/lib/nova-ve/nova-ve-git; existing legacy checkouts are
#      reused during migration).
#   3. Runs deploy/scripts/provision-ubuntu-2604.sh which:
#        - installs all OS packages: docker.io, docker-compose-v2, postgresql,
#          caddy, nodejs+npm, python3+venv, build-essential, libpq-dev, jq,
#          openssl, dnsmasq, nftables, iproute2, qemu-system-x86, qemu-utils,
#          and source-built Dynamips/uBridge runtime helpers;
#        - creates /var/lib/nova-ve/{labs,images,iourc,tmp,guacamole,runtime,www};
#        - generates random secrets into /etc/nova-ve/backend.env;
#        - bootstraps the host postgres role/db (nova/nova/novadb);
#        - bootstraps the dockerized guacamole stack (guacdb/guacd/guacamole);
#        - builds the FastAPI backend (.venv + alembic upgrade head + seed);
#        - builds the SvelteKit frontend (npm ci + vite build) into
#          /var/lib/nova-ve/www;
#        - installs the privileged network helper at /opt/nova-ve/bin/ and
#          the matching /etc/sudoers.d/nova-ve fragment (visudo-validated),
#          including NAT-Cloud forwarding/NAT/DHCP verbs;
#        - drops systemd units (nova-ve-backend, caddy) and starts them;
#        - reconciles existing NAT-Cloud bridge state after Docker restarts
#          so upgraded hosts regain DHCP, NAT, and host forwarding rules;
#        - deploys backend Docker runtime reconciliation, which adopts a
#          running same-name container or removes a stopped stale same-name
#          container before starting a Docker node;
#        - runs deploy/scripts/smoke-check.sh.
#   4. Optionally installs the side-by-side QEMU version pack (nova-ve-qemu
#      debs from GitHub Releases) under /opt/nova-ve/qemu/<version>/ —
#      the per-image emulator generations used by qemu templates (#278).
#   5. Writes nova-ve-install-summary.md into the launch directory with the
#      bootstrapped admin credentials and a map of every critical file +
#      env var on the host.
#
# Override knobs (env):
#   NOVA_VE_REPO_URL  default https://github.com/fahadysf/nova-ve.git
#   NOVA_VE_REPO_REF  default main
#   NOVA_VE_REPO_DIR      default /var/lib/nova-ve/nova-ve-git
#   NOVA_VE_SERVICE_USER  default nova-ve
#   NOVA_VE_OWNER         compatibility alias for NOVA_VE_SERVICE_USER
#   NOVA_VE_QEMU_PKGS     default 1 (install the side-by-side QEMU version
#                         pack from the nova-ve-qemu companion repo; set 0 to
#                         skip)
#   NOVA_VE_QEMU_RELEASE  default v1.0.0 (nova-ve-qemu GitHub Release tag)
#   NOVA_VE_QEMU_VERSIONS default "2.12.1 4.1.0 5.2.0 11.1.3" (which versions
#                         from the release to install)
#   NOVA_VE_SKIP_BRIDGE_CLOUD          set 1 to skip Bridge-Cloud setup
#   NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK set 1 to skip the post-reboot gateway
#                                      reachability check on br-eth0 (persisted
#                                      across reboot to /etc/nova-ve/bridge-cloud.env)

set -euo pipefail

# When invoked via `curl ... | sudo bash` our source code is being streamed
# through stdin. Child processes that read stdin -- notably `docker exec -i`
# inside deploy/scripts/run-guacamole.sh -- will silently drain that pipe and
# the script terminates partway through. Detect pipe mode and re-exec from a
# tempfile with stdin pointed at /dev/null so child processes can never eat
# our source.
if [[ ! -r "${BASH_SOURCE[0]:-}" ]]; then
  __nv_self="$(mktemp /tmp/nova-ve-install.XXXXXX.sh)"
  cat > "${__nv_self}"
  chmod 0700 "${__nv_self}"
  exec bash "${__nv_self}" "$@" </dev/null
fi

REPO_URL="${NOVA_VE_REPO_URL:-https://github.com/fahadysf/nova-ve.git}"
REPO_REF="${NOVA_VE_REPO_REF:-main}"
LAUNCH_DIR="${NOVA_VE_LAUNCH_DIR:-${PWD}}"
INSTALLER_USER="${SUDO_USER:-}"

if [[ ${EUID} -ne 0 ]]; then
  echo "install.sh: must run as root. Try: curl -fsSL <url> | sudo bash" >&2
  exit 1
fi

# shellcheck disable=SC1091
. /etc/os-release
if [[ "${ID:-}" != "ubuntu" || "${VERSION_ID:-}" != "26.04" ]]; then
  echo "install.sh: only Ubuntu 26.04 LTS is supported (found ${ID:-?} ${VERSION_ID:-?})" >&2
  exit 1
fi
if [[ "$(uname -m)" != "x86_64" ]]; then
  echo "install.sh: only x86_64 is supported" >&2
  exit 1
fi

log() { printf '\n[install.sh] %s\n' "$*"; }

validate_service_user() {
  local user="$1"
  if [[ "${user}" == "root" ]]; then
    echo "install.sh: NOVA_VE_SERVICE_USER must not be root" >&2
    exit 1
  fi
  if [[ ! "${user}" =~ ^[a-z_][a-z0-9_-]*[$]?$ ]]; then
    echo "install.sh: invalid NOVA_VE_SERVICE_USER '${user}'" >&2
    exit 1
  fi
}

ensure_service_account() {
  local user="$1"
  local home="$2"

  validate_service_user "${user}"
  if id "${user}" >/dev/null 2>&1; then
    log "Service account '${user}' already exists; reusing it."
  else
    log "Creating service account '${user}' with home ${home}..."
    install -d -o root -g root -m 0755 "$(dirname "${home}")"
    useradd --system --create-home --home-dir "${home}" \
      --shell /usr/sbin/nologin --comment "nova-ve service account" "${user}"
  fi
}

log "Target host: $(hostname -f) ($(hostname -I 2>/dev/null | awk '{print $1}'))"
log "Launch dir for SUMMARY: ${LAUNCH_DIR}"

log "Installing bootstrap packages (git, ca-certificates, curl, sudo)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y --no-install-recommends ca-certificates curl git sudo

APP_OWNER="${NOVA_VE_SERVICE_USER:-${NOVA_VE_OWNER:-nova-ve}}"
APP_HOME_DEFAULT="${NOVA_VE_SERVICE_HOME:-/var/lib/nova-ve}"
ensure_service_account "${APP_OWNER}" "${APP_HOME_DEFAULT}"
if [[ "$(id -u "${APP_OWNER}")" == "$(id -u nobody)" ]]; then
  echo "install.sh: select a service account distinct from the DHCP runtime account." >&2
  exit 1
fi
APP_GROUP="$(id -gn "${APP_OWNER}")"
APP_HOME="$(getent passwd "${APP_OWNER}" | cut -d: -f6)"

DEFAULT_REPO_DIR="${APP_HOME}/nova-ve-git"
if [[ -z "${NOVA_VE_REPO_DIR:-}" && -n "${INSTALLER_USER}" ]]; then
  INSTALLER_HOME="$(getent passwd "${INSTALLER_USER}" | cut -d: -f6 || true)"
  LEGACY_REPO_DIR="${INSTALLER_HOME}/nova-ve-git"
  if [[ -n "${INSTALLER_HOME}" && -d "${LEGACY_REPO_DIR}/.git" ]]; then
    DEFAULT_REPO_DIR="${LEGACY_REPO_DIR}"
    log "Existing legacy checkout found at ${DEFAULT_REPO_DIR}; migrating ownership to ${APP_OWNER}."
  fi
fi
REPO_DIR="${NOVA_VE_REPO_DIR:-${DEFAULT_REPO_DIR}}"

log "Service account: ${APP_OWNER}:${APP_GROUP} (home=${APP_HOME})"
log "Repo destination: ${REPO_DIR} (owner=${APP_OWNER}:${APP_GROUP})"

prepare_release_checkout() {
  local trusted_source="$1" release_commit fetched_commit dirty entries existing=0
  local deploy_dir="${trusted_source}/deploy"
  local scripts_dir="${deploy_dir}/scripts"
  local provisioner="${scripts_dir}/provision-ubuntu-2604.sh"
  local -a app_git=(sudo -u "${APP_OWNER}" -H git)

  # Use an independent Git clone for the inputs passed to root provisioning.
  # Never load the application's Git configuration under root.
  git -C "$(dirname "${trusted_source}")" init --quiet -- "${trusted_source}" || return
  git -C "${trusted_source}" fetch --no-tags -- "${REPO_URL}" "${REPO_REF}" || return
  release_commit="$(git -C "${trusted_source}" rev-parse --verify 'FETCH_HEAD^{commit}')" || return
  git -C "${trusted_source}" checkout --quiet --detach "${release_commit}" || return
  if [[ ! -d "${deploy_dir}" || -L "${deploy_dir}" || ! -d "${scripts_dir}" || -L "${scripts_dir}" ||
        ! -f "${provisioner}" || -L "${provisioner}" || ! -x "${provisioner}" ]] ||
    ! grep -Fxq '# Provisioning source layout: split checkout v1' "${provisioner}"; then
    echo "install.sh: the selected revision does not support separate provisioning and application checkouts." >&2
    return 1
  fi

  if [[ -d "${REPO_DIR}/.git" ]]; then
    log "Checking the application checkout at ${REPO_DIR}..."
    chown -hR -- "${APP_OWNER}:${APP_GROUP}" "${REPO_DIR}" || return
    dirty="$("${app_git[@]}" -C "${REPO_DIR}" status --porcelain --untracked-files=no)" || return
    if [[ -n "${dirty}" ]]; then
      echo "install.sh: commit or set aside local changes before upgrading the application checkout." >&2
      return 1
    fi
    if "${app_git[@]}" -C "${REPO_DIR}" rev-parse --verify --quiet 'HEAD^{commit}' >/dev/null; then
      existing=1
    fi
  else
    if [[ -e "${REPO_DIR}" || -L "${REPO_DIR}" ]]; then
      entries="$(sudo -u "${APP_OWNER}" -H find "${REPO_DIR}/." -mindepth 1 -maxdepth 1 -print -quit)" || return
      if [[ -n "${entries}" ]]; then
        echo "install.sh: the application destination is not an empty directory or Git checkout." >&2
        return 1
      fi
    fi
    install -d -o "${APP_OWNER}" -g "${APP_GROUP}" "$(dirname "${REPO_DIR}")" || return
    "${app_git[@]}" init --quiet -- "${REPO_DIR}" || return
    "${app_git[@]}" -C "${REPO_DIR}" remote add origin "${REPO_URL}" || return
  fi

  "${app_git[@]}" -C "${REPO_DIR}" fetch --no-tags -- "${REPO_URL}" "${REPO_REF}" || return
  fetched_commit="$("${app_git[@]}" -C "${REPO_DIR}" rev-parse --verify 'FETCH_HEAD^{commit}')" || return
  if [[ "${fetched_commit}" != "${release_commit}" ]]; then
    echo "install.sh: the upstream ref changed during preparation; retry the install." >&2
    return 1
  fi
  if (( existing )) && ! "${app_git[@]}" -C "${REPO_DIR}" merge-base --is-ancestor HEAD "${release_commit}"; then
    echo "install.sh: the application checkout cannot fast-forward to the selected release." >&2
    return 1
  fi
  "${app_git[@]}" -C "${REPO_DIR}" checkout --detach --no-overwrite-ignore "${release_commit}"
}

TRUSTED_RELEASE_DIR="$(mktemp -d /tmp/nova-ve-release.XXXXXXXX)"
trap 'rm -rf -- "${TRUSTED_RELEASE_DIR}"' EXIT
TRUSTED_SOURCE="${TRUSTED_RELEASE_DIR}/source"
prepare_release_checkout "${TRUSTED_SOURCE}"
RELEASE_COMMIT="$(git -C "${TRUSTED_SOURCE}" rev-parse --verify 'HEAD^{commit}')"
REPO_DIR="$(cd "${REPO_DIR}" && pwd -P)"

PROVISIONER="${TRUSTED_SOURCE}/deploy/scripts/provision-ubuntu-2604.sh"
if [[ ! -x "${PROVISIONER}" ]]; then
  echo "install.sh: provisioner missing or not executable: ${PROVISIONER}" >&2
  exit 1
fi

log "Running ${PROVISIONER} (this can take 10-20 min on a fresh box)..."
# Defer the bridge-cloud naming-flip reboot back to us: the provisioner stages
# the flip and drops ${REBOOT_SENTINEL} instead of rebooting inline, so we can
# write the install summary (the only on-disk copy of the generated admin
# password) and print the credentials banner before the host goes down.
REBOOT_SENTINEL="/run/nova-ve-bridge-cloud-reboot-pending"
run_staged_provisioner() (
  cd -- "${TRUSTED_SOURCE}"
  unset BASH_ENV ENV PYTHONPATH PYTHONHOME
  NOVA_VE_SERVICE_USER="${APP_OWNER}" \
  NOVA_VE_OWNER="${APP_OWNER}" \
  NOVA_VE_REPO_DIR="${REPO_DIR}" \
  NOVA_VE_RELEASE_COMMIT="${RELEASE_COMMIT}" \
  NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT=1 \
  NOVA_VE_BRIDGE_CLOUD_REBOOT_SENTINEL="${REBOOT_SENTINEL}" \
  NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK="${NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK:-}" \
  SUDO_USER="${APP_OWNER}" \
  bash "${PROVISIONER}"
)
run_staged_provisioner

# Side-by-side QEMU version pack (#278): per-image emulator generations
# installed under /opt/nova-ve/qemu/<version>/ by the companion
# fahadysf/nova-ve-qemu repo's GitHub Release debs. Fully optional — the
# distro QEMU remains the global default, existing nodes never change
# behaviour, and a missing/renamed release downgrades to a warning.
install_qemu_version_pack() {
  local release="${NOVA_VE_QEMU_RELEASE:-v1.0.0}"
  local versions="${NOVA_VE_QEMU_VERSIONS:-2.12.1 4.1.0 5.2.0 11.1.3}"
  local base="https://github.com/fahadysf/nova-ve-qemu/releases/download/${release}"
  local tmp
  tmp="$(mktemp -d /tmp/nova-ve-qemu-pkgs.XXXXXX)"

  log "Installing QEMU version pack (${versions}) from nova-ve-qemu ${release}..."
  if ! curl -fsSL -o "${tmp}/SHA256SUMS" "${base}/SHA256SUMS"; then
    log "WARN: nova-ve-qemu release ${release} not reachable; skipping QEMU version pack (distro QEMU remains the only emulator)."
    rm -rf "${tmp}"
    return 0
  fi

  local pkgs=()
  local v pkg expected actual
  for v in ${versions}; do
    pkg="nova-ve-qemu-${v}_1_amd64.deb"
    if dpkg-query -W -f='${Status}' "nova-ve-qemu-${v}" 2>/dev/null | grep -q "install ok installed"; then
      log "nova-ve-qemu-${v} already installed; skipping download."
      continue
    fi
    curl -fsSL -o "${tmp}/${pkg}" "${base}/${pkg}"
    expected="$(awk -v f="${pkg}" '$2 == f {print $1}' "${tmp}/SHA256SUMS")"
    if [[ -z "${expected}" ]]; then
      echo "install.sh: ${pkg} not listed in ${release} SHA256SUMS" >&2
      exit 1
    fi
    actual="$(sha256sum "${tmp}/${pkg}" | awk '{print $1}')"
    if [[ "${actual}" != "${expected}" ]]; then
      echo "install.sh: sha256 mismatch for ${pkg} (expected ${expected}, got ${actual})" >&2
      exit 1
    fi
    pkgs+=("${tmp}/${pkg}")
  done

  if [[ ${#pkgs[@]} -eq 0 ]]; then
    log "QEMU version pack already fully installed."
    rm -rf "${tmp}"
    return 0
  fi
  apt-get install -y "${pkgs[@]}"

  for v in ${versions}; do
    local bin="/opt/nova-ve/qemu/${v}/bin/qemu-system-x86_64"
    if [[ -x "${bin}" ]]; then
      log "nova-ve-qemu-${v}: $(${bin} --version | head -1)"
    else
      echo "install.sh: expected ${bin} after pack install" >&2
      exit 1
    fi
  done
  rm -rf "${tmp}"
}

if [[ "${NOVA_VE_QEMU_PKGS:-1}" == "1" ]]; then
  install_qemu_version_pack
else
  log "NOVA_VE_QEMU_PKGS=0 — skipping QEMU version pack."
fi

log "Generating install summary..."
ENV_FILE="/etc/nova-ve/backend.env"
if [[ ! -r "${ENV_FILE}" ]]; then
  echo "install.sh: ${ENV_FILE} missing after provisioning -- aborting summary" >&2
  exit 1
fi
# shellcheck disable=SC1090
set -a; source "${ENV_FILE}"; set +a

SUMMARY_PATH="${LAUNCH_DIR}/nova-ve-install-summary.md"
PRIMARY_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"
INSTANCE_ID="$(cat /etc/nova-ve/instance_id 2>/dev/null || echo '<missing>')"
GIT_COMMIT="$(sudo -u "${APP_OWNER}" git -C "${REPO_DIR}" rev-parse --short HEAD)"
GENERATED_AT="$(date --iso-8601=seconds)"
DEMO_IMAGES_STATUS="$(cat /var/lib/nova-ve/.demo-images-status 2>/dev/null || echo unknown)"
PLATFORM_IMAGES_STATUS="$(cat /var/lib/nova-ve/.platform-images-status 2>/dev/null || echo unknown)"
BASE_DATA_DIR="${BASE_DATA_DIR:-/var/lib/nova-ve}"
LABS_DIR="${LABS_DIR:-${BASE_DATA_DIR}/labs}"
IMAGES_DIR="${IMAGES_DIR:-${BASE_DATA_DIR}/images}"
TMP_DIR="${TMP_DIR:-${BASE_DATA_DIR}/tmp}"
IOURC_DIR="${IOURC_DIR:-${BASE_DATA_DIR}/iourc}"
USER_SNIPPETS_DIR="${USER_SNIPPETS_DIR:-${BASE_DATA_DIR}/snippets}"
COOKIE_SECURE="${COOKIE_SECURE:-False}"
COOKIE_SAMESITE="${COOKIE_SAMESITE:-lax}"
DB_HOST="${DB_HOST:-localhost}"
DB_PORT="${DB_PORT:-5432}"
DB_USER="${DB_USER:-nova}"
DB_NAME="${DB_NAME:-novadb}"
DB_PASSWORD_FILE="${BASE_DATA_DIR}/db_password"
DATABASE_URL_SUMMARY="${DATABASE_URL:-}"
if [[ -z "${DATABASE_URL_SUMMARY}" ]]; then
  DATABASE_URL_SUMMARY="auto: postgresql+asyncpg://${DB_USER}:<${DB_PASSWORD_FILE}>@${DB_HOST}:${DB_PORT}/${DB_NAME}"
fi
GUACAMOLE_PUBLIC_PATH="${GUACAMOLE_PUBLIC_PATH:-/html5/}"
GUACAMOLE_TARGET_HOST="${GUACAMOLE_TARGET_HOST:-host.docker.internal}"
GUACAMOLE_STATE_DIR="${GUACAMOLE_STATE_DIR:-/var/lib/nova-ve/guacamole}"
GUACAMOLE_DATA_SOURCE="${GUACAMOLE_DATA_SOURCE:-postgresql}"
GUACAMOLE_JSON_EXPIRE_SECONDS="${GUACAMOLE_JSON_EXPIRE_SECONDS:-300}"

cat > "${SUMMARY_PATH}" <<EOF
# nova-ve install summary

- Generated: ${GENERATED_AT}
- Host: $(hostname -f)
- Primary IPv4: ${PRIMARY_IP}
- Instance ID: ${INSTANCE_ID}
- Repo: ${REPO_DIR} @ ${REPO_REF} (${GIT_COMMIT})
- Service user: ${APP_OWNER}:${APP_GROUP}

## Bootstrapped admin credentials

- Web UI: http://${PRIMARY_IP}/
- Login API: POST http://${PRIMARY_IP}/api/auth/login
- Username: ${NOVA_VE_ADMIN_USERNAME}
- Password: ${NOVA_VE_ADMIN_PASSWORD}
- Email:    ${NOVA_VE_ADMIN_EMAIL}
- Display:  ${NOVA_VE_ADMIN_NAME}

Full env file (mode 0600, root-owned) lives at \`${ENV_FILE}\`.
This summary is mode 0600, owned by \`root\`.

Retrieve generated credentials later:

\`\`\`
sudo awk -F= '/^NOVA_VE_ADMIN_USERNAME=/{print "admin username: " \$2}' ${ENV_FILE}
sudo awk -F= '/^NOVA_VE_ADMIN_PASSWORD=/{print "admin password: " \$2}' ${ENV_FILE}
sudo cat ${DB_PASSWORD_FILE}
sudo awk -F= '/^GUACAMOLE_DB_PASSWORD=/{print "guacamole db password: " \$2}' ${ENV_FILE}
\`\`\`

## Demo images (#191)

Status: \`${DEMO_IMAGES_STATUS}\` (one of: \`ok\`, \`skipped\`, \`failed\`, \`unknown\`)

The \`nova-ve/alpine-telnet:latest\` image is built during provisioning so a docker node with
\`image: alpine:latest\` and \`extras.command: "sleep infinity"\` (#181) works out of the box.

Re-build manually:

\`\`\`
cd ${REPO_DIR} && bash deploy/scripts/build-demo-images.sh
\`\`\`

Skip on next install: \`NOVA_VE_SKIP_DEMO_IMAGES=1 curl -fsSL ... | sudo bash\`.

## Platform containers (#288)

Status: \`${PLATFORM_IMAGES_STATUS}\` (one of: \`ok\`, \`skipped\`, \`failed\`, \`unknown\`)

\`nova-ve/mgmt-server:latest\` (EVE eve-gui-server analog: python 3.13,
ansible, napalm, netmiko, sshd) and \`nova-ve/browser:latest\` (EVE
eve-firefox analog: current Firefox, VNC console) are pulled from
ghcr.io during provisioning (auto mode falls back to a local build when
the registry is unreachable) and marker-tagged for the node catalog.

Re-pull manually:

\`\`\`
cd ${REPO_DIR} && NOVA_VE_PLATFORM_MODE=auto bash deploy/scripts/build-platform-images.sh
\`\`\`

Skip on next install: \`NOVA_VE_SKIP_PLATFORM_IMAGES=1 curl -fsSL ... | sudo bash\`.

## Critical files

| Path | Purpose |
|------|---------|
| \`${ENV_FILE}\` | All backend env vars: SECRET_KEY, DATABASE_URL, NOVA_VE_ADMIN_*, GUACAMOLE_* |
| \`${DB_PASSWORD_FILE}\` | Generated application database password used when DATABASE_URL is unset |
| \`/etc/nova-ve/instance_id\` | Stable per-host UUID (used in bridge / iface naming) |
| \`/etc/sudoers.d/nova-ve\` | NOPASSWD rule: \`${APP_OWNER} -> /opt/nova-ve/bin/nova-ve-net.py *\` |
| \`/etc/caddy/Caddyfile\` | Front door on :80 (SPA + reverse-proxy /api,/ws -> :8000, /html5 -> :8081) |
| \`/etc/systemd/system/nova-ve-backend.service\` | uvicorn unit (User=${APP_OWNER}, EnvironmentFile=${ENV_FILE}) |
| \`/opt/nova-ve/bin/nova-ve-net.py\` | Privileged net helper (sudo NOPASSWD entry point) |
| \`/opt/nova-ve/bin/nova-ve-console-proxy.py\` | Console-proxy execed by the net helper |
| \`${REPO_DIR}/backend/.venv\` | Python venv (FastAPI / uvicorn / SQLAlchemy / alembic) |
| \`${REPO_DIR}/backend/requirements.txt\` | Backend pip deps |
| \`${REPO_DIR}/backend/alembic.ini\` | DB migrations entry point |
| \`${REPO_DIR}/frontend/build\` | SvelteKit build output (mirrored to /var/lib/nova-ve/www) |
| \`${REPO_DIR}/deploy/compose/guacamole-compose.yml\` | guacdb/guacd/guacamole stack definition |
| \`${REPO_DIR}/deploy/templates/Caddyfile.tpl\` | Source template for /etc/caddy/Caddyfile |
| \`${REPO_DIR}/deploy/templates/nova-ve-backend.service.tpl\` | Source template for the backend unit |
| \`/var/lib/nova-ve/www\` | Caddy webroot (built SPA) |
| \`/var/lib/nova-ve/labs\` | Lab JSON files |
| \`/var/lib/nova-ve/images\` | VM images (qemu/, etc.) |
| \`/opt/nova-ve/qemu/<version>/\` | Side-by-side QEMU builds (nova-ve-qemu debs, #278); \`dpkg -l 'nova-ve-qemu-*'\` lists them |
| \`/var/lib/nova-ve/iourc\` | System IOURC license directory for IOL / IOU nodes |
| \`/var/lib/nova-ve/snippets\` | Custom console snippet definitions (#429); shipped ones are read-only in the repo |
| \`/var/lib/nova-ve/runtime\` | PID registry, namespace bookkeeping |
| \`/var/lib/nova-ve/guacamole/db\` | Postgres data dir for the dockerized guacamole DB |
| \`/var/lib/nova-ve/tmp\` | Scratch dir |

## Critical env vars (in ${ENV_FILE})

| Var | Value on this host |
|-----|--------------------|
| \`SECRET_KEY\` | (random, see ${ENV_FILE}) |
| \`DATABASE_URL\` | \`${DATABASE_URL_SUMMARY}\` |
| \`DB_HOST\` | \`${DB_HOST}\` |
| \`DB_PORT\` | \`${DB_PORT}\` |
| \`DB_USER\` | \`${DB_USER}\` |
| \`DB_NAME\` | \`${DB_NAME}\` |
| \`DB_PASSWORD_FILE\` | \`${DB_PASSWORD_FILE}\` |
| \`BASE_DATA_DIR\` | \`${BASE_DATA_DIR}\` |
| \`LABS_DIR\` | \`${LABS_DIR}\` |
| \`IMAGES_DIR\` | \`${IMAGES_DIR}\` |
| \`TMP_DIR\` | \`${TMP_DIR}\` |
| \`IOURC_DIR\` | \`${IOURC_DIR}\` |
| \`USER_SNIPPETS_DIR\` | \`${USER_SNIPPETS_DIR}\` |
| \`COOKIE_SECURE\` | \`${COOKIE_SECURE}\` |
| \`COOKIE_SAMESITE\` | \`${COOKIE_SAMESITE}\` |
| \`NOVA_VE_ADMIN_USERNAME\` | \`${NOVA_VE_ADMIN_USERNAME}\` |
| \`NOVA_VE_ADMIN_PASSWORD\` | (see "Bootstrapped admin credentials" above) |
| \`GUACAMOLE_PUBLIC_PATH\` | \`${GUACAMOLE_PUBLIC_PATH}\` |
| \`GUACAMOLE_TARGET_HOST\` | \`${GUACAMOLE_TARGET_HOST}\` |
| \`GUACAMOLE_STATE_DIR\` | \`${GUACAMOLE_STATE_DIR}\` |
| \`GUACAMOLE_DATA_SOURCE\` | \`${GUACAMOLE_DATA_SOURCE}\` |
| \`GUACAMOLE_DB_PASSWORD\` | (random, see ${ENV_FILE}) |
| \`GUACAMOLE_DATABASE_URL\` | (depends on GUACAMOLE_DB_PASSWORD; see ${ENV_FILE}) |
| \`GUACAMOLE_JSON_SECRET_KEY\` | (random, see ${ENV_FILE}) |
| \`GUACAMOLE_JSON_EXPIRE_SECONDS\` | \`${GUACAMOLE_JSON_EXPIRE_SECONDS}\` |

## Services

| Unit / project | Status command |
|---|---|
| \`nova-ve-backend.service\` | \`systemctl status nova-ve-backend\` |
| \`caddy.service\` | \`systemctl status caddy\` |
| \`postgresql.service\` | \`systemctl status postgresql\` |
| \`docker.service\` | \`systemctl status docker\` |
| guacamole compose stack | \`docker compose -f ${REPO_DIR}/deploy/compose/guacamole-compose.yml ps\` |

## Smoke check

\`\`\`
curl -fsS http://127.0.0.1/api/health
curl -fsS http://127.0.0.1/ | head -1
curl -fsS http://127.0.0.1/html5/ | head -1
\`\`\`
EOF

chown root:root "${SUMMARY_PATH}"
chmod 0600 "${SUMMARY_PATH}"

cat <<EOF

==========================================================================
 nova-ve install complete.
 Summary: ${SUMMARY_PATH}
          (mode 0600 -- contains the bootstrap admin password)
 Web UI:  http://${PRIMARY_IP}/
 Admin:   ${NOVA_VE_ADMIN_USERNAME} / ${NOVA_VE_ADMIN_PASSWORD}
==========================================================================
EOF

# Deferred bridge-cloud reboot. The provisioner staged the iface naming flip
# and asked us to reboot (sentinel on tmpfs, cleared on the next boot). We do
# it now -- AFTER the summary is on disk and the credentials are printed -- so
# the operator never loses the generated admin password to a premature reboot.
if [[ -e "${REBOOT_SENTINEL}" ]]; then
  rm -f "${REBOOT_SENTINEL}"
  cat <<EOF

==========================================================================
 A reboot is required to apply the bridge-cloud interface naming flip.
 Your credentials are saved at ${SUMMARY_PATH} and in ${ENV_FILE}.
 Press Ctrl-C within 30 seconds to abort the reboot.
==========================================================================
EOF
  for i in $(seq 30 -1 1); do
    printf '[install.sh] reboot in %ss -- Ctrl-C to abort\n' "${i}"
    sleep 1
  done
  # --ignore-inhibitors overrides block-mode inhibitors (e.g. the
  # unattended-upgrades-shutdown lock); --no-block lets systemd-shutdown run.
  systemctl reboot --ignore-inhibitors --no-block || systemctl --force --force reboot
fi
