# Installation

## Requirements

- Python 3.11, 3.12, or 3.13.
- A POSIX filesystem for atomic renames and `flock` locking. The code has a Windows `msvcrt`
  locking fallback, but Linux/macOS is the supported production target.
- Optional: `boto3` for S3-compatible distribution.
- Optional: a Hugging Face token for private/gated repositories.

## Recommended development install with uv

```bash
cd private-ai-infra/model-artifact-manager
uv venv
uv pip install -e '.[dev]'
uv run model-cache version
uv run model-cache demo
```

`uv` selects Python 3.11 or newer from the system. The test suite and demo work without network
access.

## Production install

From a source checkout:

```bash
uv venv
uv pip install -e .
# S3 distribution support:
uv pip install -e '.[s3]'
```

If you build a wheel or sdist:

```bash
uv build
# dist/model_artifact_manager-0.1.0-py3-none-any.whl
uv pip install dist/model_artifact_manager-0.1.0-py3-none-any.whl
```

The package installs the console script `model-cache`. The module entry point is:

```bash
uv run python -m model_artifact_manager --help
```

## Optional dependencies

| Extra | Provides | Required for |
|---|---|---|
| `s3` | `boto3` | Real S3/MinIO distribution |
| `dev` | `pytest`, `ruff`, `mypy`, `build`, `boto3`, type stubs | Development, CI, tests |

Local distribution, Hugging Face download, import, verification, storage accounting, leases, and
pruning do not require boto3.

## First-run directories

Defaults:

- state directory: `~/.local/share/pai/model-cache`
- registry: `~/.local/share/pai/model-cache/registry.db`
- cache: `~/.local/share/pai/model-cache/models`
- lock files: `<state-dir>/registry.lock` and `<state-dir>/locks/`

The state directory is created with mode `0700`; the registry, manifests, and lock files are mode
`0600`. Model files are mode `0644` so a same-user inference runtime can read them.

Override for a shared service account:

```bash
uv run model-cache download publisher/model \
  --cache-dir /var/lib/pai/models \
  --state-dir /var/lib/pai/model-cache
```

Configuration can also set `cache_dir` and `state_dir`; CLI flags win. See
[configuration.md](configuration.md).

## Tokens

Never pass a token on the command line. Use the environment:

```bash
export HF_TOKEN=...
uv run model-cache download publisher/private-model
```

or an owner-only file:

```bash
install -m 600 /dev/null /etc/pai/hf-token
printf '%s\n' "$HF_TOKEN" > /etc/pai/hf-token
uv run model-cache download publisher/private-model --token-file /etc/pai/hf-token
```

Files readable by group or others are rejected. A symlinked token file is rejected.

## S3 credentials

Only the endpoint/bucket/prefix/region/profile belong in YAML. Credentials come from the standard
boto3 chain (environment, shared profile, instance role, or workload identity). `S3_ACCESS_KEY_ID`,
`S3_SECRET_ACCESS_KEY`, and `S3_SESSION_TOKEN` are accepted as explicit aliases; standard AWS names
work too. There is no `access_key` or `secret_key` configuration key; the schema rejects them.

## Verification after installation

```bash
uv run model-cache version
uv run model-cache config validate
uv run model-cache demo
uv run pytest -q
```

The package does not ship container images in `0.1.0`. Deployment packaging belongs to the
collection's deployment kit. The CLI can be installed as a normal Python console application.
