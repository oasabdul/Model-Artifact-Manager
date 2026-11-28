# Troubleshooting

## Lock timeouts

```text
Error: timed out after 30.0s waiting for lock ...
```

Another `model-cache` operation holds the per-model or registry lock. Check running processes and
wait. Lock files themselves are never the lock; deleting them is safe but does not force another
process to stop. Do not kill a download mid-promotion; let it fail and leave staging, or wait.

## Download failures

| Message | Meaning |
|---|---|
| `Hugging Face metadata request failed` | Network, auth, missing repo/revision, or gated access. Check `HF_TOKEN`/token-file. |
| `Hugging Face download failed ... staging state` | Transfer failed. Rerun the command to resume; inspect `<staging>/.incomplete` for the redacted error and attempts. |
| `no files matched the allow/ignore patterns` | Patterns excluded everything. Adjust the glob and retry. |
| `checksum mismatch` | Upstream content did not match its declared hash, or local corruption occurred. The offending file is removed; retry. |
| `size mismatch` | Metadata/file inconsistency. Retry; if persistent, pin another commit or inspect the source. |
| `refusing to overwrite existing model path` | Unregistered/invalid directory or force without replace. Run `inspect`; use `--replace --yes` only after review. |

### Resume

Staging is deterministic. Delete it only when you intentionally abandon resume. To restart cleanly:

```bash
# Confirm no model-cache process is running.
rm -rf /var/lib/pai/models/publisher/model/.<encoded-revision>.staging
```

The target must never have been created for a failed download. If it exists, use `inspect` and
`verify` before considering `--force --replace`.

## Token errors

- `token file must not be readable by group or others (found mode 0644)`: `chmod 600 FILE`.
- `token file must be a regular file, not a symlink`.
- `401`/`403` from the Hub: token may be invalid, expired, or lack access to a gated repository.
- Tokens in output appear as `<redacted>`. If a secret still appears, report it; do not paste it
  publicly.

## Verification failures

```bash
model-cache inspect publisher/model
model-cache verify publisher/model --json
```

- `missing_model`: the registry path disappeared. Restore/redownload or remove the registry row.
- `unexpected`: a file not in the manifest exists. Do not ignore; inspect provenance and
  `--replace` or clean the tree.
- `checksum`: content changed. Re-download that model revision after investigation.
- `manifest_hash`: the manifest was edited or restored from another version. Re-import a trusted
  manifest or replace the model.
- `partial` with `size_only`: the source had no SHA-256. This is expected, not a hidden success.
  Use a trusted supplied manifest for full checksums.

## Quota and disk

```bash
model-cache storage --json
```

- `quota exceeded`: increase quota, prune/release old models, or use another cache.
- `insufficient free space`: reserve is `free_space_reserve_bytes`; free space or lower reserve
  deliberately.
- Unregistered bytes include manifests, `.trash`, and orphan staging. Review before removing.
- A failed import leaves no staging (it cleans up); a failed download intentionally keeps staging.

## Prune and leases

- `prune` skipped a model: inspect `blocked` reasons. Active lease, stale lease without
  `--expire-leases`, or recent access are possible.
- `--max-age-days 0` selects anything not accessed at the exact instant of the scan; useful in demos,
  dangerous in production.
- A stale lease is not a bug. It is fail-safe. Confirm the runtime is gone, then use
  `--expire-leases`.
- `remove --force` is an override. Confirm no process has the path open; POSIX open files may
  continue after unlink, but new loads will fail.

## S3

- `S3 distribution requires boto3`: install `model-artifact-manager[s3]`.
- `NoCredentialsError`: configure `AWS_ACCESS_KEY_ID`/`AWS_SECRET_ACCESS_KEY`, a shared profile, or
  instance role. Credentials are not read from YAML.
- `NoSuchBucket`/403: endpoint, bucket, region, or policy.
- Skip/repair behaviour depends on `pai-sha256` metadata from a previous upload. Objects uploaded by
  other tools have size-only or conflict semantics.
- Replace does not delete stale keys. Use versioning or delete the prefix.

## JSON parsing

Only stdout is machine-readable. Native Hugging Face progress bars are written to stderr. For
download, parse each stdout line as JSON; the final line is the result. Human warnings go to stderr.

## Configuration

```bash
model-cache config validate --config FILE --json
```

Common causes: unknown key, duplicate destination, missing `${VAR}`, cache root set to `/`, invalid
quota/worker/TTL, or an S3 bucket omitted. `config show` displays effective values.

## Registry

- `database is locked`: SQLite busy timeout expired. Reduce concurrent heavy operations; do not
  edit the DB by hand.
- `registry schema version ... newer`: the database was created by a newer release. Use that
  release or a compatible migration; do not downgrade in place.
- Corrupt database: restore from backup. The cache tree can be re-imported if manifests are intact.

## Debugging

```bash
PAI_LOG_LEVEL=debug PAI_LOG_FORMAT=text model-cache verify publisher/model
```

Traces still pass through redaction. For a reproducible bug, collect command, version, Python
version, OS, and error type—not tokens, model bytes, or private registry contents.

## Reporting

See [SECURITY.md](../SECURITY.md) for vulnerabilities and the repository issue tracker for normal
bugs. Include the exact command and exit code.
