# Configuration

Configuration is YAML validated by strict Pydantic models. Unknown keys are rejected; secrets are
not part of the schema.

## Precedence

```text
CLI flag  >  MODEL_CACHE_* / PAI_CONFIG_FILE environment  >  YAML  >  built-in default
```

Exceptions and details:

- A `--config FILE` path is required to exist. A missing default config file is ignored.
- `MODEL_CACHE_CONFIG_FILE` takes precedence over `PAI_CONFIG_FILE`.
- The default discovery path is `~/.config/pai/model-cache.yaml` if it exists.
- Scalar settings (cache dir, state dir, quota, reserve, lease TTL, workers) can be overridden by
  environment variables. Destination lists are YAML-only.
- `--cache-dir` and `--state-dir` override everything for that command.
- Relative `cache_dir`, `state_dir`, and local destination paths are resolved against the current
  working directory at runtime. Examples use absolute paths.

## Schema

```yaml
apiVersion: pai/v1
kind: ModelCacheConfig
metadata:
  name: local
  labels:
    environment: production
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
      profile: default
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `apiVersion` | `pai/v1` | required | Collection contract version |
| `kind` | `ModelCacheConfig` | required | Document kind |
| `metadata.name` | string | required | Configuration name shown by `config show` |
| `metadata.labels` | string map | `{}` | Optional labels |
| `spec.cache_dir` | path | `<state_dir>/models` | Root of verified model directories |
| `spec.state_dir` | path | `~/.local/share/pai/model-cache` | Registry and locks |
| `spec.quota_bytes` | integer ≥ 0 | unlimited | `0` means unlimited; quota applies to the cache root |
| `spec.free_space_reserve_bytes` | integer ≥ 0 | `1073741824` (1 GiB) | Never intentionally consume the last N bytes |
| `spec.lease_ttl_seconds` | integer > 0 | `86400` | Heartbeat age at which a lease is stale |
| `spec.max_workers` | 1–64 | `8` | Passed to Hugging Face snapshot download |
| `spec.destinations[]` | list | `[]` | Local and S3 distribution targets |

### Local destination

```yaml
- name: peer-gpu-02
  type: local
  path: /mnt/models
```

`name` must match `[a-z0-9][a-z0-9._-]{0,63}`. The destination root must not be inside the cache
directory.

### S3 destination

```yaml
- name: backup-minio
  type: s3
  endpoint: ${S3_ENDPOINT}
  bucket: ${S3_BUCKET}
  prefix: models
  region: us-east-1
  profile: default
```

- `endpoint` is optional; it must be an absolute `http://` or `https://` URL with a host. If
  omitted, `S3_ENDPOINT` is used, then the boto3 default endpoint. Endpoints with embedded
  credentials or query/fragment tokens are rejected.
- `bucket` is required and can interpolate an environment variable, but that variable must exist
  when the file is loaded (or use `${S3_BUCKET:-fallback}`).
- `prefix` must not contain empty, `.` or `..` path segments.
- `profile` references a boto3 shared profile; no credential material is stored.
- Credentials come from boto3's environment/instance/profile chain. There are no access-key fields.

## Environment interpolation

`${VAR}` requires the variable. `${VAR:-default}` falls back to the literal default when the
variable is unset. Empty variables are used as empty strings. Missing required variables produce a
configuration error that names the variable—not its value.

Secrets must not be interpolated into this file. Use `HF_TOKEN` for Hub access and the boto3
credential chain for S3.

## Environment variables

| Variable | Used for |
|---|---|
| `MODEL_CACHE_CONFIG_FILE` | Preferred config path |
| `PAI_CONFIG_FILE` | Shared collection config path (lower priority) |
| `MODEL_CACHE_DIR` | Cache root override |
| `MODEL_CACHE_STATE_DIR` | State/registry directory override |
| `MODEL_CACHE_QUOTA_BYTES` | Quota override; `0` disables |
| `MODEL_CACHE_FREE_SPACE_RESERVE_BYTES` | Reserve override |
| `MODEL_CACHE_LEASE_TTL_SECONDS` | Lease TTL override |
| `MODEL_CACHE_MAX_WORKERS` | Hub worker count override |
| `MODEL_CACHE_LEASE_OWNER` | Default lease owner |
| `HF_TOKEN`, `HUGGING_FACE_HUB_TOKEN` | Private/gated Hub access; never logged |
| `S3_ENDPOINT`, `S3_BUCKET` | S3 defaults/interpolation |
| `S3_ACCESS_KEY_ID`, `S3_SECRET_ACCESS_KEY`, `S3_SESSION_TOKEN` | Explicit S3 credential aliases; never logged |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | Standard boto3 credential names; never logged |
| `PAI_LOG_LEVEL` | `debug`, `info`, `warning`, `error`; default `warning` |
| `PAI_LOG_FORMAT` | `json` (default) or `text` |

CLI flags override the `MODEL_CACHE_*` values for that invocation.

## Validation

```bash
uv run model-cache config validate --config examples/config.yaml
uv run model-cache config validate --config examples/config.yaml --json
uv run model-cache config show --config examples/config.yaml
```

Validation reports:

- YAML syntax errors;
- unknown top-level, metadata, spec, or destination keys;
- duplicate destination names;
- invalid identifiers, quota, reserve, lease TTL, or worker counts;
- missing required interpolation variables;
- cache root equal to a filesystem root.

`config show` renders the resolved values and destinations. Secrets are absent by construction;
output is still passed through redaction.

## Quota and reserve semantics

- `quota_bytes: 0` is stored as unlimited.
- The quota covers the entire cache root, including active staging directories and unregistered
  content, not only the sum of registry records.
- A download checks `actual cache usage + remaining transfer` against the quota and
  `free disk - remaining transfer` against the reserve before creating staging.
- During a real Hugging Face download, a throttled progress guard rechecks quota and reserve. It is
  best-effort: the library's worker loop aborts when the guard raises, but an in-flight HTTP chunk
  may still finish. The preflight check is the primary enforcement. A final check before promotion
  prevents a completed tree from being registered if the quota/reserve was breached anyway.
- Replacing an existing model is conservative: both old and new trees are counted until the old
  tree is moved to trash. A full disk cannot be safely reclaimed mid-download.

## Logging

Logs go to stderr. Default format is JSON Lines with required fields
`timestamp`, `level`, `service`, `version`, `message`. `PAI_LOG_FORMAT=text` switches to a
human-readable form for development. Command results stay on stdout.

```bash
PAI_LOG_LEVEL=debug PAI_LOG_FORMAT=text uv run model-cache verify publisher/model
```
