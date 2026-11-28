# Usage

All examples assume `uv run`; a normal installation exposes `model-cache` directly.

```bash
uv run model-cache --help
uv run model-cache <command> --help
```

## Common options

| Option | Applies to | Meaning |
|---|---|---|
| `--config FILE` | most commands | YAML configuration |
| `--cache-dir DIR` | model-reading commands | Override cache root |
| `--state-dir DIR` | most commands | Override registry/lock directory |
| `--revision REV` | model commands | Branch, tag, or commit; default `main` |
| `--output PATH` | export-manifest, demo | Manifest file or demo workspace |
| `--json` | most commands | Machine-readable stdout; errors on stderr |
| `--dry-run` | download, distribute, prune, import, remove | Plan without changing state |

Precedence: CLI flags > environment > YAML > defaults. See [configuration.md](configuration.md).

## `download`

```bash
model-cache download publisher/model
model-cache download publisher/model --revision v1.0
model-cache download publisher/model --revision 0123abc... --allow-pattern '*.json' \
  --allow-pattern '*.safetensors' --ignore-pattern '*.bin' --max-workers 4
model-cache download publisher/private --token-file /etc/pai/hf-token
model-cache download publisher/model --dry-run --json
```

- The download is staged under the deterministic cache path and promoted atomically.
- If a valid registered copy exists, it is reported as `already_present`; the Hub source is not
  called.
- `--force` requests redownload; if a target exists, `--replace` is also required because the old
  directory is backed up during promotion.
- `--replace` prompts in an interactive terminal or requires `--yes` in scripts/JSON mode.
- `--dry-run` fetches metadata (network) and prints a plan; it does not create staging or registry
  rows.
- `--allow-pattern`/`--ignore-pattern` create a deliberately partial snapshot. The manifest records
  `complete: false` and the patterns; rerunning the same selection is idempotent, while a different
  selection requires `--replace` rather than silently treating the subset as complete.
- Structured progress with `--json` is newline-delimited JSON. Events include
  `download.planned`, `download.started`, `download.file_progress`, `download.verifying`,
  `download.completed`, and a final result object. See [download-verification.md](download-verification.md).

## `list`

```bash
model-cache list
model-cache list --json
model-cache list --cache-dir /var/lib/pai/models
```

Shows the cache root, model count, registered size, free space, quota, unused models (no lease,
not accessed for 30 days), and per-model revision, size, file count, manifest verification status,
lease counts, and unused flag.

## `inspect`

```bash
model-cache inspect publisher/model
model-cache inspect publisher/model --revision v1.0 --json
```

Shows source, path existence, registry size and file count, licence, timestamps, manifest hash and
whether it still matches the registry, stored verification flag, unverified file count, warnings,
all leases with active/stale status, and the ten most recent usage events.

## `verify`

```bash
model-cache verify publisher/model
model-cache verify publisher/model --sample 100
model-cache verify publisher/model --json
```

- Full verification rehashes every file that has a recorded SHA-256, reports missing and unexpected
  files, and checks all sizes.
- `--sample N` rehashes a deterministic sample of N checksum-bearing files. The result is labelled
  `scope: sample`; it cannot produce a full-coverage `ok` unless N covers all hashed files.
- The result includes `complete`, which is false for pattern-limited downloads. A checksum `ok` on a
  subset does not imply the full repository is cached. Files without a source checksum are reported
  as `size_only` and the result is `partial`, never claimed as checksum-verified.
- Exit code is `1` on missing, modified, extra, symlinked, or hash-mismatched content; `0` for
  `ok`/`partial`.

## `export-manifest`

```bash
model-cache export-manifest publisher/model
model-cache export-manifest publisher/model --revision v1.0 --output /media/usb/pai-manifest.json
model-cache export-manifest publisher/model --revision v1.0 --json
model-cache export-manifest publisher/model --revision v1.0 --output out.json --json
```

- Resolves the model and revision from the local registry, then requires the registered cache
  directory to still exist.
- Validates the cached `pai-manifest.json`: schema, model/revision identity, canonical hash against
  the registry, recorded file count and size, symlink safety, the exact on-disk file set, and each
  file size. Any inconsistency is an error rather than an export of doubtful metadata.
- Structural validation does not rehash every file. Run `model-cache verify` first when full
  checksum coverage is required.
- Without `--output`, the manifest document is the only stdout output, so it can be piped or
  redirected. With `--output`, the manifest is written atomically with owner-only permissions where
  practical, and a human summary is printed.
- `--json` emits a result object instead of the bare document. It includes `status`, `model_id`,
  `revision`, `path`, `output`, `manifest_hash`, size and file counts, verification/completeness
  flags, warnings, and the full `manifest` object.
- The manifest schema has no token or credential fields; human and JSON command output is redacted.
- Exit code is `1` when the model/revision is not registered, the cache path is missing, or the
  manifest and cache disagree.
- Use the exported file with `import --manifest ... --verify-checksums` on an air-gapped host, or
  ship it beside a model archive as the expected truth.

## `distribute`

```bash
model-cache distribute publisher/model --destination peer-gpu-02 --dry-run
model-cache distribute publisher/model --destination backup-minio
model-cache distribute publisher/model --destination peer-gpu-02 --replace --yes
```

Destination names come from configuration. Local destinations copy with per-file resume and verify
while writing; S3 destinations use `boto3` and HEAD metadata. A differing manifest or unexpected
files require `--replace`. See [distribution.md](distribution.md).

## `storage`

```bash
model-cache storage
model-cache storage --max-age-days 60
model-cache storage --json
```

Reports actual cache-tree bytes, registered model bytes, unregistered/other bytes (manifests,
staging, trash), disk free/total, quota and remaining quota, free-space reserve, per-model actual and
registry sizes, lease owners, unused status, and diagnostics for registry paths that escape the
cache or cannot be read.

## `prune`

```bash
model-cache prune --max-age-days 30 --dry-run
model-cache prune --max-age-days 30 --dry-run --json
model-cache prune --max-age-days 30 --yes
model-cache prune --max-age-days 30 --yes --expire-leases
```

Candidate rule: no leases at all and `last_accessed_at` older than the cutoff. Active leases are
never candidates. Stale leases (heartbeat older than `lease_ttl_seconds`) block pruning unless
`--expire-leases` is explicit; only stale leases are expired, never active ones. Actual deletion
requires `--yes`, re-checks leases and access time under the model/registry locks, and reports
candidates, blocked models, expired leases, deleted models, and errors. Partial failures exit `1`.

## `import`

```bash
model-cache import --source /media/usb/model --model-id publisher/model --revision v1.0
model-cache import --source ./model --model-id publisher/model --move --yes
model-cache import --source ./model --model-id publisher/model --license apache-2.0
model-cache import --source ./model --model-id publisher/model \
  --manifest ./pai-manifest.json --verify-checksums
model-cache import --source ./model --model-id publisher/model --dry-run --json
```

- The source must be a real directory, not a symlink, archive, home directory, or filesystem root.
- Every entry must be a regular file; internal symlinks are rejected.
- The directory must look like a model: `config.json` or a known weight suffix.
- All files are hashed during the scan and again while copying; a source change aborts the import.
- Without a supplied manifest, computed hashes become the local integrity baseline and
  `verified: true` describes *local hash consistency*, not upstream authenticity.
- With `--manifest` + `--verify-checksums`, every expected file must exist, have the exact size, and
  have the expected SHA-256 where one is supplied. Extra files are rejected. Missing checksums are
  recorded as `null`/size-only. The manifest identity must match `--model-id` and `--revision`.
- `--move` deletes the source only after successful promotion and registration; it requires an
  interactive confirmation or `--yes`. Moving a path inside the cache is refused.
- `--replace` backs up an existing target and replaces it after confirmation.

See [offline-import.md](offline-import.md).

## `remove`

```bash
model-cache remove publisher/model --dry-run
model-cache remove publisher/model --yes
model-cache remove publisher/model --yes --force
```

Deletion requires `--yes`. The command prints exactly what will be deleted: path, file count, size,
and lease owners. Active leases block deletion unless `--force`, which prints an explicit warning.
Deletion is an atomic rename to `.trash` followed by recursive removal and registry cleanup.
`--dry-run` shows the plan, including a warning when force would be needed.

## `mark-in-use` / `release`

```bash
model-cache mark-in-use publisher/model --owner runtime-gpu-01
model-cache mark-in-use publisher/model --owner runtime-gpu-01 --json
model-cache release publisher/model --owner runtime-gpu-01
```

- `mark-in-use` creates a lease or updates its heartbeat. Multiple owners can lease the same model.
- The default owner is `$MODEL_CACHE_LEASE_OWNER` or `user@hostname`.
- There is no automatic heartbeat daemon. A runtime manager should re-run `mark-in-use` before the
  TTL elapses, or use a lease TTL longer than the deployment.
- `release` removes only the named owner's lease. Remaining owners are reported.
- Stale leases keep protecting the model. Only `prune --expire-leases` expires stale heartbeats.

## `demo`

```bash
model-cache demo
model-cache demo --output /tmp/model-cache-demo
```

Creates a synthetic model, imports, lists, inspects, verifies, distributes to a local peer, shows
storage, leases the model, demonstrates blocked prune, releases, and ends with a prune dry-run.
No network. It raises a demo error if any assertion in the flow fails.

## `version`

```bash
model-cache version
model-cache version --json
```

## `config validate` / `config show`

```bash
model-cache config validate --config examples/config.yaml
model-cache config validate --config examples/config.yaml --json
model-cache config show --config examples/config.yaml
```

`validate` checks syntax, interpolation, schema, duplicate destination names, and scalar ranges.
`show` prints the resolved public configuration; secrets are not part of the model.

## JSON conventions

- Success objects are JSON objects on stdout.
- `export-manifest` writes the manifest document itself to stdout unless `--json` (a result object
  with an embedded `manifest`) or `--output` is used.
- Download progress is one JSON object per line on stdout; the final line is the result.
- Errors are a JSON object on stderr with `{"event":"error","ok":false,"error":{"type","message"}}`.
- Human progress and logs go to stderr, keeping stdout parseable.
- Model IDs, revisions, paths, and sizes are included; tokens and authorization values are not.
- All printable output is passed through redaction.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Success, or a verification result of `ok`/`partial` |
| `1` | Expected failure: validation, conflict, missing model, verification failure, safety refusal |
| Click/Typer usage code | Invalid arguments/options, emitted by Click before the command runs |

`prune` exits `1` if any individual deletion failed after reporting results. `verify` exits `1` on
failed verification. `export-manifest` exits `1` for an unregistered model, a missing cache path, or
an inconsistent manifest. A `remove` without `--yes`, an active lease without `--force`, and a
conflict without `--replace` all exit `1`.

## Scripting examples

Download and verify, stopping on failure:

```bash
set -euo pipefail
model-cache download publisher/model --revision main --json > download.jsonl
model-cache verify publisher/model >/dev/null
path=$(model-cache inspect publisher/model --json | jq -r .path)
echo "runtime path: $path"
```

Lease around a deployment:

```bash
owner=runtime-$(hostname)
model-cache mark-in-use publisher/model --owner "$owner"
trap 'model-cache release publisher/model --owner "$owner"' EXIT
# start runtime with the inspected path
```

Plan retention:

```bash
model-cache prune --max-age-days 30 --dry-run --json | jq -r '.candidates[] | .model_id'
```
