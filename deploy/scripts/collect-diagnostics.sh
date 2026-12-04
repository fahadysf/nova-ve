#!/usr/bin/env bash
# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0
#
# nova-ve post-install diagnostics collector (#665).
#
# Gathers everything needed to diagnose installation problems into a single
# tarball: service status and journals, the Caddy front-door config, the
# webroot, HTTP probes of /, /api/health and /html5/, the (redacted) backend
# env file, install state, packages and docker/guacamole status. A REPORT.txt
# at the top of the bundle pre-analyses the common failure modes (default
# Caddy page, empty webroot, backend not listening, port conflicts, failed
# units, full disk).
#
# Usage:
#   sudo bash collect-diagnostics.sh
# or:
#   curl -fsSL https://raw.githubusercontent.com/fahadysf/nova-ve/main/deploy/scripts/collect-diagnostics.sh | sudo bash
#
# The script never restarts services or changes config state; its only
# writes are the bundle directory and tarball under /tmp (caddy validate
# runs with its state dirs redirected into the bundle). Every probe is
# failure-tolerant, so a half-installed host still produces a bundle.
#
# Secrets (admin password, SECRET_KEY, database passwords) are redacted from
# /etc/nova-ve/backend.env before they enter the bundle; the install summary
# and db_password file are recorded as present/absent only, never copied.
#
# Override knobs (env):
#   NOVA_VE_DIAG_OUT   parent directory for the bundle (default /tmp)

set -uo pipefail

log() { printf '[collect-diagnostics] %s\n' "$*"; }

if [[ "${1:-}" == "-h" || "${1:-}" == "--help" ]]; then
  if [[ -r "${BASH_SOURCE[0]:-}" ]]; then
    sed -n '2,30p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
  else
    echo "Usage: sudo bash collect-diagnostics.sh  (writes a diagnostics tarball under /tmp)"
  fi
  exit 0
fi

IS_ROOT=0
[[ ${EUID} -eq 0 ]] && IS_ROOT=1
if (( IS_ROOT == 0 )); then
  log "WARN: not running as root; service journals, env file and some configs will be unavailable."
fi

STAMP="$(date +%Y%m%d-%H%M%S)"
HOST_SHORT="$(hostname -s 2>/dev/null || hostname || echo host)"
OUT_PARENT="${NOVA_VE_DIAG_OUT:-/tmp}"
BUNDLE="$(mktemp -d "${OUT_PARENT}/nova-ve-diagnostics-${HOST_SHORT}-${STAMP}-XXXXXXXX")" || {
  echo "collect-diagnostics: cannot create bundle dir under ${OUT_PARENT}" >&2
  exit 1
}
mkdir -p "${BUNDLE}/services" "${BUNDLE}/probes"
chmod 0700 "${BUNDLE}"

# run <relative-outfile> <cmd> [args...]  -- capture a command, never fail.
run() {
  local out="${BUNDLE}/$1"; shift
  {
    printf '$ %s\n\n' "$*"
    "$@" 2>&1
    printf '\n[exit=%d]\n' "$?"
  } >"${out}" 2>&1 || true
}

# runsh <relative-outfile> <shell-string>  -- capture a pipeline, never fail.
runsh() {
  local out="${BUNDLE}/$1"; shift
  {
    printf '$ %s\n\n' "$*"
    bash -c "$*" 2>&1
    printf '\n[exit=%d]\n' "$?"
  } >"${out}" 2>&1 || true
}

have() { command -v "$1" >/dev/null 2>&1; }

# ---------------------------------------------------------------------------
# Locate the install: repo checkout + service user, from the systemd unit.
# ---------------------------------------------------------------------------
REPO_DIR=""
APP_OWNER="nova-ve"
UNIT_FILE="/etc/systemd/system/nova-ve-backend.service"
if [[ -r "${UNIT_FILE}" ]]; then
  wd="$(sed -n 's/^WorkingDirectory=//p' "${UNIT_FILE}" | head -1)"
  [[ -n "${wd}" && "${wd}" == */backend ]] && REPO_DIR="${wd%/backend}"
  u="$(sed -n 's/^User=//p' "${UNIT_FILE}" | head -1)"
  [[ -n "${u}" ]] && APP_OWNER="${u}"
fi
if [[ -z "${REPO_DIR}" && -d /var/lib/nova-ve/nova-ve-git ]]; then
  REPO_DIR="/var/lib/nova-ve/nova-ve-git"
fi

ENV_FILE="/etc/nova-ve/backend.env"
WWW_DIR="/var/lib/nova-ve/www"
CADDYFILE="/etc/caddy/Caddyfile"
DEFAULT_CADDY_INDEX="/usr/share/caddy/index.html"

log "Bundle dir: ${BUNDLE}"
log "Repo checkout: ${REPO_DIR:-<not found>}  service user: ${APP_OWNER}"

# ---------------------------------------------------------------------------
# 1. System
# ---------------------------------------------------------------------------
{
  printf '$ date; hostname; uname -a; uptime\n\n'
  date; hostname; uname -a; uptime
  printf '\n--- /etc/os-release ---\n'
  cat /etc/os-release 2>&1
  printf '\n--- cpu/memory ---\n'
  nproc 2>&1
  free -h 2>&1
  printf '\n--- df -h ---\n'
  timeout 10 df -h 2>&1
  printf '\n--- lsblk ---\n'
  lsblk 2>&1
} >"${BUNDLE}/system.txt" 2>&1 || true

runsh network.txt 'ip -brief addr; echo; ip route; echo; ip -brief link show type bridge; echo; bridge link 2>/dev/null'
run netplan.txt ls -la /etc/netplan
runsh bridge-cloud-state.txt 'cat /etc/nova-ve/bridge-cloud.state 2>&1; echo; ls -l /etc/nova-ve/ 2>&1'

# ---------------------------------------------------------------------------
# 2. Services: status + recent journal
# ---------------------------------------------------------------------------
if have systemctl; then
  run services/failed-units.txt systemctl --failed --no-pager
  for unit in nova-ve-backend caddy postgresql docker; do
    {
      printf '$ systemctl status %s\n\n' "${unit}"
      systemctl status "${unit}" --no-pager -l 2>&1
      printf '\n$ systemctl is-enabled %s\n\n' "${unit}"
      systemctl is-enabled "${unit}" 2>&1
      printf '\n$ journalctl -u %s -n 300 --no-pager\n\n' "${unit}"
      journalctl -u "${unit}" -n 300 --no-pager 2>&1
    } >"${BUNDLE}/services/${unit}.txt" 2>&1 || true
  done
  runsh services/list-units-nova.txt 'systemctl list-units --no-pager --all | grep -iE "nova|caddy|guac|postgres|docker"'
else
  echo "systemctl not available on this host" >"${BUNDLE}/services/UNAVAILABLE.txt"
fi

# ---------------------------------------------------------------------------
# 3. Web front door (Caddy + webroot + HTTP probes)
# ---------------------------------------------------------------------------
{
  printf '$ ls -la /etc/caddy\n\n'
  ls -la /etc/caddy 2>&1
  printf '\n--- %s ---\n' "${CADDYFILE}"
  cat "${CADDYFILE}" 2>&1
  printf '\n--- caddy version ---\n'
  caddy version 2>&1
  printf '\n--- caddy validate ---\n'
  XDG_DATA_HOME="${BUNDLE}/.caddy-state/data" XDG_CONFIG_HOME="${BUNDLE}/.caddy-state/config" \
    caddy validate --config "${CADDYFILE}" --adapter caddyfile 2>&1
  printf '\n[validate exit=%d]\n' "$?"
} >"${BUNDLE}/caddy.txt" 2>&1 || true

{
  printf '$ ls -la %s\n\n' "${WWW_DIR}"
  ls -la "${WWW_DIR}" 2>&1
  printf '\n--- stat ---\n'
  stat "${WWW_DIR}" "${WWW_DIR}/index.html" 2>&1
  printf '\n--- file count / _app presence ---\n'
  find "${WWW_DIR}" -type f 2>/dev/null | wc -l
  # shellcheck disable=SC2012 # human-readable listing for the bundle
  ls "${WWW_DIR}/_app" 2>&1 | head -20
} >"${BUNDLE}/webroot.txt" 2>&1 || true

run ports.txt ss -tlnp

# Fetch a URL, recording status line, headers and a body excerpt.
probe() { # probe <name> <url>
  local name="$1" url="$2" body="${BUNDLE}/probes/$1.body"
  {
    printf '$ curl -sS -D - %s\n\n' "${url}"
    curl -sS --max-time 10 -D - -o "${body}" "${url}" 2>&1
    printf '\n[curl exit=%d]\n' "$?"
    printf '\n--- body (first 40 lines) ---\n'
    head -40 "${body}" 2>/dev/null
  } >"${BUNDLE}/probes/${name}.txt" 2>&1 || true
}
probe root http://127.0.0.1/
probe api-health http://127.0.0.1/api/health
probe backend-health http://127.0.0.1:8000/api/health
probe html5 http://127.0.0.1/html5/

# ---------------------------------------------------------------------------
# 4. Backend: redacted env, venv, alembic, runtime records
# ---------------------------------------------------------------------------
redact_env() {
  sed -E \
    -e 's/^([[:space:]]*(export[[:space:]]+)?[A-Za-z_0-9]*(PASSWORD|SECRET|TOKEN|API_KEY|PRIVATE_KEY)[A-Za-z_0-9]*=).*/\1<redacted>/I' \
    -e 's#^([[:space:]]*(export[[:space:]]+)?[A-Za-z_0-9]*DATABASE_URL=[a-z+]+://)[^/]*@#\1<redacted>@#I'
}
redact_url_userinfo() {
  sed -E 's#(://)[^/[:space:]]*@#\1<redacted>@#g'
}
{
  printf -- '--- %s (secret values redacted) ---\n\n' "${ENV_FILE}"
  if [[ -r "${ENV_FILE}" ]]; then
    redact_env <"${ENV_FILE}"
  else
    echo "MISSING or unreadable: ${ENV_FILE}"
  fi
  printf '\n--- /etc/nova-ve listing (names/permissions only) ---\n'
  ls -la /etc/nova-ve 2>&1
} >"${BUNDLE}/backend-env.txt" 2>&1 || true

{
  printf -- '--- repo / venv ---\n'
  if [[ -n "${REPO_DIR}" ]]; then
    ls -ld "${REPO_DIR}" "${REPO_DIR}/backend/.venv" 2>&1
    "${REPO_DIR}/backend/.venv/bin/python" --version 2>&1
    printf '\n--- alembic current ---\n'
    if [[ -x "${REPO_DIR}/backend/.venv/bin/alembic" && -r "${ENV_FILE}" && ${IS_ROOT} -eq 1 ]]; then
      # shellcheck disable=SC1090 # env file path is discovered at runtime
      ( cd "${REPO_DIR}/backend" && set -a && . "${ENV_FILE}" && set +a && \
        alembic_env=() && \
        if [[ -n "${DATABASE_URL:-}" ]]; then alembic_env=("DATABASE_URL=${DATABASE_URL}"); fi && \
        sudo -u "${APP_OWNER}" -H env "${alembic_env[@]}" \
        timeout 30 "${REPO_DIR}/backend/.venv/bin/alembic" current 2>&1 ) | redact_url_userinfo
    else
      echo "skipped (alembic, env file or root unavailable)"
    fi
  else
    echo "repo checkout not found"
  fi
  printf '\n--- node runtime records ---\n'
  # shellcheck disable=SC2012 # human-readable listing for the bundle
  ls -la /var/lib/nova-ve/tmp/node-runtime 2>&1 | head -30
} >"${BUNDLE}/backend.txt" 2>&1 || true

# ---------------------------------------------------------------------------
# 5. Install state: git, markers, sudoers, helpers, packages, qemu pack
# ---------------------------------------------------------------------------
{
  # As root, run git as the service user; as non-root, run it directly and
  # let it fail gracefully rather than blocking on a sudo password prompt.
  if (( IS_ROOT )); then
    git_as_owner() { sudo -u "${APP_OWNER}" -H "$@"; }
  else
    git_as_owner() { "$@"; }
  fi
  if [[ -n "${REPO_DIR}" ]]; then
    printf '$ git -C %s log -1 --format=fuller\n\n' "${REPO_DIR}"
    git_as_owner git -C "${REPO_DIR}" log -1 --format=fuller 2>&1
    printf '\n$ git status --porcelain\n\n'
    GIT_OPTIONAL_LOCKS=0 git_as_owner git -C "${REPO_DIR}" status --porcelain 2>&1
    printf '\n$ git remote -v\n\n'
    git_as_owner git -C "${REPO_DIR}" remote -v 2>&1 | redact_url_userinfo
  else
    echo "repo checkout not found"
  fi
  printf '\n--- image build status markers ---\n'
  for m in /var/lib/nova-ve/.demo-images-status /var/lib/nova-ve/.platform-images-status; do
    printf '%s: %s\n' "${m}" "$(cat "${m}" 2>/dev/null || echo '<absent>')"
  done
  printf '\n--- install summary (presence only; contains credentials) ---\n'
  find /root /home /var/lib/nova-ve -maxdepth 2 -name 'nova-ve-install-summary.md' \
    -exec ls -l {} \; 2>/dev/null
  printf '\n--- sudoers fragment ---\n'
  ls -l /etc/sudoers.d/nova-ve 2>&1
  visudo -cf /etc/sudoers.d/nova-ve 2>&1
  printf '\n--- /opt/nova-ve ---\n'
  ls -la /opt/nova-ve/bin 2>&1
  ls -d /opt/nova-ve/qemu/* 2>&1
  printf '\n--- data dirs ---\n'
  ls -la /var/lib/nova-ve 2>&1
} >"${BUNDLE}/install-state.txt" 2>&1 || true

runsh packages.txt 'dpkg -l 2>/dev/null | grep -iE "caddy|nodejs|npm|postgresql|docker|qemu|dynamips|ubridge|guacamole"; echo; nodejs --version 2>&1; npm --version 2>&1; python3 --version 2>&1'

{
  printf '$ docker ps -a\n\n'
  timeout 15 docker ps -a 2>&1
  printf '\n$ docker images\n\n'
  timeout 15 docker images 2>&1 | head -30
  if [[ -n "${REPO_DIR}" && -f "${REPO_DIR}/deploy/compose/guacamole-compose.yml" ]]; then
    printf '\n$ docker compose -f guacamole-compose.yml ps\n\n'
    timeout 15 docker compose -f "${REPO_DIR}/deploy/compose/guacamole-compose.yml" ps 2>&1
    printf '\n$ docker compose -f guacamole-compose.yml logs --tail 100\n\n'
    timeout 30 docker compose -f "${REPO_DIR}/deploy/compose/guacamole-compose.yml" logs --tail 100 2>&1
  else
    printf '\nguacamole compose file not found\n'
  fi
} >"${BUNDLE}/docker.txt" 2>&1 || true

# ---------------------------------------------------------------------------
# 6. REPORT.txt: automated pre-analysis of common failure modes
# ---------------------------------------------------------------------------
REPORT="${BUNDLE}/REPORT.txt"
ok()   { printf '  OK   %s\n' "$*" >>"${REPORT}"; }
warn() { printf '  WARN %s\n' "$*" >>"${REPORT}"; }
fail() { printf '  FAIL %s\n' "$*" >>"${REPORT}"; }

{
  printf 'nova-ve diagnostics report\n'
  printf 'Host: %s   Collected: %s\n' "$(timeout 5 hostname -f 2>/dev/null || hostname)" "$(date --iso-8601=seconds 2>/dev/null || date)"
  printf 'Bundle: %s\n\n' "${BUNDLE}"
  printf 'Findings (OK / WARN / FAIL):\n'
} >"${REPORT}"

(( IS_ROOT )) || warn "collector was not run as root; journals, env file and some checks are missing"

if have systemctl; then
  for unit in nova-ve-backend caddy postgresql docker; do
    state="$(systemctl is-active "${unit}" 2>/dev/null)"
    if [[ "${state}" == "active" ]]; then
      ok "${unit}.service is active"
    else
      fail "${unit}.service is '${state:-unknown}' (see services/${unit}.txt)"
    fi
  done
  failed_units="$(systemctl --failed --no-legend --no-pager 2>/dev/null | awk '{print $1}' | tr '\n' ' ')"
  [[ -n "${failed_units}" ]] && warn "failed systemd units: ${failed_units}"
fi

# --- Caddy config: the 'default Caddy page instead of the app' class -------
if [[ ! -f "${CADDYFILE}" ]]; then
  fail "${CADDYFILE} is missing; Caddy falls back to its packaged default page"
elif grep -q 'reverse_proxy 127.0.0.1:8000' "${CADDYFILE}" 2>/dev/null; then
  ok "${CADDYFILE} contains the nova-ve reverse_proxy config"
else
  fail "${CADDYFILE} does not proxy to the backend (no 'reverse_proxy 127.0.0.1:8000'); Caddy is serving a non-nova-ve site (see caddy.txt)"
fi
if [[ -f "${CADDYFILE}" ]] && grep -q '/usr/share/caddy' "${CADDYFILE}" 2>/dev/null; then
  fail "${CADDYFILE} still points at the packaged default webroot /usr/share/caddy"
fi

# --- Webroot ---------------------------------------------------------------
if [[ ! -d "${WWW_DIR}" ]]; then
  fail "webroot ${WWW_DIR} does not exist (frontend build never installed?)"
elif [[ ! -f "${WWW_DIR}/index.html" ]]; then
  fail "webroot ${WWW_DIR} has no index.html (frontend build missing or wiped)"
elif [[ ! -d "${WWW_DIR}/_app" ]]; then
  warn "webroot ${WWW_DIR} has index.html but no _app/ bundle directory"
else
  ok "webroot ${WWW_DIR} looks complete (index.html + _app/)"
fi
if [[ -d "${WWW_DIR}" ]] && (( IS_ROOT )) && have runuser && id caddy >/dev/null 2>&1; then
  if ! runuser -u caddy -- test -r "${WWW_DIR}/index.html" 2>/dev/null; then
    warn "webroot index.html may not be readable by the caddy user (check ownership in webroot.txt)"
  fi
fi

# --- Ports ------------------------------------------------------------------
port_owner() { ss -tlnp 2>/dev/null | awk -v p="$1" '$4 ~ ":" p "$" {print; exit}'; }
p80="$(port_owner 80)"
if [[ -z "${p80}" ]]; then
  fail "nothing is listening on port 80"
elif grep -q caddy <<<"${p80}"; then
  ok "port 80 is owned by caddy"
elif (( IS_ROOT )); then
  fail "port 80 is owned by something other than caddy: ${p80}"
else
  warn "port 80 is listening but the owning process is not visible without root"
fi
if ss -tln 2>/dev/null | awk '$4 == "127.0.0.1:8000" {found=1} END {exit !found}'; then
  ok "backend port 8000 is listening on 127.0.0.1"
else
  fail "nothing is listening on 127.0.0.1:8000 (backend down; see services/nova-ve-backend.txt)"
fi

# --- HTTP behaviour ---------------------------------------------------------
root_body="${BUNDLE}/probes/root.body"
if [[ -f "${root_body}" ]]; then
  if [[ -f "${DEFAULT_CADDY_INDEX}" ]] && cmp -s "${root_body}" "${DEFAULT_CADDY_INDEX}"; then
    fail "GET / returns the packaged Caddy welcome page byte-for-byte; this is the 'default Caddy page' symptom"
  elif grep -qiE 'caddy (works|is (up|working))|congratulations' "${root_body}" 2>/dev/null; then
    fail "GET / looks like a Caddy welcome page, not the nova-ve app"
  elif grep -qi '<!doctype html' "${root_body}" 2>/dev/null; then
    ok "GET / serves an HTML page (verify it is the app, not a welcome page, in probes/root.txt)"
  else
    warn "GET / returned an unexpected body (see probes/root.txt)"
  fi
else
  warn "GET / probe produced no response body (Caddy down or not listening; see probes/root.txt)"
fi
health="$(cat "${BUNDLE}/probes/api-health.body" 2>/dev/null)"
backend_health="$(cat "${BUNDLE}/probes/backend-health.body" 2>/dev/null)"
if grep -q '"database":"ok"' <<<"${health}"; then
  ok "GET /api/health through Caddy reports database ok"
elif grep -q '"database":"ok"' <<<"${backend_health}"; then
  fail "backend is healthy on 127.0.0.1:8000 but /api/health through Caddy failed; the Caddy proxy config is broken"
elif [[ -n "${health}" ]]; then
  fail "GET /api/health through Caddy did not report ok: $(head -c 200 <<<"${health}")"
else
  fail "GET /api/health through Caddy returned no body (proxy or backend down)"
fi

# --- Env / disk / db --------------------------------------------------------
if [[ -f "${ENV_FILE}" ]]; then
  ok "${ENV_FILE} exists ($(stat -c '%a %U:%G' "${ENV_FILE}" 2>/dev/null))"
elif (( IS_ROOT )); then
  fail "${ENV_FILE} is missing; backend cannot start correctly"
else
  warn "cannot verify ${ENV_FILE} without root"
fi
data_dev_use="$(df -P /var/lib/nova-ve 2>/dev/null | awk 'NR==2{print $5}' | tr -d '%')"
if [[ -n "${data_dev_use}" ]] && (( data_dev_use >= 90 )); then
  fail "filesystem holding /var/lib/nova-ve is ${data_dev_use}% full"
fi
if have pg_isready; then
  if pg_isready -h 127.0.0.1 -p 5432 >/dev/null 2>&1; then
    ok "postgres accepts connections on 127.0.0.1:5432"
  else
    fail "postgres is not accepting connections on 127.0.0.1:5432"
  fi
fi
if [[ -n "${REPO_DIR}" ]]; then
  ok "repo checkout found at ${REPO_DIR}"
else
  fail "repo checkout not found (unit WorkingDirectory and /var/lib/nova-ve/nova-ve-git both missing)"
fi

{
  printf '\nBundle contents:\n'
  ( cd "${BUNDLE}" && find . -type f ! -name 'REPORT.txt' | sort | sed 's/^/  /' )
  printf '\nRaw evidence lives next to this file; start with the FAIL lines above.\n'
} >>"${REPORT}"

# ---------------------------------------------------------------------------
# 7. Pack it up
# ---------------------------------------------------------------------------
chmod -R u+rwX,go-rwx "${BUNDLE}"
TARBALL="${BUNDLE}.tar.gz"
if tar -czf "${TARBALL}" -C "${OUT_PARENT}" "$(basename "${BUNDLE}")"; then
  chmod 0600 "${TARBALL}"
else
  echo "collect-diagnostics: FAILED to create ${TARBALL} (disk full?); the raw bundle dir remains at ${BUNDLE}" >&2
  TARBALL=""
fi

printf '\n'
cat "${REPORT}"
printf '\n==========================================================================\n'
if [[ -n "${TARBALL}" ]]; then
  printf ' Diagnostics bundle: %s\n' "${TARBALL}"
  printf ' (mode 0600; secrets redacted, but review before sharing)\n'
  printf ' Send that file back for analysis.\n'
else
  printf ' Tarball creation FAILED. Send the raw bundle dir instead: %s\n' "${BUNDLE}"
fi
printf '==========================================================================\n'
