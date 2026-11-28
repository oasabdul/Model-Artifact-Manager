#!/usr/bin/env bash
# Air-gapped import example. Run on an isolated host after transporting and extracting
# the model directory and its manifest through an approved channel.
set -euo pipefail

SOURCE="${SOURCE:-/media/import/model}"
MODEL_ID="${MODEL_ID:?set MODEL_ID, for example acme/tiny-model}"
REVISION="${REVISION:-main}"
EXPECTED_MANIFEST="${EXPECTED_MANIFEST:-/media/import/pai-manifest.json}"

# 1. Independently verify the transport checksum of the manifest first.
#    (This example assumes you have a trusted digest file alongside it.)
# sha256sum -c "${EXPECTED_MANIFEST}.sha256"

# 2. Dry-run: validate source, hashes, target, and capacity without writing.
model-cache import \
  --source "${SOURCE}" \
  --model-id "${MODEL_ID}" \
  --revision "${REVISION}" \
  --manifest "${EXPECTED_MANIFEST}" \
  --verify-checksums \
  --dry-run \
  --json

# 3. Import and verify against the supplied manifest. No network is used.
model-cache import \
  --source "${SOURCE}" \
  --model-id "${MODEL_ID}" \
  --revision "${REVISION}" \
  --manifest "${EXPECTED_MANIFEST}" \
  --verify-checksums \
  --json

model-cache verify "${MODEL_ID}" --revision "${REVISION}" --json
