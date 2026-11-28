#!/usr/bin/env bash
# Lease around a runtime lifetime. Adjust MODEL_ID and OWNER for your deployment.
set -euo pipefail

MODEL_ID="${MODEL_ID:?set MODEL_ID}"
REVISION="${REVISION:-main}"
OWNER="${OWNER:-runtime-$(hostname)}"

cleanup() {
  model-cache release "${MODEL_ID}" --revision "${REVISION}" --owner "${OWNER}" || true
}
trap cleanup EXIT INT TERM

model-cache verify "${MODEL_ID}" --revision "${REVISION}"
model-cache mark-in-use "${MODEL_ID}" --revision "${REVISION}" --owner "${OWNER}"
path="$(model-cache inspect "${MODEL_ID}" --revision "${REVISION}" --json |
  python -c 'import json,sys; print(json.load(sys.stdin)["path"])')"
echo "runtime path: ${path}" >&2

# Start your inference runtime here, for example:
# exec vllm serve "${path}"
read -r -p "Press Enter after the runtime has stopped..." _
