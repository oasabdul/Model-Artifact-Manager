# FAQ

Answers to common operational questions. Commands assume the `model-cache` console script is
installed; prefix with `uv run` in a development checkout.

## Downloads and duplicates

### Does `download` resume an interrupted transfer?

Yes, through the staging contract. A failed or interrupted download leaves
`<cache>/<publisher>/<model>/.<revision>.staging/` with a `.incomplete` marker. The target directory
and registry are untouched. The next `download` for the same model revision reuses that staging
directory, and `huggingface_hub` resumes per-file HTTP state. The marker records attempts, timestamps,
the target path, and the last redacted error.

The default test suite simulates resume at the staging/source boundary because it must not use the
network. Real range requests belong to `huggingface_hub` and are covered only by opt-in integration
tests.

### Why does a second download say `already_present`?

Before contacting the Hub, the tool checks the registry row, the deterministic target path, the
manifest identity and canonical hash, the on-disk file set, and every file size. If all match, no
metadata request or transfer occurs. This avoids rehashing multi-gigabyte artifacts on every run.

Sizes are not checksums. Run `model-cache verify MODEL` on a schedule or before sensitive promotion.
Use `--force --replace --yes` only when you intend to redownload.

### A branch moved. Why wasn't the new commit downloaded?

Revisions are treated as immutable snapshots once cached. A changed `main` is a conflict, not a
silent overwrite, so running workloads keep the artifact they verified. Pin production revisions to
commit SHAs. To accept new content, inspect the existing model and use `--replace` (with `--yes` in
non-interactive mode).

### Why did a partial download fail with a checksum or size error?

A file that does not match the metadata size or SHA-256 is removed from staging, the marker is
updated, and the command exits nonzero. The rest of the staging tree is retained. Retry the same
command; the bad file is fetched again. Persistent mismatches usually mean a proxy, mirror, or
storage layer is modifying content.

## Checksums and verification

### What does `verified: true` mean?

It means every file in the manifest has a SHA-256 and the stored bytes matched it. It does **not**
prove publisher identity unless you obtained the digest through a separate trusted channel. An
import with locally computed hashes is a local integrity baseline, not upstream authenticity.

### Why is `verify` partial?

`partial` means at least one file has `sha256: null`, so only its size could be checked. This happens
when the Hub or a supplied manifest provides no SHA-256. The tool never fills in a locally computed
hash and calls it upstream verification. Re-download from a source that publishes SHA-256 if you need
full checksum coverage.

### What does `--sample N` check?

`--sample N` rehashes a deterministic sample of up to `N` files that have recorded SHA-256 values.
Missing and unexpected files are still reported, and sizes are still compared for every file. The
result is labelled `sample`; a clean sample is not proof that every byte is intact. Use a full
`verify` before sensitive promotion.

### What is `checksum_source`?

It records provenance: `hf_lfs_sha256`, `hf_metadata_sha256`, `supplied_manifest`, `local_import`, or
`none`. Files with `none` always have `sha256: null` and `verified: false`. Do not hand-edit a
manifest to promote a size-only file to verified; it will fail schema validation and undermine the
trust model.

### Why does the manifest hash differ from the registry?

The canonical manifest hash covers the manifest contents. If it differs, the manifest was edited,
truncated, or replaced outside this tool. `verify` reports a `manifest_hash` problem and fails.
Recover by re-importing with a trusted manifest or by redownloading; do not patch the registry.

## Leases, prune, and remove

### How do leases protect a model?

`model-cache mark-in-use MODEL --owner runtime-a` records a lease. Prune skips any model with an
active lease, and `remove` refuses unless `--force` is supplied. Leases can be refreshed with
`mark-in-use` and removed with `release`.

### What happens when a lease goes stale?

A lease is active while its heartbeat is within `lease_ttl_seconds` (default 86 400 seconds). After
that it is stale but still protective. This fail-safe behaviour prevents a crashed runtime or clock
skew from making a live model prunable. An operator must opt in with
`prune --expire-leases --yes`.

### Is `prune` safe to try first?

Yes. `prune` defaults to a dry run and reports candidates, blocked models, and reasons. Actual
deletion requires `--yes`, re-checks leases under the model lock, and renames the directory into
`.trash` before deleting it. Review the dry run, especially on shared hosts.

### Why can't `remove` delete a leased model?

Because a deployment may still be reading the files. Stop the runtime, `release` the lease, then
remove. `remove --force` exists for emergency recovery and prints an explicit warning. It does not
make a running process safe.

### Can prune see models it did not download?

Yes, `storage` reports registered models and untracked directories under the cache root. Prune only
deletes registered models that meet the age and lease rules, so manually copied directories are not
silently removed.

## S3 distribution

### Does S3 distribution need `boto3`?

Yes. Install the optional extra with `uv pip install -e '.[s3]'` or `pip install 'model-artifact-manager[s3]'`.
The core install and all offline commands work without it.

### Where do S3 credentials come from?

The standard boto3 environment, shared profile, or instance-role chain. `S3_ACCESS_KEY_ID`,
`S3_SECRET_ACCESS_KEY`, and `S3_SESSION_TOKEN` are accepted aliases, as are the standard `AWS_*`
names. Configuration YAML stores only endpoint, bucket, prefix, region, and profile; secrets are
never accepted there and are not written to the registry.

### How does S3 distribution decide to skip an object?

It compares HEAD metadata (key, size, and recorded SHA-256) with the local manifest. If metadata
matches, the object is skipped; mismatches are repaired by re-uploading. The manifest is written
last so consumers never observe a complete manifest over incomplete objects. Object bodies are not
rehashed, and multipart ETags are never treated as SHA-256.

### Why are old S3 keys left behind after a replacement?

Replacement uploads the new file set and manifest but does not delete keys that are no longer
listed. This is deliberate: remote deletion is destructive and can race with consumers. Apply a
bucket lifecycle policy or delete stale prefixes deliberately after verifying the new manifest.

## Air-gapped imports and manifests

### How do I move a verified model to an isolated network?

On the connected host:

```bash
model-cache export-manifest publisher/model --revision v1.0 --output /media/usb/pai-manifest.json
```

Transport the model directory and manifest through an approved channel. On the isolated host:

```bash
model-cache import \
  --source /media/usb/model \
  --model-id publisher/model \
  --revision v1.0 \
  --manifest /media/usb/pai-manifest.json \
  --verify-checksums
model-cache verify publisher/model --revision v1.0
```

Verify the manifest's own digest out of band. A manifest carried beside the payload does not prove
authenticity by itself.

### What exactly does import check against a supplied manifest?

The manifest schema, `model_id`, `revision`, the exact file set (no missing or extra files), every
size, and every recorded SHA-256. Files with `sha256: null` are size-checked and remain unverified.
Any mismatch aborts before staging, leaving the target and registry unchanged. `--manifest` and
`--verify-checksums` must be used together.

### Can import extract a tar or zip?

No. Archive extraction adds path-traversal and decompression-bomb risk. Extract with a trusted tool,
validate the result, then import the directory.

### Why are import hashes labelled `local_import`?

Import computes SHA-256 for files that lack a supplied hash, creating a baseline for future
verification. Because the hash was computed on the import host, not by the publisher, it is recorded
as `local_import` rather than an upstream checksum.

### Can I import with `--move` from a read-only mount?

Copy first, then import from the writable copy, or import without `--move`. With `--move`, the source
is removed only after promotion and registration succeed. If removal fails, the model is imported and
the result records `move_error` instead of pretending the source was deleted.

## Storage and configuration

### Why did a download fail before transferring?

Quota and free-space reserve are checked before staging and again during the transfer. The default
reserve is 1 GiB. Raise `quota_bytes`, release or prune old models, choose another cache directory,
or lower the reserve after checking the host.

### Is the SQLite registry safe for multiple hosts?

No. It is a local registry with WAL, transactions, and advisory file locks. Multiple processes on
one host are supported; multiple hosts sharing a database file are not. Distribute to remote hosts
with the local or S3 destination adapters instead.

### Where are the defaults?

State and cache live under `~/.local/share/pai/model-cache` unless configured. Precedence is CLI flag,
then environment variable, then YAML, then built-in default. Run `model-cache config show` to see the
resolved values without secrets.
