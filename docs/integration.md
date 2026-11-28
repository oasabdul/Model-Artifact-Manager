# Integration

`model-artifact-manager` is repository 08 in the private AI infrastructure collection. It is
independent; integration is through local files, the manifest, leases, and CLI exit codes.

## Contract with the runtime manager

The runtime manager (repository 02) accepts a local model path. After a successful download or
import:

```bash
model-cache inspect publisher/model --revision main --json
```

returns a stable document including:

```json
{
  "model_id": "publisher/model",
  "revision": "main",
  "path": "/var/lib/pai/models/publisher/model/main",
  "path_exists": true,
  "size_bytes": 123456789,
  "file_count": 12,
  "license": "apache-2.0",
  "verified": true,
  "manifest_hash_match": true,
  "manifest_hash": "..."
}
```

The runtime manager should:

1. validate `path_exists`, `manifest_hash_match`, and (for checksum-bearing manifests)
   `verified`/`unverified_files`;
2. verify that `<path>/pai-manifest.json` exists and its model identity matches;
3. pass `<path>` to vLLM/SGLang/Triton/Dynamo as the local model directory.

`pai-manifest.json` is the canonical manifest name in this repository. Some collection prose uses
the generic term `manifest.json`; this implementation does not write that alias. Consumers must read
`pai-manifest.json`.

The collection's integration guide sketches:

```yaml
model:
  source: local
  path: /var/lib/pai/models/Qwen/Qwen2.5-0.5B-Instruct/main
  revision: main
```

The revision path component is percent-encoded if the git ref contains `/`. `inspect` returns the
exact path; do not construct it manually for revisions containing slashes.

## Lease lifecycle

Before starting a runtime:

```bash
path=$(model-cache inspect publisher/model --json | jq -r .path)
model-cache mark-in-use publisher/model \
  --owner "runtime-gpu-01" --json
# start runtime with $path
```

After stopping:

```bash
model-cache release publisher/model --owner "runtime-gpu-01"
```

Heartbeat by repeating `mark-in-use` before `lease_ttl_seconds` elapses. A deployment kit can wrap
the runtime start/stop in these commands; if the controller crashes, the stale lease deliberately
blocks pruning until an operator inspects it and runs `prune --expire-leases`.

Recommended owner convention: stable runtime/node identifier (for example
`runtime-${HOSTNAME}`), not a PID that changes on restart.

## Deployment kit

The deployment kit (repository 09) can provision:

- the cache and state directories with correct ownership/modes;
- a configuration file from `examples/config.yaml`;
- an environment file for `HF_TOKEN`, boto3 credentials, and `MODEL_CACHE_*`;
- preflight `model-cache verify` and a lease heartbeat service.

Because the CLI is deterministic and works without a daemon, no sidecar process is required.
Use an Ansible task with `changed_when` based on the JSON `status` to make downloads idempotent.

Example Compose-style command for a one-shot artifact job:

```yaml
services:
  model-fetch:
    image: python:3.12-slim
    command:
      - sh
      - -c
      - |
        pip install /packages/model_artifact_manager-0.1.0-py3-none-any.whl
        model-cache download publisher/model --revision main
        model-cache verify publisher/model
    volumes:
      - /var/lib/pai/models:/var/lib/pai/models
      - /var/lib/pai/model-cache:/var/lib/pai/model-cache
      - ./packages:/packages:ro
    environment:
      HF_TOKEN: ${HF_TOKEN}
```

The wheel is supplied by your deployment pipeline; this repository does not publish an image or
PyPI package in `0.1.0`.

## JSON for automation

- `download` emits newline-delimited progress events and a final result.
- Error exits are nonzero and print a redacted error to stderr; with `--json` the stderr error is a
  JSON object.
- `verify` exits `1` on failed integrity, allowing `set -e` gates.
- `prune` exits `1` if any deletion errored; active-lease blocks alone are not an error.
- `remove` requires `--yes`, making accidental scripted deletion harder.
- No command prompts when `--json` is used; confirmation-requiring flags require `--yes`.

## Peer distribution

The deployment kit can pre-stage a peer cache by adding a local destination for the mounted peer
path:

```bash
model-cache distribute publisher/model --destination peer-gpu-02 --dry-run
model-cache distribute publisher/model --destination peer-gpu-02
```

The peer receives the model files and manifest, not the registry. It can import or adopt the path in
its own registry. A future adapter may support OCI; it is not implemented.

## S3 / MinIO backup

```bash
uv pip install 'model-artifact-manager[s3]'
export S3_ENDPOINT=https://minio.internal
export S3_BUCKET=pai-models
export AWS_ACCESS_KEY_ID=...
export AWS_SECRET_ACCESS_KEY=...
model-cache distribute publisher/model --destination backup-minio
```

S3 skip logic relies on object metadata written by this tool. Use a separate verification job for
object-body audits.

## Error/exit contract

| Integration decision | Signal |
|---|---|
| model available | `inspect` JSON `path_exists=true` and exit 0 |
| checksum gate | `verify` exit 0 + `status=ok` (or consciously accept `partial`) |
| model leased | `inspect` lease `active=true` or prune blocked reason |
| distribution complete | `distribute` JSON `status=distributed` and `verified` |
| quota/disk refusal | exit 1 with `quota_exceeded`/`insufficient_space` |
| conflict/overwrite protection | exit 1 until `--replace`/`--yes` |

## Stable identifiers

- Model references use `publisher/model@revision` in human text and separate fields in JSON.
- Registry revisions are the requested ref; `resolved_revision` in the manifest records the Hub
  commit SHA when available.
- Request/tenant/event identifiers from the collection conventions are not generated by this tool;
  it has no HTTP request path. Usage events are local registry rows, not metering `evt_` payloads.
- Leases use owner text, not tenant IDs. A deployment may set owner to a tenant-qualified string.
