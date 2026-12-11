#!/usr/bin/env bash
set -euo pipefail

if [ "$#" -lt 1 ]; then
  echo "Usage: $0 <service> [config_changes_json]" >&2
  exit 2
fi

SERVICE="$1"
CONFIG_CHANGES_JSON="${2:-[]}"
SHA="$(git rev-parse --short HEAD 2>/dev/null || echo 'local')"
TS="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"

docker compose --profile app up -d --build --no-deps --force-recreate "$SERVICE"

PYTHON_BIN="python"
if [ -x ".venv/Scripts/python.exe" ]; then
  PYTHON_BIN=".venv/Scripts/python.exe"
elif [ -x ".venv/bin/python" ]; then
  PYTHON_BIN=".venv/bin/python"
fi

"$PYTHON_BIN" - "$TS" "$SERVICE" "$SHA" "$CONFIG_CHANGES_JSON" <<'PY'
import json
import sys
from pathlib import Path

ts, service, sha, raw_changes = sys.argv[1:5]
event = {
    "ts": ts,
    "service": service,
    "sha": sha,
    "config_changes": json.loads(raw_changes),
}
with Path("deploys.jsonl").open("a", encoding="utf-8") as fh:
    fh.write(json.dumps(event, separators=(",", ":")) + "\n")
print("Recorded deploy:", event)
PY
