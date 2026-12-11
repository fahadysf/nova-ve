#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
#
# Turn this host into a nova-ve compute agent and join it to a controller.
# Run the command shown by the controller, from a nova-ve checkout of the same
# release, on a supported Ubuntu x86_64 host:
#
#   printf '%s\n' TOKEN | sudo ./deploy/scripts/install-agent.sh --controller URL \
#     --ca-fingerprint HEX --token-stdin [--advertise-address ADDRESS]
#
# The controller must be able to reach TCP 7443 and 7444 on this host, and the
# hosts must reach each other on UDP 4789 over a trusted or encrypted network.
# Running it again with a new command (add --force) re-enrolls the host.
#
# To upgrade an enrolled agent, run this from a root-owned checkout of the
# controller's new release. It needs no token and keeps the host's identity:
#
#   sudo ./deploy/scripts/install-agent.sh --upgrade [--dry-run]

set -euo pipefail
umask 022

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
APP_OWNER="${NOVA_VE_SERVICE_USER:-nova-ve}"
AGENT_ROOT=/opt/nova-ve/agent
BIN_DIR=/opt/nova-ve/bin
DATA_DIR=/var/lib/nova-ve
ENV_FILE=/etc/nova-ve/agent.env
UNIT=/etc/systemd/system/nova-ve-agent.service

if [[ "$#" -eq 0 || "${1:-}" == "--help" ]]; then
  sed -n '4,18p' "${BASH_SOURCE[0]}"
  exit 2
fi
# An upgrade takes no enrollment settings, so decide the mode before anything
# can read a token. Arguments are not echoed: they may hold one.
upgrade=0
dry_run=0
other_args=0
for arg in "$@"; do
  case "${arg}" in
    --upgrade) upgrade=1 ;;
    --dry-run) dry_run=1 ;;
    *) other_args=1 ;;
  esac
done
if [[ "${upgrade}" -eq 1 && "${other_args}" -eq 1 ]]; then
  echo "--upgrade accepts only --dry-run: it keeps the existing enrollment and settings." >&2
  exit 1
fi
if [[ "${upgrade}" -eq 0 && "${dry_run}" -eq 1 ]]; then
  echo "--dry-run is only supported with --upgrade." >&2
  exit 1
fi
if [[ "${EUID}" -ne 0 ]]; then
  echo "Run this script as root." >&2
  exit 1
fi
if [[ "$(uname -m)" != "x86_64" ]]; then
  echo "Compute agents require an x86_64 host." >&2
  exit 1
fi
if [[ -f /etc/systemd/system/nova-ve-backend.service ]]; then
  echo "This host runs the nova-ve controller, which already includes a compute agent." >&2
  exit 1
fi
if [[ ! "${APP_OWNER}" =~ ^[a-z_][a-z0-9_-]*$ || "${APP_OWNER}" == "root" ]]; then
  echo "Invalid NOVA_VE_SERVICE_USER." >&2
  exit 1
fi

packages=(
  ca-certificates sudo python3 python3-venv python3-dev build-essential
  docker.io dnsmasq-base nftables iproute2 tcpdump openssl
  qemu-system-x86 qemu-utils
  libc6-i386 lib32gcc-s1 lib32stdc++6 lib32z1
)

not_an_agent() {
  echo "Cannot upgrade: $1" >&2
  echo "Nothing was changed. --upgrade is for an enrolled compute agent." >&2
  exit 1
}

if [[ "${upgrade}" -eq 1 ]]; then
  if [[ "${REPO_ROOT}" == "${AGENT_ROOT}" ]]; then
    not_an_agent "run the installer from a checkout of the new release, not from ${AGENT_ROOT}."
  fi
  for source in backend/app/cluster_agent.py backend/requirements.txt \
    deploy/nova-ve-sudoers deploy/templates/nova-ve-agent.service.tpl; do
    [[ -f "${REPO_ROOT}/${source}" ]] || not_an_agent "the release checkout lacks ${source}."
  done
  [[ -f "${UNIT}" ]] || not_an_agent "the agent service is not installed."
  [[ -f "${ENV_FILE}" ]] || not_an_agent "${ENV_FILE} is missing."
  [[ -s /etc/nova-ve/instance_id ]] || not_an_agent "the instance ID is missing."
  for credential in config.json agent.key agent.crt ca.crt; do
    file="${DATA_DIR}/agent/${credential}"
    [[ -f "${file}" && ! -L "${file}" && -s "${file}" ]] ||
      not_an_agent "${file} is missing, empty or not a regular file."
  done
  # The credentials belong to the account in the installed unit; keep using it.
  unit_owner="$(sed -n 's/^User=//p' "${UNIT}")"
  if [[ ! "${unit_owner}" =~ ^[a-z_][a-z0-9_-]*$ || "${unit_owner}" == "root" ]]; then
    not_an_agent "the agent service has no valid unprivileged User= setting."
  fi
  if [[ -n "${NOVA_VE_SERVICE_USER:-}" && "${NOVA_VE_SERVICE_USER}" != "${unit_owner}" ]]; then
    not_an_agent "NOVA_VE_SERVICE_USER differs from the installed agent service user."
  fi
  APP_OWNER="${unit_owner}"
  id "${APP_OWNER}" >/dev/null 2>&1 || not_an_agent "the service user does not exist."
  # Read as the service account: root does not parse files that account controls.
  host_id="$(runuser -u "${APP_OWNER}" -- python3 -I -c '
import json, sys, uuid
with open(sys.argv[1]) as handle:
    print(uuid.UUID(json.load(handle)["host_id"]))
' "${DATA_DIR}/agent/config.json" 2>/dev/null)" ||
    not_an_agent "the enrollment record has no readable host ID."

  # Install only what the new release is missing. Upgrading an installed
  # package such as docker.io would restart it and stop running nodes.
  missing=()
  for package in "${packages[@]}"; do
    status="$(dpkg-query -W -f='${db:Status-Status}' "${package}" 2>/dev/null || true)"
    [[ "${status}" == "installed" ]] || missing+=("${package}")
  done

  if [[ "${dry_run}" -eq 1 ]]; then
    echo "Dry run: host ${host_id} is an enrolled agent (service user ${APP_OWNER})."
    echo "Missing packages to install: ${missing[*]:-none}"
    echo "Would replace the code in ${AGENT_ROOT}, its Python dependencies, the helpers"
    echo "in ${BIN_DIR}, the sudoers fragment and the unit, then restart nova-ve-agent."
    echo "Would keep ${ENV_FILE}, the instance ID, ${DATA_DIR} and the enrollment."
    exit 0
  fi
  if [[ "${#missing[@]}" -gt 0 ]]; then
    apt-get update
    NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends --no-upgrade --no-remove \
      "${missing[@]}"
  fi
else
  # Take the token out of the arguments, and read it before any other command can
  # consume standard input. It reaches the enrollment only through a pipe.
  token=""
  enroll_args=()
  while [[ "$#" -gt 0 ]]; do
    case "$1" in
      --token-stdin) IFS= read -r token || true ;;
      --token) token="${2:-}"; shift ;;
      --token=*) token="${1#--token=}" ;;
      *) enroll_args+=("$1") ;;
    esac
    [[ "$#" -gt 0 ]] && shift
  done
  if [[ -z "${token}" ]]; then
    echo "An enrollment token is required (--token-stdin)." >&2
    exit 1
  fi

  apt-get update
  apt-get install -y --no-install-recommends "${packages[@]}"
fi

if [[ "${upgrade}" -eq 0 ]] && ! id "${APP_OWNER}" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "${DATA_DIR}" \
    --shell /usr/sbin/nologin --comment "nova-ve service account" "${APP_OWNER}"
fi
APP_GROUP="$(id -gn "${APP_OWNER}")"
systemctl enable --now docker
usermod -aG docker "${APP_OWNER}"
if getent group kvm >/dev/null 2>&1; then
  usermod -aG kvm "${APP_OWNER}"
fi

# Application code and helpers are root-owned: the service account runs them
# but cannot change them.
install -d -o root -g root -m 0755 /opt/nova-ve "${AGENT_ROOT}" "${BIN_DIR}" /etc/nova-ve
if [[ "${REPO_ROOT}" != "${AGENT_ROOT}" ]]; then
  rm -rf -- "${AGENT_ROOT}/backend/app" "${AGENT_ROOT}/backend/templates" "${AGENT_ROOT}/deploy"
  tar -C "${REPO_ROOT}" --exclude=.venv --exclude=__pycache__ --exclude=.env \
    -cf - backend/app backend/templates backend/requirements.txt deploy |
    tar -C "${AGENT_ROOT}" --no-same-owner -xf -
  chmod -R a+rX,go-w "${AGENT_ROOT}"
fi
python3 -m venv "${AGENT_ROOT}/backend/.venv"
"${AGENT_ROOT}/backend/.venv/bin/python" -m pip install -r "${AGENT_ROOT}/backend/requirements.txt"
chmod -R a+rX,go-w "${AGENT_ROOT}/backend/.venv"

for helper in nova-ve-net.py nova-ve-console-proxy.py nova-ve-oob-dhcp.py nova-ve-capture.py; do
  # Capture ships separately; the agent reports it unavailable when absent.
  if [[ -f "${AGENT_ROOT}/deploy/${helper}" ]]; then
    install -m 0755 -o root -g root "${AGENT_ROOT}/deploy/${helper}" "${BIN_DIR}/${helper}"
  fi
done
sudoers_tmp="$(mktemp)"
trap 'rm -f -- "${sudoers_tmp}"' EXIT
sed "s/__APP_OWNER__/${APP_OWNER}/g" "${AGENT_ROOT}/deploy/nova-ve-sudoers" >"${sudoers_tmp}"
visudo -cf "${sudoers_tmp}" >/dev/null
install -m 0440 -o root -g root "${sudoers_tmp}" /etc/sudoers.d/nova-ve

if [[ "${upgrade}" -eq 0 ]]; then
  if [[ ! -s /etc/nova-ve/instance_id ]]; then
    cat /proc/sys/kernel/random/uuid >/etc/nova-ve/instance_id
    chmod 0644 /etc/nova-ve/instance_id
  fi
  install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0755 \
    "${DATA_DIR}" "${DATA_DIR}/labs" "${DATA_DIR}/images" "${DATA_DIR}/templates" \
    "${DATA_DIR}/tmp" "${DATA_DIR}/runtime"
  install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 "${DATA_DIR}/iourc" "${DATA_DIR}/agent"

  if [[ ! -f "${ENV_FILE}" ]]; then
    printf 'NOVA_VE_AGENT_MODE=true\nBASE_DATA_DIR=%s\n' "${DATA_DIR}" >"${ENV_FILE}"
    chmod 0644 "${ENV_FILE}"
  fi
fi
sed -e "s|__APP_OWNER__|${APP_OWNER}|g" -e "s|__APP_GROUP__|${APP_GROUP}|g" \
  -e "s|__APP_ROOT__|${AGENT_ROOT}|g" \
  "${AGENT_ROOT}/deploy/templates/nova-ve-agent.service.tpl" >"${UNIT}"
chmod 0644 "${UNIT}"

if [[ "${upgrade}" -eq 0 ]]; then
  # Enrollment runs as the service account so that it owns its credentials.
  printf '%s\n' "${token}" | systemd-run --quiet --wait --pipe --collect --expand-environment=no \
    --uid="${APP_OWNER}" --gid="${APP_GROUP}" \
    --working-directory="${AGENT_ROOT}/backend" \
    --property="EnvironmentFile=${ENV_FILE}" -- \
    "${AGENT_ROOT}/backend/.venv/bin/python" -m app.cluster_agent enroll --token-stdin \
    ${enroll_args[@]+"${enroll_args[@]}"}
fi

systemctl daemon-reload
if [[ "${upgrade}" -eq 0 ]]; then
  systemctl enable nova-ve-agent
fi
# The unit uses KillMode=process, so running nodes outlive the restart.
systemctl restart nova-ve-agent
if [[ "${upgrade}" -eq 1 ]]; then
  main_pid="$(systemctl show nova-ve-agent -p MainPID --value)"
  restarts="$(systemctl show nova-ve-agent -p NRestarts --value)"
  # A simple service counts as started at once; a crash loop looks active part of the time.
  sleep 10
  if ! systemctl is-active --quiet nova-ve-agent ||
    [[ "$(systemctl show nova-ve-agent -p NRestarts --value)" != "${restarts}" ]] ||
    [[ "$(systemctl show nova-ve-agent -p MainPID --value)" != "${main_pid}" || "${main_pid}" == "0" ]]; then
    echo "The upgraded agent is not running. Check: journalctl -u nova-ve-agent" >&2
    echo "The enrollment is unchanged; fix the cause and run --upgrade again." >&2
    exit 1
  fi
fi

for runtime in dynamips ubridge; do
  if ! command -v "${runtime}" >/dev/null 2>&1; then
    echo "NOTE: ${runtime} is not installed; nodes that need it will not be placed on this host."
  fi
done
if [[ "${upgrade}" -eq 1 ]]; then
  echo "Compute agent ${host_id} upgraded. Check its readiness in System > Cluster on the controller."
else
  echo "Compute agent installed. Check its readiness in System > Cluster on the controller."
fi
