# Distribution

Distribution copies a verified cached model plus its manifest to a configured destination. It is
not a model server and does not transform weights.

## Destinations

Configured in YAML under `spec.destinations`; names are stable identifiers. The `destinations` table
in the registry records public configuration after a successful distribution, never credentials.

### Local

```yaml
- name: peer-gpu-02
  type: local
  path: /mnt/models
```

Target layout:

```text
<destination.path>/<publisher>/<model>/<encoded-revision>/
  pai-manifest.json
  <model files>
```

Checks before writing:

- source is registered and its manifest hash matches the registry;
- all source paths are safe and symlink-free;
- destination root is not inside the cache (which would create an untracked duplicate);
- source/destination directories do not overlap;
- free space is sufficient for the bytes that need copying.

### S3 / MinIO

```yaml
- name: backup-minio
  type: s3
  endpoint: ${S3_ENDPOINT}
  bucket: ${S3_BUCKET}
  prefix: models
  region: us-east-1
  profile: default
```

Key layout:

```text
<prefix>/<publisher>/<model>/<encoded-revision>/pai-manifest.json
<prefix>/<publisher>/<model>/<encoded-revision>/<relative file path>
```

`boto3` is optional. Without it, S3 destinations fail with an installation hint unless a test client
is injected through the library API. Credentials come from the boto3 environment/profile/instance
chain. Endpoint credentials embedded in a URL are not part of the schema or documented usage.

## Local algorithm

1. Acquire the source model lock, then the destination lock (`<dest>/.pai-locks/<hash>.lock`).
2. Validate source manifest identity/hash and file paths.
3. Analyze the target:
   - no target: copy all;
   - matching manifest: skip identical files, copy missing/corrupt files (repair);
   - no/invalid manifest but only expected files: treat as an interrupted copy and resume;
   - unexpected files or a different manifest: conflict, require `--replace`;
   - `--replace`: move the old target to trash and copy fresh.
4. Copy each needed file to a unique temporary path in the destination directory, hashing while
   writing. Compare size and source SHA-256. `fsync`, chmod `0644`, then atomic `os.replace`.
5. Write the source manifest bytes atomically as the last file, mode `0600`.
6. Walk the target and require the exact expected file set.
7. Record destination and usage. On replacement failure, remove the new tree and restore the trash.
8. Purge the old target only after success.

Second distribution of identical content is a no-op: every file is skipped after size/SHA-256
comparison, and `manifest_written` is `false` unless the target had no manifest.

`--dry-run` performs analysis and hashing of existing files (reads only) and returns a plan. It does
not create directories or locks. If the target is conflicting, dry-run can raise the same conflict
as a real run rather than pretend it can proceed without replacement.

## S3 algorithm

1. Acquire the source model lock.
2. HEAD the manifest key.
   - matching `pai-manifest-hash` and size: resumable/manifest already present;
   - different manifest and no `--replace`: conflict;
   - different manifest with `--replace`: overwrite changed files and manifest.
3. For each manifest file, HEAD the object:
   - size and `pai-sha256` metadata match: skip as verified;
   - no local checksum and size matches: skip as size-only, never claim verification;
   - object differs with a matching manifest: re-upload to repair;
   - object differs without a manifest anchor and no `--replace`: conflict;
   - absent: upload.
4. Upload with metadata:
   ```text
   pai-model-id, pai-revision, pai-size, pai-verified,
   pai-sha256 (only when a checksum exists)
   ```
5. HEAD each uploaded object and verify content length and checksum metadata.
6. Upload the manifest last with `pai-manifest-hash`, manifest SHA-256, model identity, and size;
   HEAD-verify it.
7. Record destination and usage.

`upload_file` provides multipart handling. A failure before the manifest leaves no new manifest;
objects already uploaded are candidates for resume. A failure after the manifest upload is reported
as a distribution error, but the manifest indicates a complete intended set.

### S3 limitations

- HEAD cannot re-read object bodies. Skipping trusts checksum metadata written by this tool (or
  compatible tooling). It is not a full remote rehash. Use bucket integrity features or a separate
  audit job for stronger guarantees.
- Multipart ETags are not SHA-256; they are not compared as checksums.
- `--replace` overwrites keys and the manifest but does **not** delete stale keys that no longer
  appear in the new manifest. The result warns about this. Delete the prefix or use versioned
  buckets when revisions change.
- Dry-run performs real HEAD requests. It is offline only when a fake/injected client is used by
  tests.
- No S3-side leases. Leases protect the local source; destination object retention is bucket
  policy.

## Conflict rules

| Situation | Default | With `--replace` |
|---|---|---|
| Local target has same manifest, missing files | resume copy | fresh copy |
| Local target has same manifest, extra files | conflict | fresh copy, extras removed |
| Local target has a different manifest | conflict | fresh copy, old backed up |
| S3 manifest differs | conflict | upload changed objects + manifest; stale keys remain |
| S3 object differs, manifest same | repair upload | repair upload |
| S3 object differs, no manifest | conflict | upload |

`--replace` prompts interactively; non-interactive/JSON use requires `--yes`.

## Verification claims

The distribution result's `verified` is true only when every source file has a SHA-256 and every
copied/skipped file matched it. Size-only files keep `verified: false` and are listed as unverified.
The source manifest is copied byte-for-byte and remains the authoritative record.

## OCI distribution

OCI/ORAS distribution is a **future adapter**, not implemented in `0.1.0`. No OCI command or
configuration type exists, and the CLI does not claim OCI support.

## Library injection

Tests inject an in-memory S3 client implementing:

```python
head_object(Bucket=..., Key=...) -> mapping
upload_file(Filename=..., Bucket=..., Key=..., ExtraArgs=...) -> any
```

The real adapter satisfies the same protocol with a boto3 client. There is no custom S3 HTTP
implementation.
