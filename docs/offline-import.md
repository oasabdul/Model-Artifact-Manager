# Offline import

`model-cache import` registers a model directory that was transported by USB, an internal file
share, or another air-gapped channel. It requires no network and never extracts archives.

## Source validation

The source path is expanded and resolved. It is rejected when:

- it does not exist or is not a directory (archive files are not extracted);
- it is a symlink;
- it is a filesystem root or the current user's home directory;
- it contains symlinked files or directories;
- after excluding reserved root entries, it contains no regular files;
- it does not look like a model directory (no `config.json` and no known weight suffix such as
  `.safetensors`, `.bin`, `.gguf`, `.onnx`, `.pt`, `.pth`).

Reserved root entries excluded from the import are `.cache`, `.incomplete`, and
`pai-manifest.json`. A supplied manifest path located inside the source is excluded from the file
set after it is read.

## Import without a supplied manifest

1. Validate the source and target. The target must not overlap the source.
2. Acquire the per-model lock.
3. Walk every regular file and compute a streaming SHA-256.
4. Build an import manifest with `checksum_source: local_import` and `verified: true`, plus warnings
   for pickle-style weights or Python files.
5. Check quota/free-space using the total source size.
6. Copy into a unique staging directory, hashing while writing and comparing against the scan. A
   source change during import aborts and removes staging.
7. Write `pai-manifest.json` atomically.
8. Promote staging to the deterministic cache path, backing up an existing target only with
   `--replace`.
9. Register the model and files, record usage, then remove the source if `--move`.

The resulting `verified: true` describes **local hashing consistency**. There is no upstream
signature, so it is not proof of publisher authenticity. This distinction is also in the manifest
hash and documentation.

## Import with a supplied manifest

```bash
model-cache import \
  --source /media/usb/model \
  --model-id publisher/model \
  --revision v1.0 \
  --manifest /media/usb/pai-manifest.json \
  --verify-checksums
```

Rules:

- `--manifest` requires `--verify-checksums`; neither flag works alone.
- The manifest must pass the full `pai-manifest.json` schema.
- Its `model_id` and `revision` must equal the CLI arguments exactly.
- Every file listed in the manifest must exist at the same relative path in the source.
- Every source file must be listed; extra files are an error.
- Sizes must match.
- Files with a manifest SHA-256 must hash to exactly that value.
- Files with `sha256: null` are size-checked and recorded as `null` / `verified: false`.
- License metadata comes from the supplied manifest unless `--license` is given.
- The imported manifest is rewritten as a new `source: import` manifest with a new `created_at`;
  file hashes and license provenance are preserved. The supplied manifest file is not copied unless
  it is an ordinary source file listed in itself (which is invalid due to strict file-set rules).

Any mismatch aborts before staging; the target and registry remain unchanged. This makes the
command suitable for air-gapped verification of a known-good manifest.

## Duplicate and replacement behaviour

- Importing identical content to an existing registered target returns `already_present`; it does
  not recopy. If the target exists with matching content but is unregistered, it is registered.
- Different content in the target requires `--replace`. A backup is used during promotion.
- Adding `--replace` does not bypass `--move` confirmation.

## Move semantics

`--move`:

1. copies and verifies as usual;
2. promotes and registers the copy;
3. deletes the entire source tree only after success;
4. reports `source_removed: true`, or a `move_error` warning if deletion fails.

It requires an interactive confirmation or `--yes` in non-interactive/JSON mode. Moving a source
that resolves inside the cache is refused. `--move` is a copy-then-delete operation, not a rename, so
it works across filesystems and leaves the source intact on any pre-promotion failure. It also
requires enough temporary space for two copies.

## Dry-run

`--dry-run` performs validation, hashing, manifest verification when supplied, duplicate analysis,
and capacity checks, but writes no staging/target/registry rows. It reports the target path, file
count, total size, manifest hash that would be written, warnings, and replacement intent.

## Air-gap recipe

On a connected staging host:

```bash
model-cache download publisher/model --revision v1.0
model-cache verify publisher/model --revision v1.0
tar -C /var/lib/pai/models/publisher/model \
  -czf publisher-model-v1.0.tar.gz v1.0 pai-manifest.json
sha256sum publisher-model-v1.0.tar.gz > publisher-model-v1.0.tar.gz.sha256
```

Move the archive and checksum through the approved channel. On the air-gapped host:

```bash
sha256sum -c publisher-model-v1.0.tar.gz.sha256
tar -xzf publisher-model-v1.0.tar.gz -C /media/import
model-cache import \
  --source /media/import/v1.0 \
  --model-id publisher/model \
  --revision v1.0 \
  --manifest /media/import/pai-manifest.json \
  --verify-checksums
```

The tool itself deliberately does not extract archives; extraction is an external, reviewable step.
If a manifest is shipped separately, verify its own transport checksum and review its metadata before
using it as the expected air-gap truth.

To produce that standalone expected manifest without moving the model tree:

```bash
model-cache export-manifest publisher/model --revision v1.0 \
  --output /media/handoff/pai-manifest.json
```

`export-manifest` checks the registry, canonical hash, file set, and sizes before writing, so an
inconsistent cache cannot silently become the air-gap reference. It does not rehash file contents;
run `model-cache verify` first when that assurance is required.

## Warnings and unsafe formats

A warning is recorded when files use pickle-based weights (`.bin`, `.pt`, `.pth`, `.ckpt`,
`.pickle`, `.pkl`, `.h5`, `.joblib`) or the repository contains Python files. Warnings do not block
import. Prefer `safetensors`, inspect custom code, and never enable remote code execution without
review.

## Limitations

- No archive extraction or decompression.
- No signature verification; a SHA-256 manifest authenticates content relative to a hash you trust,
  not the publisher.
- Symlinks are rejected rather than resolved.
- The source must be a contiguous directory tree; multi-part media must be assembled first.
