# Architecture

## Scope

This repository is a CLI and local library. It has no HTTP server. It owns model files, a local
SQLite registry, manifests, leases, and distribution. It does not run inference, implement a model
hub, or act as an HTTP downloader.

## Component map

| Module | Responsibility |
|---|---|
| `cli.py` | Typer commands, JSON/human output, error exit codes, confirmations |
| `config.py` | YAML schema, environment interpolation, precedence, destinations |
| `paths.py` | Model ID/revision validation, deterministic paths, traversal and symlink rejection |
| `locks.py` | Advisory `flock`/`msvcrt` locks; per-model and registry |
| `source.py` | Official `huggingface_hub` metadata and `snapshot_download` adapter |
| `download.py` | Capacity checks, staging, incomplete marker, hash verification, manifest creation, atomic promotion |
| `manifest.py` | Pydantic manifest schema, canonical hash, atomic JSON I/O |
| `registry.py` | SQLite schema, models/files/leases/usage/destinations, transactions |
| `checksums.py` | Streaming SHA-256 and explicit size-only semantics |
| `verify.py` | Full/sampled verification and problem reporting |
| `storage.py` | Disk usage, quota/reserve, capacity guard, storage report |
| `distribute.py` | Local copy/resume and S3 HEAD-based distribution |
| `importer.py` | Offline source validation, hashing, supplied-manifest verification, copy/move |
| `exporter.py` | Registry/cache consistency validation and canonical manifest export |
| `fsops.py` | Same-filesystem staging promotion, rollback, trash rename |
| `service.py` | Lease operations, prune/remove, list/inspect, service facade |
| `redact.py`, `tokens.py` | Secret detection, token file permission checks |
| `demo.py` | Deterministic offline end-to-end demonstration |

## Cache layout

```text
<cache>/
  <publisher>/
    <model>/
      <encoded-revision>/
        pai-manifest.json
        config.json
        model.safetensors
        ...
      .<encoded-revision>.staging/      # only after a failed download
        .incomplete                     # marker, no manifest until success
  .trash/                               # transient atomic-deletion area
  .locks? (locks live under state_dir)
<state>/
  registry.db
  registry.lock
  locks/<sha256(model@revision)>.lock
```

Revisions may contain `/` (for example `refs/pr/12`). The revision path component is
percent-encoded; long encodings are truncated with a hash suffix. `..`, absolute paths, control
characters, and backslashes are rejected before any path is joined. The final path is resolved and
must remain under the cache root.

Reserved root entries inside a model are excluded from manifests and copies:

- `.cache` (Hugging Face local-dir metadata; removed after a successful download)
- `.incomplete` (failure marker)
- `pai-manifest.json` (written last)

## Download transaction

1. Validate model ID/revision and bracket the target path under the cache.
2. Acquire the per-model lock.
3. Check the registry, manifest hash, on-disk file set, and sizes for a duplicate.
4. Fetch Hub metadata (`HfApi.model_info(files_metadata=True)`) and filter patterns with the official
   `filter_repo_objects`.
5. Check quota and free-space reserve.
6. Create deterministic staging and atomically write `.incomplete`.
7. Call `snapshot_download(local_dir=staging, ...)`; the library owns HTTP range/resume state.
8. Verify selected file sizes and available SHA-256 hashes. A mismatched file is removed so a retry
   can re-fetch it.
9. Write `pai-manifest.json` atomically inside staging.
10. Remove Hugging Face `.cache` metadata and fsync.
11. Rename an existing target to `.trash` (only with `--replace`), rename staging into place. The
    `.incomplete` marker moves with it.
12. In one SQLite transaction, upsert the model and replace its file rows; record usage.
13. Remove the marker from the target and delete the old backup. If step 12 fails, roll the
    directory renames back.

The final model path never contains a partial manifest. A failure leaves staging and the marker so
the next attempt can resume at the source/library layer. If a crash happens after promotion but
before registry reconciliation, the marker remains and a subsequent registration/duplicate check
cleans it.

## Registry and locking

SQLite runs in WAL mode with foreign keys and full synchronous commits. All multi-row updates are
inside transactions. The registry file, WAL, and shared-memory files are set to owner-only mode.

Two advisory lock scopes coordinate filesystem and registry state:

1. per-model lock (`state/locks/<sha>.lock`) for download, import, verify, distribute, remove, and
   prune of that model;
2. global registry lock (`state/registry.lock`) for short registry/file-operation critical sections.

The ordering is always model lock → registry lock. Lease acquisition uses only the registry lock, so
it is serialized against deletion's final lease re-check. Locks time out after 30 seconds with an
explicit error. They are advisory; unrelated tools that move files are outside the contract.

## Manifest

`pai-manifest.json` contains one entry per model file. A file has `sha256: null` and
`verified: false` when the source did not provide a SHA-256. The manifest-level `verified` flag can
be true only if every file has a checksum that matched. The manifest hash is the SHA-256 of the
canonical JSON representation (sorted keys, compact separators) and is stored in the registry.

## Verification

Full verification reads the manifest, validates identity and path containment, compares the
on-disk file set, checks every size, and rehashes every recorded SHA-256. Sample verification
rehashes a deterministic sample and labels the scope. Missing, extra, symlinked, size-mismatched,
or hash-mismatched files are problems; the CLI exits nonzero on failure. Files with no source
checksum are counted as size-only and never described as checksum-verified.

## Deletion

`remove` and actual `prune`:

1. acquire the model lock;
2. re-check leases and freshness under the registry lock;
3. rename the model directory to `<cache>/.trash/...` (same filesystem);
4. delete the registry row and record usage;
5. recursively remove the trash entry after the registry transaction.

If the registry update fails, the rename is reversed where possible. A missing model directory is
still removable from the registry.

## Distribution

Local distribution analyzes the target, plans skip/copy per file, copies through a temporary file
while hashing, writes the manifest last, and verifies the final file set. A matching manifest and
identical files resume to a no-op. A conflicting revision requires `--replace`.

S3 distribution uses `upload_file` (multipart where needed), HEAD-based metadata checks, and uploads
the manifest last. It compares user metadata (`pai-sha256`, `pai-manifest-hash`, size) rather than
re-reading object bodies. Additional stale keys from an earlier content revision are not deleted;
see [distribution.md](distribution.md).

## Failure domains

| Failure | Behaviour |
|---|---|
| Hub metadata/auth failure | No staging or registry write; redacted error |
| Interrupted transfer | Staging and `.incomplete` retained; retry resumes |
| Checksum mismatch | Bad file removed; no manifest/promotion; marker records the error |
| Quota/reserve | Refused before staging; during download best-effort abort |
| Registry write failure | Directory promotion rolled back where possible |
| Destination conflict | Refused before writes unless `--replace` |
| Active lease | Prune skips; remove refuses unless `--force` |
| S3 upload failure | Manifest not uploaded; already uploaded objects remain for resume |
| Process crash after S3 files, before manifest | Next run sees no manifest and validates/resumes objects |

## Extensibility

- Add a source by implementing the `ModelSource` protocol in `source.py`; keep checksum provenance
  explicit.
- Add a destination type in `config.py` and an adapter in `distribute.py`; never add credential
  fields.
- OCI distribution is a documented future adapter, not implemented in `0.1.0`.
- Registry schema changes require a migration and a `SCHEMA_VERSION` bump. The current code refuses
  a database newer than version 1.
