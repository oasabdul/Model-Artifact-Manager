# Registry and manifest

## SQLite registry

Default path: `<state_dir>/registry.db` (`~/.local/share/pai/model-cache/registry.db` by default).
Override with `--state-dir` or `MODEL_CACHE_STATE_DIR`.

Connection settings:

- WAL journal mode;
- `foreign_keys=ON`;
- `busy_timeout=30000`;
- `synchronous=FULL`;
- transactions for every multi-row mutation;
- file mode `0600` for the database, WAL, and shared-memory files.

### `models`

| Column | Type | Notes |
|---|---|---|
| `model_id` | text | `publisher/model`, part of the primary key |
| `revision` | text | Branch/tag/commit, part of the primary key |
| `source` | text | `huggingface` or `import` |
| `path` | text | Absolute model directory |
| `size_bytes` | integer | Sum of manifest file sizes |
| `file_count` | integer | Manifest file count |
| `license` | text/null | Hub card metadata, supplied manifest, or `--license` |
| `downloaded_at` | text | RFC 3339 UTC |
| `last_verified_at` | text/null | Set only after a fully successful verification |
| `status` | text | `ready` or `missing` |
| `manifest_hash` | text | Canonical manifest SHA-256 |
| `last_accessed_at` | text | Retain/prune and unused reporting |

### `files`

`(model_id, revision, relative_path)` primary key, with `size_bytes`, nullable `sha256`, and
`verified`. Rows cascade when the model is deleted. The manifest remains the source of detailed
checksum provenance; the registry mirrors the essential fields.

### `leases`

`(model_id, revision, owner)` unique. Columns: `acquired_at`, `heartbeat_at`. Multiple processes or
hosts can own separate leases. A lease is *active* while `heartbeat_at >= now - lease_ttl_seconds`;
otherwise it is *stale* but still protective until explicitly expired by prune.

### `destinations`

The name, type (`local`/`s3`), and public configuration JSON. There are no secrets. Rows are written
when a distribution succeeds. S3 rows contain endpoint/bucket/prefix/region/profile only.

### `usage`

Append-only recent activity: `downloaded`, `download_present`, `imported`, `import_present`,
`verified`, `distributed`, `lease_acquired`, `lease_released`, `lease_expired`, `removed`, `pruned`.
Detail is JSON without credentials. Usage rows survive model deletion so audit history remains.

### Schema versioning

`PRAGMA user_version` is `1`. A newer database is refused with an explicit error rather than being
partially interpreted. Schema changes require a migration and a version bump.

## Manifest schema

Every model directory contains `pai-manifest.json`, mode `0600`:

```json
{
  "schema_version": "1",
  "model_id": "Qwen/Qwen2.5-7B-Instruct",
  "revision": "main",
  "source": "huggingface",
  "created_at": "2026-11-28T10:00:00Z",
  "license": "apache-2.0",
  "size_bytes": 3798001234,
  "files": [
    {
      "path": "config.json",
      "size_bytes": 1234,
      "sha256": null,
      "verified": false,
      "checksum_source": "none"
    },
    {
      "path": "model-00001-of-00004.safetensors",
      "size_bytes": 3798000000,
      "sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
      "verified": true,
      "checksum_source": "hf_lfs_sha256"
    }
  ],
  "verified": false,
  "resolved_revision": "0123abc...",
  "complete": true,
  "allow_patterns": null,
  "ignore_patterns": null,
  "warnings": [
    "1 file(s) have no source SHA-256; only sizes can be verified (checksum recorded as null)"
  ]
}
```

`complete` is true when the download represented the full filtered repository (no allow/ignore
patterns), or for imports. A pattern-limited download records `complete: false` plus the patterns.
A later download with a different pattern selection is not treated as a duplicate and requires
`--replace` to avoid silently presenting a subset as a complete snapshot. Verification still covers
exactly the selected files.

Validation is strict:

- `schema_version` must be `"1"`.
- `model_id` exactly two safe components.
- `revision` safe, no `..`, no absolute path.
- `files` non-empty, unique, sorted by path.
- Paths are relative POSIX paths; traversal, absolute paths, drive letters, backslashes, and control
  characters are rejected.
- `size_bytes` must equal the sum of file sizes.
- A file claiming `verified: true` must have a SHA-256.
- A manifest claiming `verified: true` must have every file verified with a checksum.
- A checksum is lowercase 64-character hex.

Unknown fields are rejected. This prevents silent metadata drift.

### Manifest hash

The canonical hash is SHA-256 over the JSON form with:

- sorted object keys;
- compact separators;
- UTF-8 encoding;
- every field present, including `null` checksums and timestamps.

The registry stores this hash. `inspect` and `verify` recompute it and flag mismatches. Reformatting
the file without changing the parsed document does not change the hash; changing any semantic field
does.

### Atomic writes

Manifest writes use a temporary file in the same directory, `fsync`, `os.replace`, and a directory
`fsync`. A crash cannot expose a half-written manifest. The manifest is written inside staging
before promotion, and copied atomically to distribution targets as the final file.

### Exporting a manifest

`model-cache export-manifest MODEL [--revision REV] [--output FILE] [--json]` emits the registered
cache's canonical manifest without copying model files. Before writing anything it checks:

- the model/revision is registered and its recorded directory exists;
- the directory is not a symlink and stays inside the cache root;
- `pai-manifest.json` validates and its identity matches the registry row;
- the canonical manifest hash matches the registry's `manifest_hash`;
- the registry's recorded size and file count match the manifest;
- manifest paths are traversal-safe, all listed files exist, no unexpected files exist, and every
  file size matches.

File output uses the same atomic owner-only write path as other manifests. Stdout export writes the
document alone, so it is safe to redirect. `--json` returns a result object with an embedded
`manifest` instead. This is structural consistency checking, not a full checksum rehash; use
`verify` when file contents must be rehashed.

## Lease semantics

```text
mark-in-use  -> insert or heartbeat
release      -> remove one owner
stale        -> heartbeat older than TTL; still blocks
expire       -> only `prune --expire-leases`, only stale entries
remove --force -> explicit override, warning printed
```

`verify`, successful downloads, imports, distributions, and `mark-in-use` update
`last_accessed_at`. Listing and inspection alone do not.

## Consistency and recovery

- A registry row with a missing directory is reported as `missing` by verify and can be removed with
  `remove --yes`.
- A directory without a registry row is treated as unregistered; download/import will refuse to
  overwrite it unless `--replace`.
- A manifest hash mismatch is a verification failure and blocks distribution.
- An interrupted download leaves staging and a marker; it is not registered.
- SQLite WAL means a crash-safe committed registry; use normal SQLite backup tooling if copying the
  database.
- Do not hand-edit the manifest or registry. Re-import with a trusted manifest if metadata must be
  corrected.
