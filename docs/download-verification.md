# Download and verification

## Hugging Face integration

Downloads use the official `huggingface_hub` library, never a custom HTTP client:

- `HfApi.model_info(repo_id, revision=..., files_metadata=True)` supplies file names, sizes, LFS
  SHA-256 values, and model-card licence metadata.
- `filter_repo_objects` applies `--allow-pattern`/`--ignore-pattern` with the Hub's semantics.
- `snapshot_download(repo_id, revision=..., local_dir=<staging>, max_workers=..., token=...)`
  performs the transfer. The library owns HTTP range requests, chunk resume, LFS handling, and
  Xet metadata.
- A custom `tqdm` subclass reports file-count progress and calls a throttled capacity guard.

No `huggingface-cli` subprocess is used and no models are downloaded during tests.

## Deterministic target and staging

```text
<cache>/<publisher>/<model>/<percent-encoded-revision>/
<cache>/<publisher>/<model>/.<percent-encoded-revision>.staging/
```

`..`, absolute paths, backslashes, control characters, and escaping symlinks are rejected. The
encoded revision contains no slash. A target outside the cache root is impossible through the
public API.

## Failure and resume

1. Before staging, the tool checks quota and free-space reserve.
2. It creates the staging directory and atomically writes `.incomplete`:
   ```json
   {
     "schema_version": "1",
     "model_id": "publisher/model",
     "revision": "main",
     "started_at": "2026-11-28T10:00:00Z",
     "updated_at": "2026-11-28T10:01:12Z",
     "attempts": 1,
     "last_error": "simulated partial transfer",
     "target_path": "/var/lib/pai/models/publisher/model/main"
   }
   ```
3. `snapshot_download` writes into staging. On interrupt it raises; the marker is updated with the
   redacted error and the staging tree is left in place.
4. The final target and registry are untouched; no manifest is written to the target.
5. A retry reuses the same staging directory. The official library resumes per-file HTTP state; our
   tests simulate resume at the source boundary (see [testing.md](testing.md)).
6. On success, every expected file is size-checked and checksum-checked where a source SHA-256
   exists. Unexpected files left in staging by an earlier partial attempt are removed before the
   manifest is built. A size or checksum mismatch removes the bad file, keeps staging, updates the
   marker, and raises. The next attempt can re-fetch it.
7. Only after verification is `pai-manifest.json` atomically written, `.cache` removed, and staging
   renamed to the target. The registry is updated in a transaction; the `.incomplete` marker
   travels with the directory and is removed after registration. A failure rolls the directory
   renames back and leaves the marker for retry.

**HTTP resume is provided by `huggingface_hub`, not reimplemented here.** The deterministic staging
and retry contract is ours. The default test suite exercises the staging/marker/retry contract with
a fake source because tests must not use the network.

## Checksum provenance

Each file records exactly one of:

| `checksum_source` | Meaning | `verified` |
|---|---|---|
| `hf_lfs_sha256` | SHA-256 from Hub LFS metadata | true after match |
| `hf_metadata_sha256` | SHA-256 supplied by non-LFS file metadata | true after match |
| `supplied_manifest` | SHA-256 from an operator-supplied air-gap manifest | true after match |
| `local_import` | SHA-256 computed locally during import | true (local baseline) |
| `none` | No source checksum | false, `sha256: null` |

Hugging Face git blob IDs are SHA-1 hashes and are not used as SHA-256. When no SHA-256 is available:

- the manifest records `"sha256": null`;
- the file is validated by size;
- the manifest is `verified: false`;
- `verify` reports `size_only` and the overall result is `partial`;
- distribution reports `verified: false` and marks S3 metadata `pai-verified: false`.

The tool never fills in a computed hash and calls it upstream verification. Import deliberately
computes local hashes because it is the trust boundary; those are documented as a local integrity
baseline.

## Duplicate avoidance

Before any network metadata call, `download` checks:

- a registry row exists for the model/revision;
- its path equals the deterministic target;
- the manifest parses and its identity matches;
- the canonical manifest hash equals the registry hash;
- the on-disk regular-file set equals the manifest file set;
- every on-disk file size matches.

If all hold, the result is `already_present` and no transfer occurs. This avoids a full rehash on
every invocation; it trusts the manifest that was produced by verified download or import. Run
`model-cache verify` to rehash content, and use `--force --replace --yes` to override and redownload.
In large deployments, schedule verification independently.

## Download options

```bash
model-cache download publisher/model \
  --revision v1.0 \
  --allow-pattern '*.json' \
  --allow-pattern '*.safetensors' \
  --ignore-pattern '*.bin' \
  --max-workers 8 \
  --token-file /etc/pai/hf-token
```

- Revision defaults to `main`. Branches/tags are treated as the snapshot seen at download time; use
  commit hashes for immutable pins. A changed branch is not silently overwritten: the existing
  revision is a conflict until `--replace`.
- `--force` bypasses duplicate skip. If a target directory exists, `--replace` (and confirmation or
  `--yes`) is also required.
- Pattern-limited downloads are marked `complete: false` in the manifest. Duplicate detection
  includes the requested allow/ignore selection, so a different selection is a conflict requiring
  `--replace` rather than an incomplete snapshot being reported as complete.
- `--dry-run` fetches metadata and prints files, sizes, checksum availability, target/staging path,
  resume state, and capacity errors without writing.
- Private token files must be owner-only and are never echoed.

## Verification output

Human example:

```text
publisher/model@main: ok (full)
files: 12; hashed: 12; verified: 12; size-only: 0; missing: 0
```

Problem kinds:

- `missing_model` — registry path missing;
- `manifest` / `manifest_hash` — invalid manifest or registry mismatch;
- `unsafe_path` / `unsafe_tree` — path or symlink violation;
- `missing` / `unexpected` — file-set mismatch;
- `size` — size mismatch;
- `checksum` — SHA-256 mismatch;
- `unreadable` — I/O error.

`--sample N` chooses deterministically (seeded) from files with checksums. A sample result is
labelled and cannot claim full verification. Sizes of all files are still checked, and missing/extra
files are still detected. Results also expose `complete`; a pattern-limited snapshot can pass
verification for its selected files without representing the full repository.

## Capacity

Preflight:

```text
actual cache usage + remaining transfer  <= quota
free disk - remaining transfer           >= reserve
```

During a real Hub download, progress updates invoke a capacity guard at most every two seconds. It
raises when the cache exceeds quota or free disk drops below the reserve. Because the library
cannot cancel an in-flight chunk instantly, the preflight check is authoritative and the guard is
best-effort. A final capacity check runs after hashing and before manifest promotion, so a breached
quota/reserve cannot leave a newly registered model. Imports and local distribution also check free
space before writing.
