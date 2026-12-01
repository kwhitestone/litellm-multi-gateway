#!/usr/bin/env bash
set -euo pipefail
src=$(cd "$(dirname "$0")/../.." && pwd)
: "${BASELINE:?set BASELINE to the redacted baseline.json}"
image=sha256:a414377fed7c8fad228e90d87e9911823c74ba88be4c7f3553df462c85d966b9
mounts=()
network=none
pg_env=()
if [[ "${*:1:3}" == "gateway client postgres" || ${1:-} == pgstore || ${1:-} == hotlist ]]; then
  pg_image=sha256:0e5e5e1396de5a66a215a3b4b8e3fc87fb0a62ed4b353586c7be13cd20622536
  pg=$(sudo -n docker run --pull never --rm -d --network none --tmpfs /var/lib/postgresql/data \
    -e POSTGRES_HOST_AUTH_METHOD=trust "$pg_image" -c listen_addresses=127.0.0.1)
  trap 'sudo -n docker rm -f "$pg" >/dev/null' EXIT
  network="container:$pg"
  for _ in {1..60}; do
    sudo -n docker exec "$pg" pg_isready -h 127.0.0.1 -q && break
    sleep 0.5
  done
  pg_env=(DATABASE_URL=postgresql://postgres@127.0.0.1:5432/postgres
    PRISMA_QUERY_ENGINE_BINARY=/opt/prisma/binaries/node_modules/prisma/query-engine-debian-openssl-3.0.x
    PRISMA_SCHEMA_ENGINE_BINARY=/opt/prisma/binaries/node_modules/@prisma/engines/schema-engine-debian-openssl-3.0.x
    PRISMA_CLI_QUERY_ENGINE_TYPE=binary
    PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries PRISMA_OFFLINE_MODE=true)
fi
if [[ ${3:-} == cli ]]; then
  mounts+=(-v "${CODEX_FIXTURE_BIN:?set to native Codex 0.167.2}:/fixture/codex:ro")
fi
sudo -n docker run "${mounts[@]}" --pull never --rm --network "$network" --read-only --no-healthcheck --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:mode=1777 --user "$(id -u):$(id -g)" \
  -v "$src:/src:ro" -v "$src/manage:/app/manage:ro" -v "$src/server.py:/app/server.py:ro" \
  -v "$BASELINE:/fixture.json:ro" -w /tmp \
  --entrypoint /usr/bin/env "$image" -i "${pg_env[@]}" HOME=/tmp PATH=/app/.venv/bin:/usr/bin:/bin \
  PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
  LITELLM_TELEMETRY=False python -B "/src/tests/subscription/$1.py" "${@:2}" 2>&1 | awk '
    /^RECEIPT / || /^CHECK [a-z0-9_]+$/ || /^\{"entry":/ || /^\{"insecure_mode_denied":/ { print; fflush(); next }
    /^AssertionError: SDK (stream|chat) HTTP [0-9][0-9][0-9]$/ { print; fflush(); next }
    /^[A-Za-z_.]+(Error|Exception):/ { sub(/:.*/, ""); print; fflush(); next }
    /^  File "\/src\// { print; fflush() }
'
