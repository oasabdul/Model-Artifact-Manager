# model-artifact-manager

A production-oriented CLI for downloading, verifying, registering, storing, distributing,
importing, exporting manifests for, and pruning private AI model artifacts. It uses the official
[`huggingface_hub`](https://github.com/huggingface/huggingface_hub) library for Hub access, keeps
a SQLite registry, writes deterministic manifests, protects actively leased models, and works
offline for import, verification, accounting, prune planning, and its demo.

Python `>=3.11` · CLI `model-cache` · version `0.1.0` · Apache-2.0.

## Overview

`model-cache` turns a model repository into a verified local artifact:

- **Download** a Hugging Face model snapshot at a branch, tag, or commit.
- **Verify** every recorded SHA-256 and report missing, modified, or unexpected files.
- **Register** the model, its files, licences, leases, and usage in a local SQLite registry.
- **Account** for disk usage, quota, free-space reserve, and unused models.
- **Distribute** a verified artifact to a local peer or an S3-compatible bucket.
- **Export** the canonical `pai-manifest.json` for air-gapped verification or handoff.
- **Import** a model directory from air-gapped media without network access.
- **Prune** old, unleased models with a dry-run first and an atomic rename-to-trash deletion.
- **Protect** models that a runtime manager has leased with `mark-in-use`.

The tool never downloads models during its test suite or demo, never stores S3 credentials in
configuration, and never claims a checksum was verified when the upstream source did not provide
one.

## Features

| Area | Behaviour |
|---|---|
| Download | Official `snapshot_download`; resumable staging directory, `.incomplete` marker, manifest written only after success |
| Integrity | SHA-256 from Hugging Face LFS metadata, optional metadata hash, or explicit `null` checksum with size-only validation |
| Cache layout | `<cache>/<publisher>/<model>/<percent-encoded-revision>/`, traversal-safe and deterministic |
| Registry | SQLite WAL, foreign keys, transactional writes, owner-only database, advisory file locks |
| Manifest | `pai-manifest.json`, schema version `1`, canonical hash, atomic write, `0600` mode |
| Leases | Multiple owners; heartbeat; stale leases protect by default and expire only with `--expire-leases` |
| Storage | Quota and free-space-reserve checks before and during download; per-model and untracked accounting |
| Prune | Dry-run candidates with reasons, `--yes` required, leases re-checked under lock, atomic trash rename |
| Remove | `--yes` required, active leases protected, `--force` prints an explicit warning |
| Distribution | Local copy with hash-checked resume; S3 via optional `boto3` and HEAD metadata comparison |
| Offline | Import, list, inspect, verify, storage, prune, remove, lease, and demo make no network calls |
| Security | No `--token` flag; owner-only token file; redaction of `HF_TOKEN`, authorization headers, S3/AWS keys |
| Output | Human-readable text or structured JSON; download JSON is newline-delimited progress events |

## Architecture

```text
                    ┌──────────────────────────────┐
                    │          model-cache         │
                    │  Typer CLI + JSON output     │
                    └──────────────┬───────────────┘
                                   │
                    ┌──────────────▼───────────────┐
                    │     ModelCache service       │
                    │ download / verify / lease /  │
                    │ prune / import / distribute  │
                    └───────┬─────────────┬────────┘
                            │             │
              ┌─────────────▼───┐   ┌─────▼─────────────────┐
              │  SQLite registry│   │ deterministic cache   │
              │ models, files,  │   │ pai-manifest.json     │
              │ leases, usage,  │   │ verified model files  │
              │ destinations    │   └─────┬───────────┬─────┘
              └─────────────────┘         │           │
                                  ┌───────▼────┐  ┌───▼──────────┐
                                  │ HF adapter │  │ distribution │
                                  │ official   │  │ local / S3   │
                                  │ hub lib    │  └──────────────┘
                                  └────────────┘
```

Key modules:

- `source.py` — the only Hugging Face network integration.
- `download.py` — staging, resume state, hash verification, manifest creation, atomic promotion.
- `registry.py` — SQLite schema and transactions.
- `manifest.py` — strict Pydantic schema and atomic I/O.
- `verify.py` — full or sampled checksum verification.
- `distribute.py` — local and S3 adapters.
- `importer.py` — offline import with hashing and optional supplied manifest.
- `exporter.py` — validated manifest export for air-gapped handoff.
- `service.py` — leases, prune, remove, inspect, listing, storage.
- `paths.py`, `locks.py`, `redact.py` — traversal safety, advisory locks, secret redaction.

See [`docs/architecture.md`](docs/architecture.md) for details.

## Quick start

```bash
cd model-artifact-manager
uv venv
uv pip install -e '.[dev]'

# End-to-end offline demo: import, verify, distribute, lease, prune dry-run.
uv run model-cache demo

uv run model-cache version
uv run model-cache --help
```

The demo creates a synthetic model under `.model-cache-demo/` (or `--output DIR`), imports it,
verifies it, distributes it to a peer directory, demonstrates active-lease protection, releases the
lease, and ends with a prune dry-run. It never contacts the network.

## Installation

Requirements:

- Python 3.11, 3.12, or 3.13.
- `uv` for the recommended development workflow.
- Optional: `boto3` for S3 distribution (`.[s3]`).
- Optional: a Hugging Face token for private or gated repositories.

```bash
uv venv
uv pip install -e .
# For tests, lint, type checks and package builds:
uv pip install -e '.[dev]'
# For S3 distribution in production:
uv pip install -e '.[s3]'
```

The console script is `model-cache`. It can also be run as
`uv run python -m model_artifact_manager`.

See [`docs/installation.md`](docs/installation.md).

## Configuration

Defaults:

- state directory: `~/.local/share/pai/model-cache` (override `--state-dir` or
  `MODEL_CACHE_STATE_DIR`)
- registry: `<state-dir>/registry.db`
- model cache: `<state-dir>/models` unless configured
- quota: unlimited
- free-space reserve: 1 GiB
- lease TTL: 86 400 seconds

Configuration is YAML, validated by strict Pydantic models; unknown keys are rejected:

```yaml
apiVersion: pai/v1
kind: ModelCacheConfig
metadata:
  name: local
spec:
  cache_dir: /var/lib/pai/models
  state_dir: /var/lib/pai/model-cache
  quota_bytes: 2000000000000
  free_space_reserve_bytes: 100000000000
  lease_ttl_seconds: 86400
  max_workers: 8
  destinations:
    - name: peer-gpu-02
      type: local
      path: /mnt/models
    - name: backup-minio
      type: s3
      endpoint: ${S3_ENDPOINT}
      bucket: ${S3_BUCKET}
      prefix: models
      region: us-east-1
```

Precedence is **CLI flag > environment variable > YAML > built-in default**. `${VAR}` and
`${VAR:-default}` interpolation is supported. Secrets are never accepted in YAML:

- Hugging Face: `HF_TOKEN` or `--token-file FILE` (owner-only mode, no `--token` flag).
- S3: the boto3 environment/instance/profile chain; `S3_ACCESS_KEY_ID`,
  `S3_SECRET_ACCESS_KEY`, and `S3_SESSION_TOKEN` are accepted as explicit aliases, as are the
  standard `AWS_*` names. Only `endpoint`, `bucket`, `prefix`, `region`, and `profile` may appear in
  YAML.

Validate configuration with:

```bash
uv run model-cache config validate --config examples/config.yaml
```

See [`docs/configuration.md`](docs/configuration.md).

## Usage

```text
model-cache download MODEL [--revision REV] [--cache-dir DIR] [--token-file FILE]
                   [--dry-run] [--json] [--force --replace --yes]
model-cache list [--json] [--cache-dir DIR]
model-cache inspect MODEL [--revision REV] [--json]
model-cache verify MODEL [--revision REV] [--sample N] [--json]
model-cache export-manifest MODEL [--revision REV] [--output FILE] [--json]
model-cache distribute MODEL [--revision REV] --destination NAME [--dry-run] [--json]
model-cache storage [--cache-dir DIR] [--json]
model-cache prune [--dry-run] [--yes] [--max-age-days N] [--expire-leases] [--json]
model-cache import --source PATH --model-id MODEL [--revision REV] [--move]
                    [--manifest FILE --verify-checksums] [--replace] [--json]
model-cache remove MODEL [--revision REV] [--yes] [--force] [--dry-run]
model-cache mark-in-use MODEL [--revision REV] [--owner TEXT]
model-cache release MODEL [--revision REV] [--owner TEXT]
model-cache demo [--output DIR]
model-cache version
model-cache config validate|show [--config FILE] [--json]
```

Typical workflow:

```bash
# Download and record with upstream checksums where available.
uv run model-cache download Qwen/Qwen2.5-0.5B-Instruct --revision main

# Inspect and verify.
uv run model-cache inspect Qwen/Qwen2.5-0.5B-Instruct
uv run model-cache verify Qwen/Qwen2.5-0.5B-Instruct

# Export a validated manifest for an air-gapped import.
uv run model-cache export-manifest Qwen/Qwen2.5-0.5B-Instruct \
  --output /media/usb/pai-manifest.json

# Protect while a runtime uses the path.
uv run model-cache mark-in-use Qwen/Qwen2.5-0.5B-Instruct --owner runtime-gpu-01

# Distribute to a configured peer.
uv run model-cache distribute Qwen/Qwen2.5-0.5B-Instruct --destination peer-gpu-02 --dry-run
uv run model-cache distribute Qwen/Qwen2.5-0.5B-Instruct --destination peer-gpu-02

# Release and inspect storage; prune only when intended.
uv run model-cache release Qwen/Qwen2.5-0.5B-Instruct --owner runtime-gpu-01
uv run model-cache storage --json
uv run model-cache prune --max-age-days 30 --dry-run
```

All commands that change state support a dry-run where meaningful. Deletion and actual prune
require `--yes`. Overwriting an existing revision requires `--replace` (and `--yes` for
non-interactive confirmation). Active leases require `remove --force`, which prints an explicit
warning.

Full command reference: [`docs/usage.md`](docs/usage.md).

## Integration

The runtime manager and deployment kit consume a local path plus `pai-manifest.json`:

```yaml
model:
  source: local
  path: /var/lib/pai/models/Qwen/Qwen2.5-0.5B-Instruct/main
  revision: main
```

Recommended sequence:

1. `model-cache download` or `model-cache import`.
2. `model-cache verify` (or rely on the verified manifest when checksums exist).
3. `model-cache mark-in-use --owner <runtime-id>` before deployment.
4. Start the runtime with the returned path.
5. Use `release` after the runtime stops. Leases with old heartbeats are protected until an
   operator explicitly uses `prune --expire-leases`.

JSON output is stable enough for scripts: progress and final results are emitted on stdout; logs and
human progress go to stderr. See [`docs/integration.md`](docs/integration.md).

## Testing

```bash
uv run ruff check .
uv run mypy src
uv run pytest -q
```

Default tests are offline: a local fake Hugging Face source and an in-memory S3 client are used.
Integration tests are marked `integration` and deselected by default. The suite covers partial
downloads/resume state, checksum mismatch, path traversal, duplicate avoidance, lease protection,
prune safety, local distribution, S3 skip/upload/failure, import, configuration, redaction, and the
CLI. Real HTTP range resume remains delegated to `huggingface_hub` and is documented as the external
boundary not exercised without network access.

See [`docs/testing.md`](docs/testing.md) for the exact boundaries between simulated and real
network behaviour.

## Troubleshooting

| Symptom | Cause and action |
|---|---|
| `timed out waiting for lock` | Another model-cache process holds the registry or model lock. Retry after it exits; stale lock files are harmless. |
| `quota exceeded` | Raise `quota_bytes`, release old models, or use a different cache directory. |
| `insufficient free space` | Lower `free_space_reserve_bytes` only after checking the host, or free space. |
| `checksum mismatch` | The source or cache was modified. The corrupted file is removed and staging is kept for retry. Inspect then rerun or `--force --replace`. |
| `manifest ... failed validation` | Do not hand-edit checksums. Re-import with a trusted manifest or redownload. |
| `active lease` | Release the lease or use `remove --force` after confirming no runtime is using the model. |
| Hub 401/403 | Set `HF_TOKEN` or pass an owner-only `--token-file`. Never put tokens in YAML or shell history. |
| S3 `NoCredentials` | Configure the boto3 environment/profile chain; credentials are never read from YAML. |

More: [`docs/troubleshooting.md`](docs/troubleshooting.md) and the
[FAQ](docs/faq.md).

## Security

- Tokens come only from `HF_TOKEN`/`HUGGING_FACE_HUB_TOKEN` or an owner-only token file.
- There is no plaintext secret storage in configuration, the registry, or manifests.
- Error strings and log lines are passed through token/authorization/AWS-key redaction.
- Model IDs, revisions, manifest paths, destination names, and symlinks are validated.
- Paths are bracketed under the cache root and deletion requires an atomic rename to trash.
- Upstream checksums are used only when they actually exist; otherwise checksum is `null` and
  verification is explicitly size-only.
- Pickle-based formats trigger a warning recommending safetensors; custom Python code is never
  imported or executed by this tool.
- Cache files are `0644` for same-user runtimes; manifests, registry, lock files, and token files
  are owner-only.

This is a local file-management tool, not a sandbox. Model code can still be unsafe when loaded by
another process. See [`SECURITY.md`](SECURITY.md) and [`docs/security.md`](docs/security.md).

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Contributions must keep the default test suite offline,
preserve checksum honesty, avoid real credentials, and keep destructive operations gated. Planned
improvements and explicit non-goals are listed in the [roadmap](docs/roadmap.md).

## Licence

Apache License 2.0. See [`LICENSE`](LICENSE).

Copyright 2026 Abdul Rahman.
