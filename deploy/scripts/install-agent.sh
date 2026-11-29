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
# Running it again with a new command (add --force) refreshes the installation.

set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
APP_OWNER="${NOVA_VE_SERVICE_USER:-nova-ve}"
AGENT_ROOT=/opt/nova-ve/agent
BIN_DIR=/opt/nova-ve/bin
DATA_DIR=/var/lib/nova-ve
ENV_FILE=/etc/nova-ve/agent.env
UNIT=/etc/systemd/system/nova-ve-agent.service

if [[ "$#" -eq 0 || "${1:-}" == "--help" ]]; then
  sed -n '4,13p' "${BASH_SOURCE[0]}"
  exit 2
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
apt-get install -y --no-install-recommends \
  ca-certificates sudo python3 python3-venv python3-dev build-essential \
  docker.io dnsmasq-base nftables iproute2 tcpdump openssl \
  qemu-system-x86 qemu-utils \
  libc6-i386 lib32gcc-s1 lib32stdc++6 lib32z1

if ! id "${APP_OWNER}" >/dev/null 2>&1; then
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
  chmod -R go-w "${AGENT_ROOT}"
fi
python3 -m venv "${AGENT_ROOT}/backend/.venv"
"${AGENT_ROOT}/backend/.venv/bin/python" -m pip install -r "${AGENT_ROOT}/backend/requirements.txt"

for helper in nova-ve-net.py nova-ve-console-proxy.py nova-ve-capture.py; do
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
sed -e "s|__APP_OWNER__|${APP_OWNER}|g" -e "s|__APP_GROUP__|${APP_GROUP}|g" \
  -e "s|__APP_ROOT__|${AGENT_ROOT}|g" \
  "${AGENT_ROOT}/deploy/templates/nova-ve-agent.service.tpl" >"${UNIT}"
chmod 0644 "${UNIT}"

# Enrollment runs as the service account so that it owns its credentials.
printf '%s\n' "${token}" | systemd-run --quiet --wait --pipe --collect --expand-environment=no \
  --uid="${APP_OWNER}" --gid="${APP_GROUP}" \
  --working-directory="${AGENT_ROOT}/backend" \
  --property="EnvironmentFile=${ENV_FILE}" -- \
  "${AGENT_ROOT}/backend/.venv/bin/python" -m app.cluster_agent enroll --token-stdin \
  ${enroll_args[@]+"${enroll_args[@]}"}

systemctl daemon-reload
systemctl enable nova-ve-agent
systemctl restart nova-ve-agent

for runtime in dynamips ubridge; do
  if ! command -v "${runtime}" >/dev/null 2>&1; then
    echo "NOTE: ${runtime} is not installed; nodes that need it will not be placed on this host."
  fi
done
echo "Compute agent installed. Check its readiness in System > Cluster on the controller."
