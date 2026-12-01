#!/usr/bin/env bash
set -euo pipefail
src=$(cd "$(dirname "$0")/../.." && pwd)
: "${BASELINE:?set BASELINE to the redacted baseline.json}"
image=sha256:a414377fed7c8fad228e90d87e9911823c74ba88be4c7f3553df462c85d966b9
sudo -n docker run --pull never --rm --network none --read-only --no-healthcheck --cap-drop ALL \
  --security-opt no-new-privileges --tmpfs /tmp:mode=1777 --user "$(id -u):$(id -g)" \
  -v "$src:/src:ro" -v "$src/manage:/app/manage:ro" -v "$src/server.py:/app/server.py:ro" \
  -v "$BASELINE:/fixture.json:ro" -w /tmp \
  --entrypoint /usr/bin/env "$image" -i HOME=/tmp PATH=/app/.venv/bin:/usr/bin:/bin \
  PYTHONPATH=/src PYTHONDONTWRITEBYTECODE=1 LITELLM_LOCAL_MODEL_COST_MAP=True \
  LITELLM_TELEMETRY=False python -B "/src/tests/subscription/$1.py" "${@:2}" 2>&1 | awk '
    /^RECEIPT / || /^CHECK [a-z0-9_]+$/ || /^\{"entry":/ || /^\{"insecure_mode_denied":/ { print; fflush(); next }
    /^AssertionError: SDK (stream|chat) HTTP [0-9][0-9][0-9]$/ { print; fflush(); next }
    /^[A-Za-z_.]+(Error|Exception):/ { sub(/:.*/, ""); print; fflush(); next }
    /^  File "\/src\// { print; fflush() }
'
