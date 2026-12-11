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
#          openssl, dnsmasq-base, nftables, iproute2, qemu-system-x86, qemu-utils,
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
#   NOVA_VE_BRIDGE_CLOUD_IFACES        comma-separated wired interfaces to
#                                      bridge (e.g. "ens224" or "ens192,ens224")
#   NOVA_VE_FORCE_BRIDGE_CLOUD         set 1 to override custom-netplan safety
#                                      pause in unattended runs
#   NOVA_VE_NONINTERACTIVE             set 1 (or pass --yes) for unattended
#                                      easy-mode install with safe defaults
#   NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK set 1 (or pass --skip-gw-check) to skip
#                                      the post-reboot gateway reachability
#                                      check on br-eth0 (persisted across
#                                      reboot to /etc/nova-ve/bridge-cloud.env)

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

install_usage() {
  cat <<'EOF'
Usage: sudo bash install.sh [options]

Options:
  -y, --yes                        Non-interactive easy mode (safe defaults)
      --skip-bridge-cloud          Skip Bridge-Cloud setup (NAT-Cloud still works)
      --bridge-cloud-ifaces=LIST   Comma-separated wired Ethernet interfaces to bridge
      --force-bridge-cloud         Proceed with Bridge-Cloud even if custom netplan is detected
      --skip-gw-check              Skip post-reboot gateway reachability check on br-eth0
      --configure-bridge-cloud     Re-open Bridge-Cloud selection on an installed host
  -h, --help                       Show this help message and exit
EOF
}

parse_install_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help)
        install_usage
        exit 0
        ;;
      -y|--yes)
        NOVA_VE_NONINTERACTIVE=1
        shift
        ;;
      --skip-bridge-cloud)
        NOVA_VE_SKIP_BRIDGE_CLOUD=1
        shift
        ;;
      --bridge-cloud-ifaces=*)
        NOVA_VE_BRIDGE_CLOUD_IFACES="${1#*=}"
        shift
        ;;
      --bridge-cloud-ifaces)
        if [[ $# -lt 2 ]]; then
          echo "install.sh: --bridge-cloud-ifaces requires a value" >&2
          exit 2
        fi
        NOVA_VE_BRIDGE_CLOUD_IFACES="$2"
        shift 2
        ;;
      --force-bridge-cloud)
        NOVA_VE_FORCE_BRIDGE_CLOUD=1
        shift
        ;;
      --skip-gw-check)
        NOVA_VE_BRIDGE_CLOUD_SKIP_GW_CHECK=1
        shift
        ;;
      --configure-bridge-cloud)
        NOVA_VE_CONFIGURE_BRIDGE_CLOUD=1
        NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD=1
        shift
        ;;
      *)
        echo "install.sh: unknown option '$1' (run with --help for usage)" >&2
        exit 2
        ;;
    esac
  done
}

parse_install_args "$@"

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

bridge_cloud_inspect_netplan() {
  local netplan_dir="${1:-/etc/netplan}"
  [[ -d "${netplan_dir}" ]] || return 0

  local -a warnings=()
  local -a yaml_files=()
  local f base section
  shopt -s nullglob
  for f in "${netplan_dir}"/*.yaml; do
    base="$(basename "${f}")"
    case "${base}" in
      50-nova-ve-transitional.yaml|60-nova-ve-bridge-cloud.yaml) continue ;;
    esac
    yaml_files+=("${f}")
    if grep -qE '^[[:space:]]*renderer:[[:space:]]*NetworkManager([[:space:]]|#|$)' "${f}" 2>/dev/null; then
      warnings+=("NetworkManager renderer detected in ${f} (Bridge-Cloud requires systemd-networkd)")
    fi
    for section in vlans bonds bridges wifis tunnels vrfs modems dummy-devices; do
      if grep -qE "^[[:space:]]*${section}:([[:space:]]|#|$)" "${f}" 2>/dev/null; then
        warnings+=("Custom netplan section '${section}:' in ${f} would be removed or ignored by full Bridge-Cloud migration")
      fi
    done
  done
  shopt -u nullglob

  if (( ${#yaml_files[@]} > 1 )); then
    warnings+=("Multiple netplan files detected (${#yaml_files[@]} files in ${netplan_dir}); full Bridge-Cloud migration backs up and replaces them")
  fi

  if (( ${#warnings[@]} > 0 )); then
    printf '%s\n' "${warnings[@]}"
    return 1
  fi
  return 0
}

BRIDGE_CLOUD_PLAN_SUMMARY="unchanged"

configure_bridge_cloud_plan() {
  local sys_net="${NOVA_VE_SYS_CLASS_NET:-/sys/class/net}"
  local netplan_dir="${NOVA_VE_NETPLAN_DIR:-/etc/netplan}"
  local marker_file="${NOVA_VE_BRIDGE_CLOUD_MARKER:-/etc/nova-ve/bridge-cloud.state}"
  local state="absent"
  [[ -r "${marker_file}" ]] && state="$(cat "${marker_file}" 2>/dev/null || echo absent)"

  if [[ "${state}" == "complete" && -e "${sys_net}/br-eth0" ]]; then
    if [[ "${NOVA_VE_CONFIGURE_BRIDGE_CLOUD:-0}" == "1" ]]; then
      log "Bridge-Cloud is already active on this host (state=complete, br-eth0 present)."
      log "To change bridged interfaces on an already-migrated host, revert Bridge-Cloud first (see deploy/RECOVERY.md) and re-run."
      NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD=0
    else
      log "Bridge-Cloud already complete on this host; skipping pre-flight prompt."
    fi
    BRIDGE_CLOUD_PLAN_SUMMARY="already complete (br-eth0 active)"
    return 0
  fi

  local default_dev=""
  default_dev="$(ip route show default 2>/dev/null | awk '/^default/{for(i=1;i<=NF;i++) if($i=="dev"){print $(i+1); exit}}' || true)"

  local -a wired_ifaces=()
  local -a wired_macs=()
  local -a excluded_notes=()
  local d iface devpath mac
  while IFS=$'\t' read -r devpath iface mac; do
    [[ -z "${iface}" ]] && continue
    wired_ifaces+=("${iface}")
    wired_macs+=("${mac}")
  done < <(
    for d in "${sys_net}"/*; do
      [[ -e "${d}" ]] || continue
      iface="$(basename "${d}")"
      [[ "${iface}" == "lo" ]] && continue
      [[ ! -e "${d}/device" ]] && continue
      [[ -d "${d}/wireless" || -d "${d}/phy80211" ]] && continue
      if [[ -r "${d}/type" && "$(cat "${d}/type" 2>/dev/null)" != "1" ]]; then
        continue
      fi
      devpath="$(readlink -f "${d}/device" 2>/dev/null || echo "")"
      mac="$(cat "${d}/address" 2>/dev/null || echo "")"
      [[ -z "${mac}" ]] && continue
      printf '%s\t%s\t%s\n' "${devpath}" "${iface}" "${mac}"
    done | sort -k1,1
  )

  for d in "${sys_net}"/*; do
    [[ -e "${d}" ]] || continue
    iface="$(basename "${d}")"
    [[ "${iface}" == "lo" ]] && continue
    [[ ! -e "${d}/device" ]] && continue
    if [[ -d "${d}/wireless" || -d "${d}/phy80211" ]]; then
      excluded_notes+=("${iface} (wireless -- cannot be enslaved to a Linux bridge)")
    elif [[ -r "${d}/type" && "$(cat "${d}/type" 2>/dev/null)" != "1" ]]; then
      excluded_notes+=("${iface} (non-Ethernet link type $(cat "${d}/type" 2>/dev/null))")
    fi
  done

  if [[ "${NOVA_VE_SKIP_BRIDGE_CLOUD:-0}" == "1" ]]; then
    BRIDGE_CLOUD_PLAN_SUMMARY="skipped (NOVA_VE_SKIP_BRIDGE_CLOUD=1 / --skip-bridge-cloud)"
    log "Bridge-Cloud skipped by flag/env (NAT-Cloud still works without Bridge-Cloud)."
    return 0
  fi

  if (( ${#wired_ifaces[@]} == 0 )); then
    BRIDGE_CLOUD_PLAN_SUMMARY="skipped (no physical wired Ethernet interfaces detected)"
    log "WARN: no physical wired Ethernet interfaces detected; skipping Bridge-Cloud."
    NOVA_VE_SKIP_BRIDGE_CLOUD=1
    return 0
  fi

  local -a netplan_warnings=()
  local warn_line
  while IFS= read -r warn_line; do
    [[ -n "${warn_line}" ]] && netplan_warnings+=("${warn_line}")
  done < <(bridge_cloud_inspect_netplan "${netplan_dir}" || true)

  echo
  echo "=========================================================================="
  echo " Bridge-Cloud pre-flight plan"
  echo "=========================================================================="
  echo " Detected wired Ethernet interfaces:"
  local idx oper oper_up ip4 role
  for idx in "${!wired_ifaces[@]}"; do
    iface="${wired_ifaces[${idx}]}"
    mac="${wired_macs[${idx}]}"
    oper="$(cat "${sys_net}/${iface}/operstate" 2>/dev/null || echo unknown)"
    oper_up="$(printf '%s' "${oper}" | tr '[:lower:]' '[:upper:]')"
    ip4="$(ip -o -4 addr show dev "${iface}" 2>/dev/null | awk '{print $4; exit}' || true)"
    [[ -z "${ip4}" ]] && ip4="(no IPv4)"
    if [[ "${iface}" == "${default_dev}" ]]; then
      role="[mgmt / default route]"
    else
      role="[secondary]"
    fi
    printf '   [%d] * %-12s (%s)  %-7s %-18s %s\n' \
      "$((idx + 1))" "${iface}" "${mac}" "${oper_up}" "${ip4}" "${role}"
  done
  if (( ${#excluded_notes[@]} > 0 )); then
    echo " Excluded:"
    for warn_line in "${excluded_notes[@]}"; do
      echo "   - ${warn_line}"
    done
  fi
  echo
  echo " Pre-selected for Bridge-Cloud: ${wired_ifaces[*]}  (reboot required)"
  echo " Note: NAT-Cloud works out of the box even if Bridge-Cloud is skipped."
  if (( ${#netplan_warnings[@]} > 0 )); then
    echo
    echo " WARNING: Custom netplan configuration detected:"
    for warn_line in "${netplan_warnings[@]}"; do
      echo "   ! ${warn_line}"
    done
  fi
  echo "=========================================================================="

  if [[ -n "${NOVA_VE_BRIDGE_CLOUD_IFACES:-}" ]]; then
    local req found
    for req in ${NOVA_VE_BRIDGE_CLOUD_IFACES//,/ }; do
      found=0
      for iface in "${wired_ifaces[@]}"; do
        if [[ "${req}" == "${iface}" ]]; then
          found=1
          break
        fi
      done
      if (( found == 0 )); then
        echo "install.sh: requested Bridge-Cloud interface '${req}' not found among wired Ethernet interfaces (${wired_ifaces[*]})" >&2
        exit 2
      fi
    done
    BRIDGE_CLOUD_PLAN_SUMMARY="selected interfaces: ${NOVA_VE_BRIDGE_CLOUD_IFACES}"
    log "Bridge-Cloud interfaces explicitly set: ${NOVA_VE_BRIDGE_CLOUD_IFACES}"
    return 0
  fi

  local has_tty=0
  if [[ "${NOVA_VE_NONINTERACTIVE:-0}" != "1" ]] && { : </dev/tty >/dev/tty; } 2>/dev/null; then
    has_tty=1
  fi

  if (( has_tty == 0 )); then
    if (( ${#netplan_warnings[@]} > 0 )) && [[ "${NOVA_VE_FORCE_BRIDGE_CLOUD:-0}" != "1" ]]; then
      NOVA_VE_SKIP_BRIDGE_CLOUD=1
      BRIDGE_CLOUD_PLAN_SUMMARY="skipped automatically (custom netplan detected; re-run with --bridge-cloud-ifaces=... or --force-bridge-cloud)"
      log "WARN: non-interactive mode detected custom netplan; skipping Bridge-Cloud to avoid overwriting host networking."
      log "      Re-run with --bridge-cloud-ifaces=<ifaces> or --force-bridge-cloud to opt in."
    else
      BRIDGE_CLOUD_PLAN_SUMMARY="auto-selected: ${wired_ifaces[*]}"
      log "Bridge-Cloud easy mode: proceeding with ${wired_ifaces[*]}."
    fi
    return 0
  fi

  local choice=""
  if (( ${#netplan_warnings[@]} > 0 )); then
    # Custom netplan detected: pause without an auto-countdown so customized
    # networking is never silently overwritten.
    printf 'Custom netplan detected. [s] Skip Bridge-Cloud (recommended, default), [c] Customize interfaces, [f] Force overwrite: ' >/dev/tty
    IFS= read -r choice </dev/tty || choice="s"
    choice="${choice:-s}"
  else
    printf 'Press [Enter] to continue with pre-selected interfaces (auto-starts in 10s), [c] to customize, or [s] to skip: ' >/dev/tty
    if IFS= read -r -t 10 -n 1 choice </dev/tty; then
      printf '\n' >/dev/tty
    else
      printf '\n' >/dev/tty
      choice=""
    fi
  fi

  case "${choice}" in
    s|S)
      NOVA_VE_SKIP_BRIDGE_CLOUD=1
      BRIDGE_CLOUD_PLAN_SUMMARY="skipped by user (NAT-Cloud still available; run install.sh --configure-bridge-cloud later)"
      log "Skipping Bridge-Cloud per user selection."
      ;;
    c|C)
      local raw_sel="" tok num
      local -a picked=()
      printf 'Enter interface numbers to bridge (comma-separated, e.g. 2 or 1,2), "all", or "skip": ' >/dev/tty
      IFS= read -r raw_sel </dev/tty || raw_sel="skip"
      raw_sel="$(echo "${raw_sel}" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
      if [[ -z "${raw_sel}" || "${raw_sel}" == "skip" || "${raw_sel}" == "none" ]]; then
        NOVA_VE_SKIP_BRIDGE_CLOUD=1
        BRIDGE_CLOUD_PLAN_SUMMARY="skipped by user"
        log "Skipping Bridge-Cloud."
      elif [[ "${raw_sel}" == "all" ]]; then
        BRIDGE_CLOUD_PLAN_SUMMARY="selected all: ${wired_ifaces[*]}"
        log "Bridge-Cloud selected: ${wired_ifaces[*]}."
      else
        for tok in ${raw_sel//,/ }; do
          if [[ "${tok}" =~ ^[0-9]+$ ]] && (( 10#${tok} >= 1 && 10#${tok} <= ${#wired_ifaces[@]} )); then
            picked+=("${wired_ifaces[$((10#${tok} - 1))]}")
          else
            echo "install.sh: invalid interface selection '${tok}'" >&2
            exit 2
          fi
        done
        if (( ${#picked[@]} == 0 )); then
          NOVA_VE_SKIP_BRIDGE_CLOUD=1
          BRIDGE_CLOUD_PLAN_SUMMARY="skipped by user"
        else
          NOVA_VE_BRIDGE_CLOUD_IFACES="$(IFS=,; echo "${picked[*]}")"
          BRIDGE_CLOUD_PLAN_SUMMARY="custom selection: ${NOVA_VE_BRIDGE_CLOUD_IFACES}"
          log "Bridge-Cloud custom selection: ${NOVA_VE_BRIDGE_CLOUD_IFACES}"
        fi
      fi
      ;;
    f|F)
      NOVA_VE_FORCE_BRIDGE_CLOUD=1
      BRIDGE_CLOUD_PLAN_SUMMARY="forced overwrite: ${wired_ifaces[*]}"
      log "Proceeding with Bridge-Cloud (user confirmed overwrite with netplan backup)."
      ;;
    "")
      BRIDGE_CLOUD_PLAN_SUMMARY="auto-selected: ${wired_ifaces[*]}"
      log "Bridge-Cloud easy mode: proceeding with ${wired_ifaces[*]}."
      ;;
    *)
      NOVA_VE_SKIP_BRIDGE_CLOUD=1
      BRIDGE_CLOUD_PLAN_SUMMARY="skipped (unrecognized input '${choice}')"
      log "Unrecognized input '${choice}'; skipping Bridge-Cloud safely."
      ;;
  esac
}

configure_bridge_cloud_plan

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
  NOVA_VE_SKIP_BRIDGE_CLOUD="${NOVA_VE_SKIP_BRIDGE_CLOUD:-0}" \
  NOVA_VE_BRIDGE_CLOUD_IFACES="${NOVA_VE_BRIDGE_CLOUD_IFACES:-}" \
  NOVA_VE_FORCE_BRIDGE_CLOUD="${NOVA_VE_FORCE_BRIDGE_CLOUD:-0}" \
  NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD="${NOVA_VE_FORCE_RETRY_BRIDGE_CLOUD:-0}" \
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

## Bridge-Cloud (#498)

Plan: \`${BRIDGE_CLOUD_PLAN_SUMMARY}\`

- NAT-Cloud works out of the box even when Bridge-Cloud is skipped.
- To configure or customize Bridge-Cloud later: \`sudo bash ${REPO_DIR}/install.sh --configure-bridge-cloud\`.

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
| \`/opt/nova-ve/bin/nova-ve-oob-dhcp.py\` | DHCP client the net helper starts for a node's management NIC |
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
