#!/usr/bin/env bash
# Provisioning source layout: split checkout v1
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd -P)"
DRY_RUN=0
APP_OWNER="${NOVA_VE_SERVICE_USER:-${NOVA_VE_OWNER:-nova-ve}}"
APP_GROUP="${NOVA_VE_SERVICE_GROUP:-}"
APP_ROOT="${NOVA_VE_REPO_DIR:-${REPO_ROOT}}"
ENV_DIR="/etc/nova-ve"
ENV_FILE="${ENV_DIR}/backend.env"
FRONTEND_ROOT="${NOVA_VE_FRONTEND_ROOT:-/var/lib/nova-ve/www}"
CADDY_TEMPLATE="${REPO_ROOT}/deploy/templates/Caddyfile.tpl"
BACKEND_SERVICE_TEMPLATE="${REPO_ROOT}/deploy/templates/nova-ve-backend.service.tpl"
PYTHON_BIN="${NOVA_VE_PYTHON_BIN:-python3}"
GUACAMOLE_COMPOSE_SCRIPT="${REPO_ROOT}/deploy/scripts/run-guacamole.sh"
# tmpfs sentinel the bridge-cloud flip drops when it defers its reboot to the
# installer wrapper (see bridge_cloud_flip / install.sh).  On /run so it is
# cleared automatically on the next boot.  install.sh must use the same path.
BRIDGE_CLOUD_REBOOT_SENTINEL="${NOVA_VE_BRIDGE_CLOUD_REBOOT_SENTINEL:-/run/nova-ve-bridge-cloud-reboot-pending}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    *)
      echo "Unknown argument: $1" >&2
      exit 1
      ;;
  esac
done

validate_provisioning_tree() {
  local dir="${REPO_ROOT}" owner mode untrusted
  # The installer creates a private root-owned directory under sticky /tmp.
  while :; do
    read -r owner mode < <(stat -c '%u %a' -- "${dir}") || return
    if [[ "${owner}" != 0 ]] || {
      (( (8#${mode} & 022) != 0 )) &&
        ! { [[ "${dir}" == /tmp ]] && (( (8#${mode} & 01000) != 0 )); }
    }; then
      echo "Provisioning source has a writable or non-root ancestor. Run install.sh." >&2
      return 1
    fi
    [[ "${dir}" == / ]] && break
    dir="$(dirname "${dir}")"
  done
  untrusted="$(find "${REPO_ROOT}/deploy" \( -type l -o ! -uid 0 -o -perm /022 \) -print -quit)" || return
  if [[ -n "${untrusted}" ]]; then
    echo "Provisioning inputs must be owned and writable only by root. Run install.sh." >&2
    return 1
  fi
}

require_trusted_provisioning_source() {
  local application_source application_commit
  if [[ "${EUID}" -ne 0 || -z "${NOVA_VE_REPO_DIR:-}" || -z "${NOVA_VE_RELEASE_COMMIT:-}" ]]; then
    echo "Run install.sh to prepare a trusted source and a separate application checkout." >&2
    return 1
  fi
  validate_service_user "${APP_OWNER}"
  validate_provisioning_tree || return
  application_source="$(cd "${APP_ROOT}" && pwd -P)" || return
  if [[ "${application_source}" == "${REPO_ROOT}" ]]; then
    echo "Provisioning source and application checkout must be separate. Run install.sh." >&2
    return 1
  fi
  application_commit="$(sudo -u "${APP_OWNER}" -H git -C "${APP_ROOT}" rev-parse --verify 'HEAD^{commit}')" || return
  if [[ "${application_commit}" != "${NOVA_VE_RELEASE_COMMIT}" ]]; then
    echo "Application checkout is not at the selected release. Run install.sh." >&2
    return 1
  fi
  APP_ROOT="${application_source}"
}

run() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    printf '+ %q' "$1"
    shift
    for arg in "$@"; do
      printf ' %q' "${arg}"
    done
    printf '\n'
    return 0
  fi
  "$@"
}

validate_service_user() {
  local user="$1"
  if [[ "${user}" == "root" ]]; then
    echo "NOVA_VE_SERVICE_USER must not be root" >&2
    exit 1
  fi
  if [[ ! "${user}" =~ ^[a-z_][a-z0-9_-]*[$]?$ ]]; then
    echo "Invalid NOVA_VE_SERVICE_USER '${user}'" >&2
    exit 1
  fi
}

ensure_service_account() {
  validate_service_user "${APP_OWNER}"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ ensure service account ${APP_OWNER} exists"
    APP_GROUP="${APP_GROUP:-${APP_OWNER}}"
    return 0
  fi

  local home="${NOVA_VE_SERVICE_HOME:-/var/lib/nova-ve}"
  if id "${APP_OWNER}" >/dev/null 2>&1; then
    echo "Service account ${APP_OWNER} already exists; reusing it."
  else
    install -d -o root -g root -m 0755 "$(dirname "${home}")"
    useradd --system --create-home --home-dir "${home}" \
      --shell /usr/sbin/nologin --comment "nova-ve service account" "${APP_OWNER}"
    echo "Created service account ${APP_OWNER}."
  fi
}

resolve_app_identity() {
  if id "${APP_OWNER}" >/dev/null 2>&1; then
    APP_GROUP="$(id -gn "${APP_OWNER}")"
    return 0
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    APP_GROUP="${APP_GROUP:-${APP_OWNER}}"
    return 0
  fi
  echo "Service account ${APP_OWNER} does not exist." >&2
  exit 1
}

require_target_host() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    return 0
  fi
  if [[ "$(uname -m)" != "x86_64" ]]; then
    echo "This provisioning lane only supports x86_64 hosts." >&2
    exit 1
  fi
  # shellcheck disable=SC1091
  . /etc/os-release
  if [[ "${ID}" != "ubuntu" || "${VERSION_ID}" != "26.04" ]]; then
    echo "This provisioning lane only supports Ubuntu 26.04." >&2
    exit 1
  fi
  if [[ "${EUID}" -ne 0 ]]; then
    echo "Run this script as root." >&2
    exit 1
  fi
  if ! command -v "${PYTHON_BIN}" >/dev/null 2>&1; then
    echo "Required Python runtime ${PYTHON_BIN} is not installed." >&2
    exit 1
  fi
}

render_template() {
  local template="$1"
  local destination="$2"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ render ${template} -> ${destination}"
    return 0
  fi
  sed \
    -e "s|__APP_ROOT__|${APP_ROOT}|g" \
    -e "s|__APP_OWNER__|${APP_OWNER}|g" \
    -e "s|__APP_GROUP__|${APP_GROUP}|g" \
    -e "s|__FRONTEND_ROOT__|${FRONTEND_ROOT}|g" \
    "${template}" > "${destination}"
}

ensure_env_var() {
  local key="$1"
  local value="$2"
  if grep -qE "^${key}=" "${ENV_FILE}"; then
    sed -i -E "s|^${key}=.*|${key}=${value}|" "${ENV_FILE}"
  else
    printf '%s=%s\n' "${key}" "${value}" >> "${ENV_FILE}"
  fi
}

generate_urlsafe_secret() {
  local nbytes="$1"
  "${PYTHON_BIN}" - "${nbytes}" <<'PY'
import secrets
import sys

print(secrets.token_urlsafe(int(sys.argv[1])))
PY
}

generate_hex_secret() {
  local nbytes="$1"
  "${PYTHON_BIN}" - "${nbytes}" <<'PY'
import secrets
import sys

print(secrets.token_hex(int(sys.argv[1])))
PY
}

ensure_database() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ ensure PostgreSQL role nova exists"
    echo "+ ensure PostgreSQL database novadb exists"
    return 0
  fi

  if [[ -f "${ENV_FILE}" ]]; then
    # shellcheck disable=SC1090
    set -a; source "${ENV_FILE}"; set +a
  fi

  local db_user="${DB_USER:-nova}"
  local db_name="${DB_NAME:-novadb}"
  local pw_file="${BASE_DATA_DIR:-/var/lib/nova-ve}/db_password"
  local db_password
  local escaped_password
  if [[ ! "${db_user}" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "DB_USER must be a PostgreSQL identifier (${db_user})" >&2
    exit 1
  fi
  if [[ ! "${db_name}" =~ ^[a-z_][a-z0-9_]*$ ]]; then
    echo "DB_NAME must be a PostgreSQL identifier (${db_name})" >&2
    exit 1
  fi
  if [[ ! -s "${pw_file}" ]]; then
    echo "Database password file is missing or empty: ${pw_file}" >&2
    exit 1
  fi
  db_password="$(cat "${pw_file}")"
  escaped_password="${db_password//\'/\'\'}"

  sudo -u postgres psql -v ON_ERROR_STOP=1 -c "DO \$\$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '${db_user}') THEN CREATE ROLE ${db_user} LOGIN PASSWORD '${escaped_password}'; ELSE ALTER ROLE ${db_user} WITH PASSWORD '${escaped_password}'; END IF; END \$\$;"

  if ! sudo -u postgres psql -Atqc "SELECT 1 FROM pg_database WHERE datname='${db_name}'" | grep -q '^1$'; then
    sudo -u postgres createdb -O "${db_user}" "${db_name}"
  fi
}

ensure_backend_env() {
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ ensure ${ENV_FILE} exists"
    return 0
  fi

  local guacamole_secret
  local guacamole_db_password
  local guacamole_database_url
  local guacamole_data_source
  local guacamole_state_dir
  local public_path
  local target_host
  local expire_seconds
  local base_data_dir
  local iourc_dir
  local snippets_dir
  local database_url
  local db_host
  local db_name
  local db_password
  local db_port
  local db_user
  local pw_file
  local secret_current
  install -d -m 0700 "${ENV_DIR}"
  if [[ ! -f "${ENV_FILE}" ]]; then
    local secret
    local admin_password
    secret="$(generate_urlsafe_secret 48)"
    admin_password="$(generate_urlsafe_secret 24)"
    guacamole_secret="$(generate_hex_secret 16)"
    guacamole_db_password="$(generate_urlsafe_secret 24)"
    install -m 0600 "${REPO_ROOT}/deploy/env/backend.env.example" "${ENV_FILE}"
    ensure_env_var "SECRET_KEY" "${secret}"
    ensure_env_var "NOVA_VE_ADMIN_USERNAME" "admin"
    ensure_env_var "NOVA_VE_ADMIN_PASSWORD" "${admin_password}"
    ensure_env_var "NOVA_VE_ADMIN_EMAIL" "admin@nova-ve.local"
    ensure_env_var "NOVA_VE_ADMIN_NAME" "Administrator"
    ensure_env_var "GUACAMOLE_DB_PASSWORD" "${guacamole_db_password}"
    ensure_env_var "GUACAMOLE_DATABASE_URL" "postgresql+asyncpg://guacuser:${guacamole_db_password}@127.0.0.1:5433/guacdb"
    ensure_env_var "GUACAMOLE_JSON_SECRET_KEY" "${guacamole_secret}"
  fi

  secret_current="$(awk -F= '/^SECRET_KEY=/{print $2}' "${ENV_FILE}" | tail -n1)"
  if [[ -z "${secret_current}" || "${secret_current}" == "change-me-in-production" || "${secret_current}" == "dev-secret-change-me" ]]; then
    ensure_env_var "SECRET_KEY" "$(generate_urlsafe_secret 48)"
  fi

  base_data_dir="$(awk -F= '/^BASE_DATA_DIR=/{print $2}' "${ENV_FILE}" | tail -n1)"
  base_data_dir="${base_data_dir:-/var/lib/nova-ve}"
  pw_file="${base_data_dir}/db_password"
  # 0755 (not 0750): the caddy user must traverse this directory to reach the
  # webroot at ${base_data_dir}/www; secrets inside (db_password, backend.env)
  # are individually protected with mode 0600.
  install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0755 "${base_data_dir}"
  iourc_dir="$(awk -F= '/^IOURC_DIR=/{print $2}' "${ENV_FILE}" | tail -n1)"
  iourc_dir="${iourc_dir:-${base_data_dir}/iourc}"
  ensure_env_var "IOURC_DIR" "${iourc_dir}"
  install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 "${iourc_dir}"
  # #429: custom console snippet definitions. Owner-only, like the IOURC
  # directory: definitions and what they capture are configuration data.
  snippets_dir="$(awk -F= '/^USER_SNIPPETS_DIR=/{print $2}' "${ENV_FILE}" | tail -n1)"
  snippets_dir="${snippets_dir:-${base_data_dir}/snippets}"
  ensure_env_var "USER_SNIPPETS_DIR" "${snippets_dir}"
  install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 "${snippets_dir}"
  if [[ ! -s "${pw_file}" ]]; then
    db_password="$(generate_urlsafe_secret 24)"
    install -m 0600 -o "${APP_OWNER}" -g "${APP_GROUP}" /dev/null "${pw_file}"
    printf '%s\n' "${db_password}" > "${pw_file}"
  else
    db_password="$(cat "${pw_file}")"
  fi
  chown "${APP_OWNER}:${APP_GROUP}" "${pw_file}"
  chmod 0600 "${pw_file}"

  database_url="$(awk -F= '/^DATABASE_URL=/{print $2}' "${ENV_FILE}" | tail -n1)"
  if [[ "${database_url}" == *"nova:nova"* ]]; then
    db_user="$(awk -F= '/^DB_USER=/{print $2}' "${ENV_FILE}" | tail -n1)"
    db_name="$(awk -F= '/^DB_NAME=/{print $2}' "${ENV_FILE}" | tail -n1)"
    db_host="$(awk -F= '/^DB_HOST=/{print $2}' "${ENV_FILE}" | tail -n1)"
    db_port="$(awk -F= '/^DB_PORT=/{print $2}' "${ENV_FILE}" | tail -n1)"
    ensure_env_var "DATABASE_URL" "postgresql+asyncpg://${db_user:-nova}:${db_password}@${db_host:-127.0.0.1}:${db_port:-5432}/${db_name:-novadb}"
  fi

  public_path="$(awk -F= '/^GUACAMOLE_PUBLIC_PATH=/{print $2}' "${ENV_FILE}" | tail -n1)"
  target_host="$(awk -F= '/^GUACAMOLE_TARGET_HOST=/{print $2}' "${ENV_FILE}" | tail -n1)"
  expire_seconds="$(awk -F= '/^GUACAMOLE_JSON_EXPIRE_SECONDS=/{print $2}' "${ENV_FILE}" | tail -n1)"
  guacamole_secret="$(awk -F= '/^GUACAMOLE_JSON_SECRET_KEY=/{print $2}' "${ENV_FILE}" | tail -n1)"
  guacamole_db_password="$(awk -F= '/^GUACAMOLE_DB_PASSWORD=/{print $2}' "${ENV_FILE}" | tail -n1)"
  guacamole_database_url="$(awk -F= '/^GUACAMOLE_DATABASE_URL=/{print $2}' "${ENV_FILE}" | tail -n1)"
  guacamole_data_source="$(awk -F= '/^GUACAMOLE_DATA_SOURCE=/{print $2}' "${ENV_FILE}" | tail -n1)"
  guacamole_state_dir="$(awk -F= '/^GUACAMOLE_STATE_DIR=/{print $2}' "${ENV_FILE}" | tail -n1)"

  if [[ -z "${public_path}" ]]; then
    printf '\nGUACAMOLE_PUBLIC_PATH=/html5/\n' >> "${ENV_FILE}"
  fi
  if [[ -z "${target_host}" ]]; then
    printf 'GUACAMOLE_TARGET_HOST=host.docker.internal\n' >> "${ENV_FILE}"
  fi
  if [[ -z "${guacamole_state_dir}" ]]; then
    printf 'GUACAMOLE_STATE_DIR=/var/lib/nova-ve/guacamole\n' >> "${ENV_FILE}"
  fi
  if [[ -z "${guacamole_data_source}" ]]; then
    printf 'GUACAMOLE_DATA_SOURCE=postgresql\n' >> "${ENV_FILE}"
  fi
  if [[ -z "${expire_seconds}" ]]; then
    printf 'GUACAMOLE_JSON_EXPIRE_SECONDS=300\n' >> "${ENV_FILE}"
  fi
  if [[ -z "${guacamole_secret}" ]]; then
    guacamole_secret="$(generate_hex_secret 16)"
    printf 'GUACAMOLE_JSON_SECRET_KEY=%s\n' "${guacamole_secret}" >> "${ENV_FILE}"
  fi
  if [[ -z "${guacamole_db_password}" ]]; then
    guacamole_db_password="$(generate_urlsafe_secret 24)"
    printf 'GUACAMOLE_DB_PASSWORD=%s\n' "${guacamole_db_password}" >> "${ENV_FILE}"
  fi
  if [[ -z "${guacamole_database_url}" ]]; then
    printf 'GUACAMOLE_DATABASE_URL=postgresql+asyncpg://guacuser:%s@127.0.0.1:5433/guacdb\n' "${guacamole_db_password}" >> "${ENV_FILE}"
  fi
  ensure_env_var "NOVA_VE_SERVICE_USER" "${APP_OWNER}"
  ensure_env_var "NOVA_VE_OWNER" "${APP_OWNER}"
  ensure_env_var "NOVA_VE_REPO_DIR" "${APP_ROOT}"
  chmod 0600 "${ENV_FILE}"
}

install_nova_ve_net_helper() {
  # US-201: install the privileged network helper at /opt/nova-ve/bin and
  # drop the sudoers fragment into /etc/sudoers.d after a visudo dry-run.
  # Also install nova-ve-console-proxy.py and nova-ve-oob-dhcp.py: the helper's
  # console-proxy-start and oob-netns-setup verbs exec them, so the paths must be present.
  # #436: nova-ve-capture.py is the privileged packet-capture helper
  # allowed by the same sudoers fragment. tcpdump is an optional host
  # capability the backend probes (tcpdump_unavailable when absent),
  # never a package installed or a command granted here.
  local helper_src="${REPO_ROOT}/deploy/nova-ve-net.py"
  local proxy_src="${REPO_ROOT}/deploy/nova-ve-console-proxy.py"
  local oob_dhcp_src="${REPO_ROOT}/deploy/nova-ve-oob-dhcp.py"
  local capture_src="${REPO_ROOT}/deploy/nova-ve-capture.py"
  local sudoers_src="${REPO_ROOT}/deploy/nova-ve-sudoers"
  local helper_dst="/opt/nova-ve/bin/nova-ve-net.py"
  local proxy_dst="/opt/nova-ve/bin/nova-ve-console-proxy.py"
  local oob_dhcp_dst="/opt/nova-ve/bin/nova-ve-oob-dhcp.py"
  local capture_dst="/opt/nova-ve/bin/nova-ve-capture.py"
  local sudoers_dst="/etc/sudoers.d/nova-ve"
  local sudoers_tmp

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ install -d -o root -g root -m 0755 /opt/nova-ve/bin"
    echo "+ install -m 0755 -o root -g root ${helper_src} ${helper_dst}"
    echo "+ install -m 0755 -o root -g root ${proxy_src} ${proxy_dst}"
    echo "+ install -m 0755 -o root -g root ${oob_dhcp_src} ${oob_dhcp_dst}"
    echo "+ install -m 0755 -o root -g root ${capture_src} ${capture_dst}"
    echo "+ render ${sudoers_src} with service user ${APP_OWNER}"
    echo "+ visudo -cf <rendered sudoers>"
    echo "+ install -m 0440 -o root -g root ${sudoers_src} ${sudoers_dst}"
    return 0
  fi

  install -d -o root -g root -m 0755 /opt/nova-ve /opt/nova-ve/bin
  install -m 0755 -o root -g root "${helper_src}" "${helper_dst}"
  install -m 0755 -o root -g root "${proxy_src}" "${proxy_dst}"
  install -m 0755 -o root -g root "${oob_dhcp_src}" "${oob_dhcp_dst}"
  install -m 0755 -o root -g root "${capture_src}" "${capture_dst}"
  sudoers_tmp="$(mktemp /tmp/nova-ve-sudoers.XXXXXX)"
  render_template "${sudoers_src}" "${sudoers_tmp}"
  if ! visudo -cf "${sudoers_tmp}" >/dev/null; then
    echo "visudo rejected rendered ${sudoers_src}; aborting deploy" >&2
    rm -f "${sudoers_tmp}"
    exit 1
  fi
  install -m 0440 -o root -g root "${sudoers_tmp}" "${sudoers_dst}"
  rm -f "${sudoers_tmp}"
}

ensure_qemu_kvm_ksm() {
  # Kernel Samepage Merging keeps hosts dense: guests share identical pages
  # instead of each paying the full private copy. Stock Ubuntu ships the
  # daemon off, and the qemu-kvm boot task keys off /etc/default/qemu-kvm:
  # with the default KSM_ENABLED=AUTO on a virtualized host it forces
  # run=0 again at every boot. Persist KSM_ENABLED=1 so the stock task does
  # not undo us, and install the nova-ve tuner unit (measured scan rates,
  # run last) so the scanner is on before the backend starts its first node.
  local ksm_src="${REPO_ROOT}/deploy/scripts/nova-ve-ksm.sh"
  local ksm_dst="/opt/nova-ve/bin/nova-ve-ksm.sh"
  local unit_src="${REPO_ROOT}/deploy/scripts/nova-ve-ksm.service.tpl"
  local unit_dst="/etc/systemd/system/nova-ve-ksm.service"
  local defaults="/etc/default/qemu-kvm"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ ensure ${defaults} has KSM_ENABLED=1"
    echo "+ install -m 0755 -o root -g root ${ksm_src} ${ksm_dst}"
    echo "+ install -m 0644 -o root -g root ${unit_src} ${unit_dst}"
    echo "+ systemctl daemon-reload"
    echo "+ systemctl enable nova-ve-ksm.service"
    echo "+ systemctl mask ksmtuned.service"
    echo "+ systemctl restart qemu-kvm.service"
    echo "+ systemctl restart nova-ve-ksm.service"
    return 0
  fi

  if [[ -f "${defaults}" ]]; then
    if grep -qE "^KSM_ENABLED=" "${defaults}"; then
      sed -i -E "s|^KSM_ENABLED=.*|KSM_ENABLED=1|" "${defaults}"
    else
      printf 'KSM_ENABLED=1\n' >> "${defaults}"
    fi
  else
    printf '# KSM: lab density lever; scan rates tuned by nova-ve-ksm (installed alongside).\nKSM_ENABLED=1\n' > "${defaults}"
    chmod 0644 "${defaults}"
  fi

  install -d -o root -g root -m 0755 /opt/nova-ve/bin
  install -m 0755 -o root -g root "${ksm_src}" "${ksm_dst}"
  install -m 0644 -o root -g root "${unit_src}" "${unit_dst}"
  systemctl daemon-reload 2>/dev/null || true
  systemctl enable nova-ve-ksm.service 2>/dev/null || true
  # ksmtuned turns KSM off when memory is plentiful — the wrong shape for a
  # lab host. Masking here keeps the tuner as the only voice on the run knob
  # even if a later package pull reintroduces ksmtuned.
  systemctl mask ksmtuned.service 2>/dev/null || true
  systemctl restart qemu-kvm.service 2>/dev/null || true
  systemctl restart nova-ve-ksm.service 2>/dev/null || true
}

ensure_system_dnsmasq_quiet() {
  # #511: the full ``dnsmasq`` package ships an enabled system-wide service
  # that fails on port 53 (systemd-resolved holds the loopback addresses) and
  # leaves ``is-system-running`` degraded. nova-ve runs its own per-bridge
  # dnsmasq instances, so provisioning installs ``dnsmasq-base`` (the binary
  # without the service). On hosts already carrying the full package, disable
  # the distro unit — but only when it is failed, never when it is running
  # successfully, so an operator-configured system service is not stopped.
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ if dnsmasq.service is failed (but not active), disable it and reset-failed"
    return 0
  fi

  if ! command -v systemctl >/dev/null 2>&1; then
    return 0
  fi

  if systemctl is-active --quiet dnsmasq.service; then
    return 0
  fi
  if systemctl is-failed --quiet dnsmasq.service; then
    echo "dnsmasq: distro service is failed (port 53 in use); disabling it." >&2
    systemctl disable dnsmasq.service 2>/dev/null || echo "WARN: failed to disable dnsmasq.service." >&2
    systemctl reset-failed dnsmasq.service 2>/dev/null || echo "WARN: failed to clear dnsmasq.service failure state." >&2
  fi
  return 0
}

# #436: a bridge of a cross-host network belongs to the cluster lifecycle; a
# deploy must not start or stop its services. The helper keeps the record until
# the network is released; anything but a released record is skipped.
cross_host_bridge() {
  local record="${NOVA_VE_OVERLAY_STATE_DIR:-/var/lib/nova-ve-net/overlay}/$1.json"
  [[ -e "${record}" ]] || return 1
  ! jq -e '.state == "released"' "${record}" >/dev/null 2>&1
}

reconcile_nat_cloud_runtime() {
  local helper="/opt/nova-ve/bin/nova-ve-net.py"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ reconcile existing NAT-Cloud runtime state from ${ENV_FILE}"
    return 0
  fi

  if [[ ! -x "${helper}" ]]; then
    echo "WARN: ${helper} is not installed; skipping NAT-Cloud runtime reconciliation." >&2
    return 0
  fi
  if [[ ! -f "${ENV_FILE}" ]]; then
    echo "WARN: ${ENV_FILE} is missing; skipping NAT-Cloud runtime reconciliation." >&2
    return 0
  fi

  # shellcheck disable=SC1090
  set -a; source "${ENV_FILE}"; set +a

  local labs_dir="${LABS_DIR:-/var/lib/nova-ve/labs}"
  if [[ ! -d "${labs_dir}" ]]; then
    echo "NAT-Cloud runtime reconciliation: no labs dir at ${labs_dir}; skipping."
    return 0
  fi

  local applied=0
  local skipped=0
  local failed=0
  local lab_file
  declare -A seen_nat_cloud_cidrs=()
  while IFS= read -r -d '' lab_file; do
    local rows
    rows="$(
      jq -r '
        .networks // {}
        | to_entries[]
        | select(.value.type == "nat_cloud")
        | [
            (.value.runtime.bridge_name // ""),
            (.value.config.cidr // ""),
            (.value.config.gateway // ""),
            (if .value.config.dhcp == false then "false" else "true" end),
            (.value.config.dhcp_start // ""),
            (.value.config.dhcp_end // ""),
            (.value.runtime.egress_interface // .value.config.egress_interface // ""),
            (.value.config.shared_cloud_id // "")
          ]
        | map(tostring) | join("\u001f")
      ' "${lab_file}" 2>/dev/null || true
    )"
    if [[ -z "${rows}" ]]; then
      continue
    fi

    # Not tab-separated: ``read`` merges adjacent tabs, so an empty egress
    # would shift shared_cloud_id and make a member look like an owner.
    while IFS=$'\x1f' read -r bridge cidr gateway dhcp_enabled dhcp_start dhcp_end egress shared_cloud_id; do
      if [[ -n "${shared_cloud_id}" ]]; then
        skipped=$((skipped + 1))
        continue
      fi
      if [[ -z "${bridge}" || -z "${cidr}" ]]; then
        skipped=$((skipped + 1))
        continue
      fi
      if [[ -n "${seen_nat_cloud_cidrs[${cidr}]:-}" ]]; then
        echo "WARN: duplicate NAT-Cloud owner CIDR ${cidr} on ${bridge}; already owned by ${seen_nat_cloud_cidrs[${cidr}]}; skipping." >&2
        skipped=$((skipped + 1))
        continue
      fi
      seen_nat_cloud_cidrs["${cidr}"]="${bridge}"
      if cross_host_bridge "${bridge}"; then
        skipped=$((skipped + 1))
        continue
      fi
      if ! ip link show "${bridge}" >/dev/null 2>&1; then
        skipped=$((skipped + 1))
        continue
      fi
      # A server from before the setting was saved can outlive a deploy (#320).
      # Failing to stop it must not cost the network its NAT rules.
      local stop_failed=0
      if [[ "${dhcp_enabled}" == "false" ]] && ! "${helper}" dnsmasq-stop "${bridge}"; then
        echo "WARN: failed to stop dnsmasq for NAT-Cloud bridge ${bridge}." >&2
        stop_failed=1
      fi
      if [[ -z "${egress}" ]]; then
        egress="$("${helper}" default-egress 2>/dev/null || true)"
      fi
      if [[ -z "${egress}" ]]; then
        echo "WARN: no default egress interface found for NAT-Cloud bridge ${bridge}; skipping." >&2
        # A server that would not stop is a failure, not a skip.
        if [[ "${stop_failed}" -eq 1 ]]; then
          failed=$((failed + 1))
        else
          skipped=$((skipped + 1))
        fi
        continue
      fi

      if ! "${helper}" ipv4-forward-enable; then
        echo "WARN: failed to enable IPv4 forwarding for NAT-Cloud bridge ${bridge}." >&2
        failed=$((failed + 1))
        continue
      fi
      if ! "${helper}" nat-apply "${bridge}" "${cidr}" "${egress}"; then
        echo "WARN: failed to apply NAT for NAT-Cloud bridge ${bridge} via ${egress}." >&2
        failed=$((failed + 1))
        continue
      fi
      if ! "${helper}" forward-apply "${bridge}" "${cidr}" "${egress}"; then
        echo "WARN: failed to apply forwarding for NAT-Cloud bridge ${bridge} via ${egress}." >&2
        failed=$((failed + 1))
        continue
      fi
      if [[ "${dhcp_enabled}" == "true" && -n "${gateway}" && -n "${dhcp_start}" && -n "${dhcp_end}" ]]; then
        if ! "${helper}" dnsmasq-start "${bridge}" "${gateway}" "${dhcp_start}" "${dhcp_end}"; then
          echo "WARN: failed to restart dnsmasq for NAT-Cloud bridge ${bridge}." >&2
          failed=$((failed + 1))
          continue
        fi
      fi
      if [[ "${stop_failed}" -eq 1 ]]; then
        failed=$((failed + 1))
        continue
      fi
      applied=$((applied + 1))
    done <<< "${rows}"
  done < <(find "${labs_dir}" -type f -name '*.json' -print0 | sort -z)

  echo "NAT-Cloud runtime reconciliation: applied=${applied} skipped=${skipped} failed=${failed}."
  return 0
}

# #325: isolated bridges that run DHCP get their guard rules, server address
# and dnsmasq back after a deploy; bridges switched off whose runtime still
# records DHCP lose the leftovers. A bridge with only a CIDR is never touched.
# Like NAT-Cloud reconciliation, only bridges that already exist are touched.
reconcile_bridge_dhcp_runtime() {
  local helper="/opt/nova-ve/bin/nova-ve-net.py"

  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ reconcile existing bridge DHCP runtime state from ${ENV_FILE}"
    return 0
  fi

  if [[ ! -x "${helper}" ]]; then
    echo "WARN: ${helper} is not installed; skipping bridge DHCP reconciliation." >&2
    return 0
  fi
  if [[ ! -f "${ENV_FILE}" ]]; then
    echo "WARN: ${ENV_FILE} is missing; skipping bridge DHCP reconciliation." >&2
    return 0
  fi

  # shellcheck disable=SC1090
  set -a; source "${ENV_FILE}"; set +a

  local labs_dir="${LABS_DIR:-/var/lib/nova-ve/labs}"
  if [[ ! -d "${labs_dir}" ]]; then
    echo "Bridge DHCP reconciliation: no labs dir at ${labs_dir}; skipping."
    return 0
  fi

  local applied=0
  local skipped=0
  local failed=0
  local lab_file
  while IFS= read -r -d '' lab_file; do
    local rows
    # Owners only: a joined bridge's server belongs to the owning lab. DHCP
    # is on only with a complete saved scope, as in the backend.
    rows="$(
      jq -r '
        .networks // {}
        | to_entries[]
        | select((.value.type // "linux_bridge") == "linux_bridge" and .value.implicit != true)
        | select((.value.config.shared_network_id // "") == "" and .value.runtime.shared_reference != true)
        | (.value.config // {}) as $c
        | ($c.dhcp == true and ([$c.cidr, $c.dhcp_server, $c.dhcp_start, $c.dhcp_end] | all(. != null and . != ""))) as $on
        | select($on or .value.runtime.dhcp == true)
        | [
            (.value.runtime.bridge_name // ""),
            ($c.cidr // ""),
            (if $on then "true" else "false" end),
            ($c.dhcp_server // ""),
            ($c.dhcp_start // ""),
            ($c.dhcp_end // ""),
            # The address the host carries: what was applied, else the setting.
            (.value.runtime.dhcp_server // $c.dhcp_server // "")
          ]
        | map(tostring) | join("\u001f")
      ' "${lab_file}" 2>/dev/null || true
    )"
    if [[ -z "${rows}" ]]; then
      continue
    fi

    while IFS=$'\x1f' read -r bridge cidr dhcp_enabled server dhcp_start dhcp_end applied_server; do
      if [[ -z "${bridge}" ]] || cross_host_bridge "${bridge}" \
        || ! ip link show "${bridge}" >/dev/null 2>&1; then
        skipped=$((skipped + 1))
        continue
      fi
      local prefix=""
      if [[ "${cidr}" == */* ]]; then
        prefix="${cidr##*/}"
      fi
      if [[ "${dhcp_enabled}" == "true" ]]; then
        # Guard first: the server address is never reachable unguarded.
        if ! "${helper}" bridge-guard-apply "${bridge}" \
          || ! "${helper}" bridge-addr-add "${bridge}" "${server}/${prefix}" \
          || ! "${helper}" link-up "${bridge}" \
          || ! "${helper}" dnsmasq-start "${bridge}" "${server}" "${dhcp_start}" "${dhcp_end}" --no-router; then
          echo "WARN: failed to restore DHCP for bridge ${bridge}." >&2
          failed=$((failed + 1))
          continue
        fi
      else
        local cleanup_failed=0
        "${helper}" dnsmasq-stop "${bridge}" || cleanup_failed=1
        if [[ -n "${applied_server}" && -n "${prefix}" ]] \
          && ! "${helper}" bridge-addr-del "${bridge}" "${applied_server}/${prefix}"; then
          cleanup_failed=1
        else
          # Only once the address is gone: never leave it unguarded.
          "${helper}" bridge-guard-remove "${bridge}" || cleanup_failed=1
        fi
        if [[ "${cleanup_failed}" -eq 1 ]]; then
          echo "WARN: failed to remove disabled DHCP state from bridge ${bridge}." >&2
          failed=$((failed + 1))
          continue
        fi
      fi
      applied=$((applied + 1))
    done <<< "${rows}"
  done < <(find "${labs_dir}" -type f -name '*.json' -print0 | sort -z)

  echo "Bridge DHCP reconciliation: applied=${applied} skipped=${skipped} failed=${failed}."
  return 0
}

ensure_instance_id() {
  local id_dir="/etc/nova-ve"
  local id_file="${id_dir}/instance_id"
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ ensure ${id_file} exists (idempotent)"
    return 0
  fi
  install -d -m 0755 -o root -g root "${id_dir}"
  if [[ ! -f "${id_file}" ]] || [[ ! -s "${id_file}" ]]; then
    cat /proc/sys/kernel/random/uuid > "${id_file}"
    chmod 0644 "${id_file}"
    chown root:root "${id_file}"
    echo "Generated instance ID: $(cat "${id_file}")"
  else
    echo "Instance ID already exists: $(cat "${id_file}")"
  fi
}

require_target_host
if [[ "${DRY_RUN}" -eq 0 ]]; then
  require_trusted_provisioning_source
  cd -- "${REPO_ROOT}"
  unset PYTHONPATH PYTHONHOME
fi
ensure_service_account
resolve_app_identity

run apt-get update
# NOTE: we do NOT install the apt ``dynamips`` package. Ubuntu's stock
# 0.2.14 (built Dec 2025 for resolute) segfaults on ``vm start`` for
# c3725 in hypervisor mode — confirmed reproducer logged with a core
# dump but no useful stderr. We build the GNS3 community fork (0.2.26,
# many crash fixes) from source instead via ``install_dynamips``.
# ``cmake``, ``libelf-dev``, ``libpcap-dev`` are Dynamips/uBridge build deps.
# ``libcap2-bin`` provides setcap so uBridge can attach TAP/raw sockets when
# launched by the nova-ve service account.
# IOL/IOU images are commonly 32-bit i386 ELF binaries. The lib32*/libc6-i386
# runtime packages provide /lib/ld-linux.so.2 and common 32-bit shared libs.
run apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  sudo \
  jq \
  openssl \
  build-essential \
  libpq-dev \
  python3-dev \
  postgresql \
  postgresql-contrib \
  caddy \
  docker.io \
  docker-compose-v2 \
  dnsmasq-base \
  nftables \
  iproute2 \
  python3 \
  python3-venv \
  nodejs \
  npm \
  qemu-system-x86 \
  qemu-utils \
  cmake \
  libelf-dev \
  libpcap-dev \
  libcap2-bin \
  libc6-i386 \
  lib32gcc-s1 \
  lib32stdc++6 \
  lib32z1

# Build + install dynamips 0.2.26 (GNS3 community fork). Idempotent:
# skipped if /usr/local/bin/dynamips is already at that version or
# newer. See note above for why we don't use the apt package.
install_bridge_cloud_helpers() {
  # Bridge-Cloud Phase B/C scripts.  Installed on every provision run so
  # the post-boot service has a stable location regardless of whether the
  # naming flip has already happened.
  local marker_src="${REPO_ROOT}/deploy/scripts/nova-ve-marker.sh"
  local marker_dst="/opt/nova-ve/bin/nova-ve-marker.sh"
  local netplan_src="${REPO_ROOT}/deploy/scripts/nova-ve-netplan-gen.py"
  local netplan_dst="/opt/nova-ve/bin/nova-ve-netplan-gen.py"
  local backup_src="${REPO_ROOT}/deploy/scripts/nova-ve-backup.py"
  local backup_dst="/opt/nova-ve/bin/nova-ve-backup.py"
  local phase_src="${REPO_ROOT}/deploy/scripts/nova-ve-bridge-cloud.sh"
  local phase_dst="/opt/nova-ve/bin/nova-ve-bridge-cloud.sh"
  local unit_src="${REPO_ROOT}/deploy/scripts/nova-ve-postboot.service.tpl"
  local unit_dst="/etc/systemd/system/nova-ve-postboot.service"
  local learning_src="${REPO_ROOT}/deploy/scripts/nova-ve-bridge-cloud-learning.sh"
  local learning_dst="/opt/nova-ve/bin/nova-ve-bridge-cloud-learning.sh"
  local learning_unit_src="${REPO_ROOT}/deploy/scripts/nova-ve-bridge-cloud-learning.service.tpl"
  local learning_unit_dst="/etc/systemd/system/nova-ve-bridge-cloud-learning.service"
  install -d -o root -g root -m 0755 /opt/nova-ve/bin
  install -d -o root -g root -m 0755 /etc/nova-ve
  install -m 0644 -o root -g root "${marker_src}" "${marker_dst}"
  install -m 0755 -o root -g root "${netplan_src}" "${netplan_dst}"
  install -m 0755 -o root -g root "${backup_src}" "${backup_dst}"
  install -m 0750 -o root -g root "${phase_src}" "${phase_dst}"
  install -m 0644 -o root -g root "${unit_src}" "${unit_dst}"
  install -m 0750 -o root -g root "${learning_src}" "${learning_dst}"
  install -m 0644 -o root -g root "${learning_unit_src}" "${learning_unit_dst}"
  systemctl daemon-reload 2>/dev/null || true
  systemctl enable nova-ve-bridge-cloud-learning.service 2>/dev/null || true
}

bridge_cloud_marker_state() {
  local marker=/etc/nova-ve/bridge-cloud.state
  if [[ -f "${marker}" ]]; then
    cat "${marker}" 2>/dev/null || echo absent
  else
    echo absent
  fi
}

bridge_cloud_cleanup_stale_transitional() {
  # Idempotent cleanup of the Phase B transitional netplan if it
  # lingers on a host whose marker is "complete".  Hosts provisioned
  # before the Phase C cleanup landed (commit 5454520) left this file
  # in place, which causes systemd-networkd to re-apply eth0's L3
  # config on every reconfigure — re-creating the dual-IP regression
  # on both the physical uplink and its bridge, along with a second
  # default route via the uplink.
  #
  # Safe to run unconditionally on every provision: only acts when the
  # marker says "complete" AND the file is present.
  #
  # IMPORTANT: this function deliberately does NOT call `netplan apply`.
  # `netplan apply` triggers `systemd-networkd` to issue RTM_DELROUTE
  # on every iface as part of the reconfigure cycle, then attempts to
  # re-add routes once carriers settle.  With a bridge whose slave
  # briefly flickers during reconfigure, the route re-add can silently
  # drop — and the host loses its default route despite the YAML being
  # correct, leaving it unreachable.  We instead make surgical kernel-
  # level changes (flush, route-del) and refresh networkd's view via
  # `netplan generate` + `networkctl reload`, which do not disrupt
  # carriers.
  local transitional=/etc/netplan/50-nova-ve-transitional.yaml
  [[ -f "${transitional}" ]] || return 0
  local state
  state="$(bridge_cloud_marker_state)"
  [[ "${state}" == "complete" ]] || return 0
  echo "bridge-cloud: removing stale Phase B transitional netplan (state=complete)"
  # Capture the current default-route gateway BEFORE any changes so we
  # can restore it if the per-iface route-del incidentally takes out
  # the bridge route.
  local pre_gw
  pre_gw="$(ip route show default 2>/dev/null | awk '/^default/ {print $3; exit}')"

  rm -f "${transitional}"

  # Flush any lingering inet on physical uplinks (the IP belongs only
  # on the bridge now) and drop the duplicate default route the
  # transitional netplan installed via the physical iface.
  local d iface gw
  for d in /sys/class/net/eth*; do
    [[ -d "${d}" ]] || continue
    iface="$(basename "${d}")"
    [[ "${iface}" =~ ^eth[0-9]+$ ]] || continue
    if ip -4 addr show dev "${iface}" 2>/dev/null | grep -q 'inet '; then
      ip -4 addr flush dev "${iface}" 2>/dev/null || true
      echo "bridge-cloud: flushed stale inet on ${iface}"
    fi
    gw="$(ip route show default 2>/dev/null | awk -v ifn="${iface}" '$1=="default" && $NF==ifn {print $3; exit}')"
    if [[ -n "${gw}" ]]; then
      ip route del default via "${gw}" dev "${iface}" 2>/dev/null || true
      echo "bridge-cloud: removed stale default route via ${gw} dev ${iface}"
    fi
  done

  # Refresh networkd's config view without disrupting carriers.  This
  # ensures a later `networkctl reconfigure` won't re-apply the now-
  # deleted transitional address.  `netplan generate` re-renders the
  # /run/systemd/network/ files; `networkctl reload` makes networkd
  # re-read them.  Neither call removes or re-adds kernel routes.
  netplan generate 2>/dev/null || true
  networkctl reload 2>/dev/null || true

  # Belt-and-suspenders: if any of the surgical changes incidentally
  # took out the bridge's default route, restore it.  This shouldn't
  # happen with the per-iface awk filter above, but we treat the host
  # losing reachability as a hard failure to avoid.
  if [[ -n "${pre_gw}" ]] && ! ip route show default 2>/dev/null | grep -q "via ${pre_gw} dev br-eth0"; then
    ip route replace default via "${pre_gw}" dev br-eth0 2>/dev/null || true
    echo "bridge-cloud: restored default route via ${pre_gw} dev br-eth0"
  fi
}

bridge_cloud_renderer_supported() {
  # Returns 0 if no /etc/netplan file declares ``renderer: NetworkManager``.
  if [[ ! -d /etc/netplan ]]; then
    return 0
  fi
  if grep -qrE '^\s*renderer:\s*NetworkManager' /etc/netplan/ 2>/dev/null; then
    return 1
  fi
  return 0
}

bridge_cloud_physical_ifaces() {
  # Phase C view: enumerate already-renamed eth* physical interfaces.
  for d in /sys/class/net/*; do
    local iface
    iface="$(basename "$d")"
    [[ "${iface}" == "lo" ]] && continue
    [[ ! -e "$d/device" ]] && continue
    [[ "${iface}" =~ ^eth[0-9]+$ ]] || continue
    echo "${iface}"
  done | sort -V
}

bridge_cloud_predictable_ifaces_sorted() {
  # Phase B view: enumerate every non-loopback PHYSICAL wired Ethernet iface
  # (any name — predictable ``ens*``/``enp*``, biosdevname ``em*``/``p2p1``,
  # or already-renamed ``eth*``) sorted by PCI path so the order is stable
  # across reboots.  Skips wireless and non-Ethernet devices (which cannot
  # be enslaved to a Linux bridge).  Writes ``<pci-path>\t<iface>\t<mac>``
  # one per line.
  #
  # Used to generate MAC-pin ``.link`` files BEFORE the kernel cmdline
  # flip — at that point eth0/eth1 don't exist yet on a fresh host.
  for d in /sys/class/net/*; do
    local iface
    iface="$(basename "$d")"
    [[ "${iface}" == "lo" ]] && continue
    [[ ! -e "$d/device" ]] && continue
    [[ -d "$d/wireless" || -d "$d/phy80211" ]] && continue
    if [[ -r "$d/type" && "$(cat "$d/type" 2>/dev/null)" != "1" ]]; then
      continue
    fi
    # Resolve the PCI/USB path so the sort key is iface-name-independent.
    local devpath
    devpath="$(readlink -f "$d/device" 2>/dev/null || echo "")"
    local mac
    mac="$(cat "$d/address" 2>/dev/null || echo "")"
    [[ -z "${mac}" ]] && continue
    printf '%s\t%s\t%s\n' "${devpath}" "${iface}" "${mac}"
  done | sort -k1,1
}

bridge_cloud_selected_ifaces_sorted() {
  # Filter wired Ethernet interfaces by NOVA_VE_BRIDGE_CLOUD_IFACES (comma-
  # or space-separated list of pre-flip interface names) when set.
  local filter_raw="${NOVA_VE_BRIDGE_CLOUD_IFACES:-}"
  if [[ -z "${filter_raw}" ]]; then
    bridge_cloud_predictable_ifaces_sorted
    return 0
  fi
  local filter_padded=" ${filter_raw//,/ } "
  local devpath iface mac
  while IFS=$'\t' read -r devpath iface mac; do
    [[ -z "${iface}" ]] && continue
    if [[ "${filter_padded}" == *" ${iface} "* ]]; then
      printf '%s\t%s\t%s\n' "${devpath}" "${iface}" "${mac}"
    fi
  done < <(bridge_cloud_predictable_ifaces_sorted)
}

bridge_cloud_is_subset_selection() {
  # Returns 0 when NOVA_VE_BRIDGE_CLOUD_IFACES selects strictly fewer than
  # all detected wired Ethernet interfaces.
  [[ -n "${NOVA_VE_BRIDGE_CLOUD_IFACES:-}" ]] || return 1
  local total selected
  total="$(bridge_cloud_predictable_ifaces_sorted | wc -l | tr -d ' ')"
  selected="$(bridge_cloud_selected_ifaces_sorted | wc -l | tr -d ' ')"
  (( selected > 0 && selected < total ))
}

bridge_cloud_install_mac_pin_files() {
  # MAC-pin .link files are required on BOTH bare-metal AND VMs.
  # ``net.ifnames=0 biosdevname=0`` alone does NOT force ``ens*``/``enp*``
  # → ``ethN`` on Ubuntu 26.04 because systemd-networkd's default
  # ``99-default.link`` carries ``NamePolicy=keep kernel database onboard
  # slot path``, which still picks the predictable name from the kernel
  # ID database (e.g. vmxnet3 → ``ens192``).  An explicit ``.link`` file
  # with ``NamePolicy=`` (empty) + ``Name=ethN`` overrides this.
  install -d -o root -g root -m 0755 /etc/systemd/network
  rm -f /etc/systemd/network/10-nova-ve-eth*.link
  local idx=0
  local devpath iface mac target path
  while IFS=$'\t' read -r devpath iface mac; do
    [[ -z "${mac}" ]] && continue
    target="eth${idx}"
    path="/etc/systemd/network/10-nova-ve-${target}.link"
    cat > "${path}" <<EOF
# Generated by deploy/scripts/provision-ubuntu-2604.sh
# Pin ${iface} (${mac}) → ${target} so the Bridge-Cloud flip maps this
# physical NIC to the expected ethN regardless of PCI enumeration changes.
[Match]
MACAddress=${mac}

[Link]
Name=${target}
NamePolicy=
EOF
    chmod 0644 "${path}"
    chown root:root "${path}"
    idx=$((idx + 1))
  done < <(bridge_cloud_selected_ifaces_sorted)
  if [[ "${idx}" -eq 0 ]]; then
    echo "bridge-cloud: no selected physical wired interfaces with a MAC found; nothing to pin" >&2
  else
    echo "bridge-cloud: wrote ${idx} MAC-pin .link file(s) under /etc/systemd/network/"
  fi
}

bridge_cloud_write_transitional_netplan() {
  # The cloud-init / Ubuntu Server default netplan typically pins the
  # NIC name with ``set-name: ens192`` plus a ``match: macaddress`` block.
  # netplan compiles this into ``/run/udev/rules.d/99-netplan-ens192.rules``
  # which renames the device back to ``ens192`` AFTER our 10-nova-ve-eth0
  # .link file has set it to ``eth0`` — defeating the whole flip.
  #
  # For full-host selection, Phase B replaces /etc/netplan with a transitional
  # config whose ethernets entries are named ``eth0``, ``eth1``, ... (matched
  # by MAC).  For subset selection (e.g. secondary NICs only), existing
  # netplan files for unselected interfaces are left untouched.
  local subset=0
  if bridge_cloud_is_subset_selection; then
    subset=1
  fi

  install -d -o root -g root -m 0755 /etc/nova-ve
  local pre_backup
  pre_backup="/etc/nova-ve/netplan.backup.phase-b.$(date +%s)"
  install -d -o root -g root -m 0700 "${pre_backup}"
  shopt -s nullglob
  for f in /etc/netplan/*.yaml; do
    cp -p "$f" "${pre_backup}/"
    if [[ "${subset}" -eq 0 ]]; then
      rm -f "$f"
    fi
  done
  shopt -u nullglob

  if [[ "${subset}" -eq 0 ]]; then
    # Suppress cloud-init's network config so it doesn't re-generate the
    # ens-pinned netplan on every boot.  This is the documented opt-out
    # mechanism in https://cloudinit.readthedocs.io/en/latest/topics/network-config.html
    install -d -o root -g root -m 0755 /etc/cloud/cloud.cfg.d
    cat > /etc/cloud/cloud.cfg.d/99-nova-ve-disable-network-config.cfg <<'EOF'
# Nova-VE Bridge-Cloud: cloud-init network re-generation is disabled so
# the operator-managed /etc/netplan files persist across reboots.
network: {config: disabled}
EOF
    chmod 0644 /etc/cloud/cloud.cfg.d/99-nova-ve-disable-network-config.cfg
  else
    echo "bridge-cloud: subset selection active — preserving existing /etc/netplan files for unselected interfaces"
  fi

  # Save the source ↔ target mapping for Phase C to migrate L3 config
  # from the original (ens*/enp*) stanzas onto the bridges.
  echo "${pre_backup}" > /etc/nova-ve/.bridge-cloud-source-netplan
  chmod 0600 /etc/nova-ve/.bridge-cloud-source-netplan

  # Build a transitional netplan that preserves the original L3 config
  # (addresses, routes, nameservers, dhcp) by MAC- or name-matched migration.
  # POST-flip names (``eth0``, ``eth1``, …) consistent with the MAC-pin
  # ``.link`` files.  Phase C later replaces this file with the full
  # Bridge-Cloud bridges config.
  local idx=0
  local devpath iface mac
  local -a iface_macs=()
  local -a iface_origs=()
  local -a target_ifaces=()
  local -a orig_pairs=()
  while IFS=$'\t' read -r devpath iface mac; do
    [[ -z "${mac}" ]] && continue
    target_ifaces+=("eth${idx}")
    iface_macs+=("--iface-mac" "eth${idx}:${mac}")
    iface_origs+=("--iface-orig" "eth${idx}:${iface}")
    orig_pairs+=("eth${idx}:${iface}")
    idx=$((idx + 1))
  done < <(bridge_cloud_selected_ifaces_sorted)

  NOVA_VE_BRIDGE_CLOUD_TARGET_IFACES="${target_ifaces[*]}"
  NOVA_VE_BRIDGE_CLOUD_ORIG_IFACES="${orig_pairs[*]}"
  bridge_cloud_write_env_file

  local out=/etc/netplan/50-nova-ve-transitional.yaml
  if [[ ${#target_ifaces[@]} -gt 0 ]]; then
    if [[ "${subset}" -eq 1 ]]; then
      # Strip only the selected interface stanzas from preserved netplan files
      # so their old set-name/match rules do not fight our MAC-pin .link files.
      /opt/nova-ve/bin/nova-ve-netplan-gen.py \
        --prune-dir /etc/netplan \
        "${iface_macs[@]}" \
        "${iface_origs[@]}" \
        "${target_ifaces[@]}"
    fi
    /opt/nova-ve/bin/nova-ve-netplan-gen.py \
      --transitional \
      --migrate-from "${pre_backup}" \
      --out "${out}" \
      "${iface_macs[@]}" \
      "${iface_origs[@]}" \
      "${target_ifaces[@]}"
    chmod 0600 "${out}"
    chown root:root "${out}"
    echo "bridge-cloud: wrote transitional netplan ${out} (${idx} iface(s))"
  else
    echo "bridge-cloud: WARN no selected physical wired ifaces found for transitional netplan" >&2
  fi
  echo "bridge-cloud: original netplan backed up to ${pre_backup}"
}

bridge_cloud_append_kernel_cmdline() {
  # Idempotent: only append if substring not already present.
  local grub=/etc/default/grub
  if [[ ! -f "${grub}" ]]; then
    echo "bridge-cloud: ${grub} missing; cannot configure kernel cmdline" >&2
    return 1
  fi
  if grep -qE 'GRUB_CMDLINE_LINUX=.*net\.ifnames=0' "${grub}" \
     && grep -qE 'GRUB_CMDLINE_LINUX=.*biosdevname=0' "${grub}"; then
    return 0
  fi
  cp -p "${grub}" "${grub}.nova-ve-bak.$(date +%s)"
  sed -i -E '
    s|^(GRUB_CMDLINE_LINUX=)"([^"]*)"$|\1"\2 net.ifnames=0 biosdevname=0"|
    s/  +/ /g
    s/" /"/
  ' "${grub}"
}

bridge_cloud_write_env_file() {
  local env_file="${NOVA_VE_BRIDGE_CLOUD_ENV_FILE:-/etc/nova-ve/bridge-cloud.env}"
  local skip_gw="${NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK-}"
  local target_ifaces="${NOVA_VE_BRIDGE_CLOUD_TARGET_IFACES-}"
  local orig_ifaces="${NOVA_VE_BRIDGE_CLOUD_ORIG_IFACES-}"

  # Preserve existing persisted values when the caller left a variable unset.
  if [[ -f "${env_file}" && ! -L "${env_file}" && -r "${env_file}" ]]; then
    local existing_skip="" existing_targets="" existing_origs=""
    existing_skip="$(awk -F= '/^NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK=/{print $2}' "${env_file}" | tail -n1)"
    existing_targets="$(awk -F= '/^NOVA_VE_BRIDGE_CLOUD_TARGET_IFACES=/{print $2}' "${env_file}" | tail -n1)"
    existing_origs="$(awk -F= '/^NOVA_VE_BRIDGE_CLOUD_ORIG_IFACES=/{print $2}' "${env_file}" | tail -n1)"
    existing_skip="${existing_skip#\"}"; existing_skip="${existing_skip%\"}"
    existing_targets="${existing_targets#\"}"; existing_targets="${existing_targets%\"}"
    existing_origs="${existing_origs#\"}"; existing_origs="${existing_origs%\"}"
    [[ -z "${skip_gw}" ]] && skip_gw="${existing_skip}"
    [[ -z "${target_ifaces}" ]] && target_ifaces="${existing_targets}"
    [[ -z "${orig_ifaces}" ]] && orig_ifaces="${existing_origs}"
  fi

  local -a lines=()
  if [[ "${skip_gw}" == "1" ]]; then
    lines+=("NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK=1")
  fi
  if [[ -n "${target_ifaces}" ]]; then
    lines+=("NOVA_VE_BRIDGE_CLOUD_TARGET_IFACES=\"${target_ifaces}\"")
  fi
  if [[ -n "${orig_ifaces}" ]]; then
    lines+=("NOVA_VE_BRIDGE_CLOUD_ORIG_IFACES=\"${orig_ifaces}\"")
  fi

  if [[ ${#lines[@]} -gt 0 ]]; then
    install -d -o root -g root -m 0755 "$(dirname "${env_file}")"
    {
      echo "# Generated by deploy/scripts/provision-ubuntu-2604.sh"
      echo "# Loaded by nova-ve-postboot.service across the Phase B -> Phase C reboot."
      printf '%s\n' "${lines[@]}"
    } > "${env_file}"
    chmod 0600 "${env_file}"
    chown root:root "${env_file}"
    echo "bridge-cloud: persisted overrides to ${env_file}"
  elif [[ "${NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK:-}" == "0" && -f "${env_file}" ]]; then
    rm -f "${env_file}"
    echo "bridge-cloud: cleared ${env_file} (NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK=0)"
  fi
}

bridge_cloud_flip() {
  # Plan §5 — Phase B "naming flip" + scaffolding install.  Idempotent and
  # destructive (triggers a reboot when the marker is absent).  Re-runs on
  # already-migrated hosts short-circuit.  See
  # .omc/plans/bridge-cloud-feature.md §2 D4 / §4.1.
  if [[ "${NOVA_VE_SKIP_BRIDGE_CLOUD:-0}" == "1" ]]; then
    echo "bridge-cloud: NOVA_VE_SKIP_BRIDGE_CLOUD=1; skipping"
    return 0
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "+ bridge_cloud_flip (dry-run; no host changes)"
    return 0
  fi

  install_bridge_cloud_helpers
  bridge_cloud_write_env_file
  # Idempotent guard: if a previous provision left the Phase B
  # transitional netplan on disk after Phase C completed, remove it
  # before doing anything else so subsequent networkctl reconfigure
  # calls don't re-create the dual-IP regression on eth0.
  bridge_cloud_cleanup_stale_transitional

  local state
  state="$(bridge_cloud_marker_state)"

  # State-aware re-run: auto-recover when the on-disk state contradicts
  # the marker.  Examples we want to fix without operator intervention:
  #   * marker=complete but ``br-eth0`` missing (e.g. snapshot revert)
  #   * marker=rollback-applied but rename succeeded after recovery
  #     and the host has eth0 ready for Phase C
  #   * marker=naming-flipped but the post-boot service finished
  #     successfully (shouldn't happen; defensive)
  # NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD=1 forces a fresh Phase B regardless
  # of marker — useful when an operator has manually corrected a host
  # and wants the provision script to re-run end-to-end.
  if [[ "${NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD:-0}" == "1" ]]; then
    echo "bridge-cloud: NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD=1; clearing marker (was=${state})"
    rm -f /etc/nova-ve/bridge-cloud.state
    state="absent"
  fi

  case "${state}" in
    complete)
      if [[ -e /sys/class/net/br-eth0 ]]; then
        echo "bridge-cloud: already migrated, state=complete; skipping"
        return 0
      fi
      echo "bridge-cloud: marker=complete but br-eth0 missing — auto-recovery"
      rm -f /etc/nova-ve/bridge-cloud.state
      state="absent"
      ;;
    rollback-applied|rollback-applied-emergency)
      # Phase C ran and rolled back.  If the host is still on a
      # pre-flip iface (ens*/enp*/em*), it's safe to retry from
      # scratch — the rollback brought us back to the same starting
      # state.  If eth0 exists already, restart Phase C only.
      if [[ -e /sys/class/net/br-eth0 ]]; then
        echo "bridge-cloud: marker=${state} but br-eth0 already exists; assuming complete"
        source /opt/nova-ve/bin/nova-ve-marker.sh
        _write_marker_atomic complete
        return 0
      fi
      if [[ -e /sys/class/net/eth0 ]]; then
        echo "bridge-cloud: marker=${state} but eth0 ready — retrying Phase C"
        source /opt/nova-ve/bin/nova-ve-marker.sh
        _write_marker_atomic naming-flipped
        systemctl enable nova-ve-postboot.service 2>/dev/null || true
        systemctl restart nova-ve-postboot.service 2>/dev/null || true
        return 0
      fi
      echo "bridge-cloud: marker=${state}, no eth0/br-eth0 — auto-retrying Phase B"
      rm -f /etc/nova-ve/bridge-cloud.state
      state="absent"
      ;;
    unsupported-renderer)
      # The operator must remove the NetworkManager-managed netplan
      # before re-running.  Don't loop.
      echo "bridge-cloud: marker=unsupported-renderer; manual cleanup required" >&2
      echo "             see deploy/RECOVERY.md for the migration steps" >&2
      return 0
      ;;
    naming-flipped)
      # Post-boot service installed; bridge phase already enabled or done.
      systemctl enable nova-ve-postboot.service 2>/dev/null || true
      # If eth0 already exists, the reboot already happened — kick the
      # post-boot service so Phase C finishes on this same invocation.
      if [[ -e /sys/class/net/eth0 ]]; then
        echo "bridge-cloud: naming-flipped + eth0 present — re-firing Phase C"
        systemctl restart nova-ve-postboot.service 2>/dev/null || true
        return 0
      fi
      echo "bridge-cloud: naming-flipped marker present; post-boot service enabled"
      return 0
      ;;
  esac

  if ! bridge_cloud_renderer_supported; then
    echo "bridge-cloud: NetworkManager renderer detected — refusing naming flip" >&2
    source /opt/nova-ve/bin/nova-ve-marker.sh
    _write_marker_atomic unsupported-renderer
    return 0
  fi

  if [[ -z "$(bridge_cloud_selected_ifaces_sorted)" ]]; then
    echo "bridge-cloud: no matching wired Ethernet interfaces selected; skipping Bridge-Cloud flip" >&2
    return 0
  fi

  bridge_cloud_install_mac_pin_files
  bridge_cloud_write_transitional_netplan
  if bridge_cloud_is_subset_selection; then
    echo "bridge-cloud: subset selection active — skipping global GRUB net.ifnames=0 flip (using MAC-pin .link files only)"
  else
    bridge_cloud_append_kernel_cmdline
    update-grub
  fi

  # Rebuild initramfs so the MAC-pin ``.link`` files reach the kernel
  # before the network driver loads.  Without this, vmxnet3 (and most
  # early-bound NIC drivers) name the device using the in-initramfs copy
  # of ``/etc/systemd/network/`` — which lacks our pin file — and the
  # post-boot udev rename only fires when the device first appears.
  if command -v update-initramfs >/dev/null 2>&1; then
    update-initramfs -u
  fi

  systemctl daemon-reload
  systemctl enable nova-ve-postboot.service

  # shellcheck disable=SC1091
  source /opt/nova-ve/bin/nova-ve-marker.sh
  _write_marker_atomic naming-flipped

  # When invoked by install.sh (NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT=1) we do NOT
  # reboot here: the wrapper still has to write nova-ve-install-summary.md (the
  # only on-disk record of the generated admin password) and print the
  # credentials banner.  Rebooting inline races that work and usually wins, so
  # fresh installs ended up with no summary on disk.  Instead we drop a tmpfs
  # sentinel (auto-cleared on the next boot) and let install.sh run the
  # countdown + reboot as its very last step.  Standalone provisioner runs
  # leave the flag unset and reboot inline exactly as before.
  if [[ "${NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT:-0}" == "1" ]]; then
    : > "${BRIDGE_CLOUD_REBOOT_SENTINEL}"
    echo "bridge-cloud: naming flip staged; reboot deferred to installer."
    return 0
  fi

  bridge_cloud_reboot_now
}

# Print the abort banner, count down, then reboot.  Shared by the standalone
# provisioner path and by install.sh's deferred-reboot path.
bridge_cloud_reboot_now() {
  echo
  echo "==============================================================="
  echo "  bridge-cloud: reboot required to apply the iface naming flip"
  echo "  Press Ctrl-C within 30 seconds to abort."
  echo "==============================================================="
  for i in $(seq 30 -1 1); do
    echo "[bridge-cloud] reboot in ${i}s — Ctrl-C to abort"
    sleep 1
  done
  # ``--ignore-inhibitors`` overrides block-mode inhibitors (e.g. the
  # ``unattended-upgrades-shutdown`` lock that fires during apt cycles).
  # ``--no-block`` returns immediately so systemd-shutdown can proceed.
  systemctl reboot --ignore-inhibitors --no-block || systemctl --force --force reboot
}

install_dynamips() {
  local target=/usr/local/bin/dynamips
  local desired_version="0.2.26"
  if [[ -x "${target}" ]] && "${target}" --version 2>&1 | grep -q "${desired_version}"; then
    echo "dynamips ${desired_version} already installed at ${target}; skipping build."
    return 0
  fi
  local src=/var/lib/nova-ve/.build/dynamips
  run mkdir -p "${src}"
  if [[ ! -d "${src}/.git" ]]; then
    run git clone --depth=1 --branch=v"${desired_version}" \
      https://github.com/GNS3/dynamips.git "${src}"
  elif [[ "$(git -C "${src}" describe --tags --exact-match 2>/dev/null)" != "v${desired_version}" ]]; then
    # Existing checkout is pinned to an older tag; move it to the desired one
    # or the rebuild below would reinstall the old version. Store the tag
    # locally (plain FETCH_HEAD fetches don't) so the describe check above
    # passes on the next run.
    run git -C "${src}" fetch --depth=1 origin \
      "refs/tags/v${desired_version}:refs/tags/v${desired_version}"
    run git -C "${src}" checkout --force "refs/tags/v${desired_version}"
  fi
  run bash -c "cd '${src}' && mkdir -p build && cd build && cmake .. -DCMAKE_BUILD_TYPE=Release -DBUILD_NVRAM_EXPORT=ON >/dev/null && make -j\$(nproc) >/dev/null"
  run install -m 0755 "${src}/build/stable/dynamips" "${target}"
  if [[ -x "${src}/build/nvram_export/nvram_export" ]]; then
    run install -m 0755 "${src}/build/nvram_export/nvram_export" /usr/local/bin/nvram_export
  fi
  "${target}" --version 2>&1 | sed -n '1p' || true
}
install_dynamips

install_ubridge() {
  local target=/usr/local/bin/ubridge
  local desired_version="0.9.19"
  if [[ -x "${target}" ]] && "${target}" -v 2>&1 | grep -q "${desired_version}"; then
    echo "uBridge ${desired_version} already installed at ${target}; refreshing capabilities."
    run setcap cap_net_admin,cap_net_raw+ep "${target}"
    return 0
  fi
  local src=/var/lib/nova-ve/.build/ubridge
  run mkdir -p "${src}"
  if [[ ! -d "${src}/.git" ]]; then
    run git clone --depth=1 --branch=v"${desired_version}" \
      https://github.com/GNS3/ubridge.git "${src}"
  fi
  run bash -c "cd '${src}' && make -j\$(nproc) >/dev/null"
  run install -m 0755 "${src}/ubridge" "${target}"
  run setcap cap_net_admin,cap_net_raw+ep "${target}"
  "${target}" -v 2>&1 | sed -n '1p' || true
}
install_ubridge

run install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0755 /var/lib/nova-ve
run install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0755 /var/lib/nova-ve/labs /var/lib/nova-ve/labs/Shared /var/lib/nova-ve/images /var/lib/nova-ve/templates /var/lib/nova-ve/tmp /var/lib/nova-ve/guacamole /var/lib/nova-ve/guacamole/db /var/lib/nova-ve/runtime "${FRONTEND_ROOT}"
run install -d -o "${APP_OWNER}" -g "${APP_GROUP}" -m 0700 /var/lib/nova-ve/iourc /var/lib/nova-ve/snippets
run chown -R "${APP_OWNER}:${APP_GROUP}" /var/lib/nova-ve
install_nova_ve_net_helper
ensure_qemu_kvm_ksm
ensure_system_dnsmasq_quiet
run systemctl enable docker
run systemctl restart docker
run usermod -aG docker "${APP_OWNER}"
if getent group kvm >/dev/null 2>&1; then
  run usermod -aG kvm "${APP_OWNER}"
fi

# Build bundled demo images (NOVA_VE_SKIP_DEMO_IMAGES=1 to skip; idempotent —
# only builds images that are not already present locally). Build failure
# does NOT abort the provisioner; the install summary records the status.
DEMO_IMAGES_STATUS_FILE=/var/lib/nova-ve/.demo-images-status
run rm -f "${DEMO_IMAGES_STATUS_FILE}"
DEMO_BUILD_CMD=(sudo -u "${APP_OWNER}" -H bash "${APP_ROOT}/deploy/scripts/build-demo-images.sh")
if [[ "${NOVA_VE_SKIP_DEMO_IMAGES:-0}" == "1" ]]; then
  DEMO_BUILD_CMD=(env NOVA_VE_SKIP_DEMO_IMAGES=1 "${DEMO_BUILD_CMD[@]}")
fi
if run "${DEMO_BUILD_CMD[@]}"; then
  if [[ "${NOVA_VE_SKIP_DEMO_IMAGES:-0}" == "1" ]]; then
    run bash -c "echo skipped > ${DEMO_IMAGES_STATUS_FILE}"
  else
    run bash -c "echo ok > ${DEMO_IMAGES_STATUS_FILE}"
  fi
else
  run bash -c "echo failed > ${DEMO_IMAGES_STATUS_FILE}"
  echo "WARN: demo-image build failed; alpine:3.22 / nova-ve/alpine-telnet / nova-ve/alpine-vnc may not be available locally for labs." >&2
fi
run chown "${APP_OWNER}:${APP_GROUP}" "${DEMO_IMAGES_STATUS_FILE}" || true

# Platform containers: make the management, browser and desktop images
# available for labs. GHCR-first (auto mode: pull the published images,
# fall back to building from the checked-out repo when the registry is
# unreachable) so installs don't pay the pip/git build fetches. Failure
# does NOT abort the provisioner; the install summary records the status.
PLATFORM_IMAGES_STATUS_FILE=/var/lib/nova-ve/.platform-images-status
run rm -f "${PLATFORM_IMAGES_STATUS_FILE}"
PLATFORM_BUILD_CMD=(sudo -u "${APP_OWNER}" -H env NOVA_VE_PLATFORM_MODE=auto bash "${APP_ROOT}/deploy/scripts/build-platform-images.sh")
if [[ "${NOVA_VE_SKIP_PLATFORM_IMAGES:-0}" == "1" ]]; then
  PLATFORM_BUILD_CMD=(env NOVA_VE_SKIP_PLATFORM_IMAGES=1 "${PLATFORM_BUILD_CMD[@]}")
fi
if run "${PLATFORM_BUILD_CMD[@]}"; then
  if [[ "${NOVA_VE_SKIP_PLATFORM_IMAGES:-0}" == "1" ]]; then
    run bash -c "echo skipped > ${PLATFORM_IMAGES_STATUS_FILE}"
  else
    run bash -c "echo ok > ${PLATFORM_IMAGES_STATUS_FILE}"
  fi
else
  run bash -c "echo failed > ${PLATFORM_IMAGES_STATUS_FILE}"
  echo "WARN: platform-image pull/build failed; management, browser and desktop images may not be available locally for labs." >&2
fi
run chown "${APP_OWNER}:${APP_GROUP}" "${PLATFORM_IMAGES_STATUS_FILE}" || true

ensure_backend_env
ensure_instance_id

ensure_database

app_python="${APP_ROOT}/backend/.venv/bin/python"
run sudo -u "${APP_OWNER}" -H "${PYTHON_BIN}" -m venv "${APP_ROOT}/backend/.venv"
run sudo -u "${APP_OWNER}" -H "${app_python}" -m pip install --upgrade pip
run sudo -u "${APP_OWNER}" -H "${app_python}" -m pip install -r "${APP_ROOT}/backend/requirements.txt"

run_app_backend() {
  # The service manager reads the same protected environment as the backend.
  run systemd-run --quiet --wait --pipe --collect --expand-environment=no \
    --uid="${APP_OWNER}" --gid="${APP_GROUP}" --working-directory="${APP_ROOT}/backend" \
    --property="EnvironmentFile=${ENV_FILE}" -- "$@"
}

run_app_backend "${app_python}" -m alembic upgrade head
run_app_backend "${app_python}" -m scripts.seed
run sudo -u "${APP_OWNER}" -H env NOVA_VE_FRONTEND_ROOT="${FRONTEND_ROOT}" \
  bash "${APP_ROOT}/deploy/scripts/build-frontend.sh"
run "${GUACAMOLE_COMPOSE_SCRIPT}"

render_template "${CADDY_TEMPLATE}" /etc/caddy/Caddyfile
render_template "${BACKEND_SERVICE_TEMPLATE}" /etc/systemd/system/nova-ve-backend.service
run caddy validate --config /etc/caddy/Caddyfile

run systemctl daemon-reload
run systemctl enable docker
run systemctl enable postgresql
run systemctl enable caddy
run systemctl enable nova-ve-backend
run systemctl restart docker
run systemctl restart postgresql
run systemctl restart nova-ve-backend
run systemctl restart caddy

reconcile_nat_cloud_runtime
reconcile_bridge_dhcp_runtime

run "${REPO_ROOT}/deploy/scripts/smoke-check.sh"

if [[ "${DRY_RUN}" -eq 0 ]]; then
  echo "Bootstrap admin credentials are stored in ${ENV_FILE}."
fi

# Bridge-Cloud naming flip + post-boot scaffolding.  Always-on with a
# 30-second Ctrl-C abort window per plan §2 D4.  Re-runs on already-
# migrated hosts log "already migrated" and return without rebooting.
# When run under install.sh the actual reboot is deferred to the wrapper
# (NOVA_VE_BRIDGE_CLOUD_DEFER_REBOOT=1) so the install summary is written
# first; standalone runs reboot inline.
bridge_cloud_flip
