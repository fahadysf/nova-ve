#!/usr/bin/env bash
set -euo pipefail

HOST="${NOVA_VE_SMOKE_HOST:-127.0.0.1}"
SKIP_OS_CHECK="${NOVA_VE_SKIP_OS_CHECK:-0}"

retry() {
  local attempts="$1"
  shift
  local delay="$1"
  shift

  local i
  for i in $(seq 1 "${attempts}"); do
    if "$@"; then
      return 0
    fi
    if [[ "${i}" -lt "${attempts}" ]]; then
      sleep "${delay}"
    fi
  done
  return 1
}

if [[ "${SKIP_OS_CHECK}" != "1" ]]; then
  test "$(uname -m)" = "x86_64"
  # shellcheck disable=SC1091
  . /etc/os-release
  test "${ID}" = "ubuntu"
  test "${VERSION_ID}" = "26.04"
fi

if [[ -f /etc/nova-ve/backend.env ]]; then
  # shellcheck disable=SC1091
  set -a && source /etc/nova-ve/backend.env && set +a
fi

if [[ -z "${DATABASE_URL:-}" ]]; then
  PW_FILE="${BASE_DATA_DIR:-/var/lib/nova-ve}/db_password"
  if [[ -f "${PW_FILE}" ]]; then
    DB_PASS=$(cat "${PW_FILE}")
    DATABASE_URL="postgresql+asyncpg://${DB_USER:-nova}:${DB_PASS}@${DB_HOST:-127.0.0.1}:${DB_PORT:-5432}/${DB_NAME:-novadb}"
  else
    echo "DATABASE_URL not set and no db_password file at ${PW_FILE}" >&2
    exit 1
  fi
fi

PSQL_URL="${DATABASE_URL/postgresql+asyncpg:/postgresql:}"
ADMIN_USERNAME="${NOVA_VE_ADMIN_USERNAME:-admin}"
if [[ -z "${NOVA_VE_ADMIN_PASSWORD:-}" ]]; then
  echo "NOVA_VE_ADMIN_PASSWORD must be set for smoke-check.sh" >&2
  exit 1
fi

if command -v systemctl >/dev/null 2>&1; then
  systemctl is-active --quiet docker
  systemctl is-active --quiet postgresql
  systemctl is-active --quiet caddy
  systemctl is-active --quiet nova-ve-backend
fi

# KSM is the lab-density lever and ships off by default. On kernels without
# KSM there is nothing to check; where the interface exists, the daemon must
# be scanning or guests silently pay the full private copy.
if [[ -d /sys/kernel/mm/ksm ]]; then
  test "$(cat /sys/kernel/mm/ksm/run)" = "1"
  test "$(cat /sys/kernel/mm/ksm/pages_to_scan)" = "1250"
fi

pg_isready -h 127.0.0.1 -p 5432 -d novadb -U nova >/dev/null

if command -v psql >/dev/null 2>&1; then
  psql "${PSQL_URL}" -Atc "select username from users where username='${ADMIN_USERNAME}'" | grep -qx "${ADMIN_USERNAME}"
fi

retry 20 2 bash -lc "curl -fsS 'http://127.0.0.1:8000/api/health' | grep -q '\"database\":\"ok\"'"
retry 20 2 bash -lc "curl -fsS 'http://${HOST}/api/health' | grep -q '\"database\":\"ok\"'"
retry 20 2 bash -lc "curl -fsS 'http://${HOST}/' | grep -qi '<!doctype html'"
retry 20 2 bash -lc "curl -fsS 'http://${HOST}/html5/' | grep -qi 'guacamole'"

# #457: compare the proxy's version routes with the backend being served.
expected_version=$(curl -fsS 'http://127.0.0.1:8000/VERSION')
[[ "$expected_version" == \"*\" ]]
for version_route in VERSION local_version online_version; do
  [[ "$(curl -fsS "http://${HOST}/${version_route}")" == "$expected_version" ]]
done

mcp_check=$(curl -sS "http://${HOST}/mcp" \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"ping"}')
if ! grep -qE '"reason":"(mcp_disabled|unauthorized)"' <<< "$mcp_check"; then
  echo 'The MCP path did not reach its backend handler' >&2
  exit 1
fi
retry 10 2 curl -fsS -c /tmp/nova-ve-smoke.cookies \
  -H 'content-type: application/json' \
  -d "{\"username\":\"${ADMIN_USERNAME}\",\"password\":\"${NOVA_VE_ADMIN_PASSWORD}\"}" \
  "http://${HOST}/api/auth/login" >/dev/null

echo "nova-ve smoke checks passed"
