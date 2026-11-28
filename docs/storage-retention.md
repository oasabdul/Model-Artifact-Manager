# Storage, quota, and retention

## Accounting model

`storage` intentionally distinguishes measured disk bytes from registered metadata:

| Measure | Source |
|---|---|
| actual cache usage | recursive regular-file sizes under `cache_dir` (symlinks not followed) |
| registered usage | actual sizes of each registered model directory |
| unregistered/other | actual minus registered (manifests, staging, `.trash`, untracked files) |
| disk free/total | `shutil.disk_usage` on the cache filesystem |
| quota | configured `quota_bytes`; `0`/null means unlimited |
| reserve | configured `free_space_reserve_bytes` |

A model's registry `size_bytes` excludes `pai-manifest.json`; actual directory size may be slightly
larger. The report shows both. Never present the registry sum as measured disk usage.

Staging directories and trash are counted toward quota and actual usage. A failed download can
therefore consume quota until retried or cleaned up with `remove`/manual staging cleanup. There is
no automatic orphan-staging reaper in `0.1.0`; inspect `storage` and prune only verified model
directories. Do not delete a staging directory while a download is running: the per-model lock has
its own permissions but file deletion by an unrelated tool is outside the advisory-lock contract.

## Preflight checks

For download/import/local distribution:

```text
actual cache usage + expected remaining bytes <= quota
disk free - expected remaining bytes >= free-space reserve
```

The actual cache tree is used, not just registry rows. For download, remaining bytes are the
metadata total minus bytes already present in the resumable staging tree (conservative when
Hugging Face `.cache` metadata exists). Replacing a model counts both old and new copies until
promotion, so a replacement can be refused on a full cache even if the final size would fit.

During a real Hub download, a progress-driven guard samples every two seconds and aborts on quota or
reserve breach. This is best-effort; a final check before promotion prevents a completed tree from
being registered if the breach was not caught in flight. See
[download-verification.md](download-verification.md).

## Retention model

A model is a prune candidate only when:

1. it has **no leases at all** (active or stale), unless `--expire-leases` explicitly removes stale
   leases;
2. `last_accessed_at` is older than `--max-age-days` (default 30);
3. it is registered (prune iterates the registry).

Reasons are attached to every dry-run candidate and blocked model. Listing/storage "unused" uses
the same no-lease rule with a 30-day threshold and does not mutate anything.

### What counts as access

- download and import;
- full/sample verification;
- successful distribution;
- `mark-in-use`.

`list`, `inspect`, and storage reporting do not update access. This prevents an operator observing a
model from making it permanently ineligible for retention.

### Leases

`lease_ttl_seconds` (default 86 400) defines staleness by heartbeat age, not lease age. A runtime
should heartbeat before the TTL expires. A stale lease is **fail-safe**: it still blocks prune by
default. `prune --expire-leases` is the only path that expires stale leases; it never expires an
active lease. `remove --force` is the only command that can delete a model with an active lease,
and it prints an explicit warning.

Multiple owners are supported. Releasing one owner leaves the others intact. A runtime that
restarts should reuse its stable owner string. The default owner is `user@hostname` or
`MODEL_CACHE_LEASE_OWNER`.

## Prune workflow

```bash
# 1. Review candidates, blocked reasons, and sizes.
model-cache prune --max-age-days 30 --dry-run

# 2. Optionally expire stale leases for candidates.
model-cache prune --max-age-days 30 --dry-run --expire-leases

# 3. Delete. Re-checks leases and access under locks.
model-cache prune --max-age-days 30 --yes

# 4. If stale leases are deliberately abandoned:
model-cache prune --max-age-days 30 --yes --expire-leases
```

Actual prune requires `--yes`. It selects pre-candidates, then for each:

1. acquires the per-model lock;
2. acquires the registry lock and re-reads the model row;
3. aborts if an active lease appeared;
4. optionally expires only stale leases;
5. aborts if any lease remains or the access time became recent;
6. renames the directory to `<cache>/.trash/<label>-<random>`;
7. deletes the registry row and records usage;
8. removes the trash directory after the transaction.

Registry failures attempt to rename the trash back. A model whose path is already missing is still
unregistered. Symlinked model paths are refused as unsafe. Per-model errors are collected; the CLI
exits `1` if any occurred.

## Remove

`remove` is for an explicit model/revision. It requires `--yes` in all non-dry-run cases. When a
lease exists it refuses unless `--force`; with force it prints:

```text
WARNING: --force overrides active leases for this model
```

The dry-run displays path, size, file count, owners, and whether force would be required. The lease
is re-checked under the registry lock immediately before deletion, closing the race where a lease is
acquired between planning and deletion.

## Trash and atomicity

Same-filesystem rename is the only atomic per-model deletion primitive. `<cache>/.trash` is created
mode `0700`. Trash entries are removed recursively after the registry transaction; if recursive
removal fails, bytes remain as unregistered storage and can be cleaned manually when no operation
is active. Replacement uses two renames (old → trash, staging → target) with exception rollback but
no transactional guarantee across a power loss; after a crash, inspect `.trash` and the staging
directory before deciding how to recover. Distribution's local `--replace` also uses trash to
preserve the old target until the new copy succeeds.

## Capacity planning

- Large models: ensure `free_space_reserve_bytes` is larger than the largest expected model plus
  operational headroom.
- Quota applies to the whole cache, including staging. A model download that was interrupted may
  need cleanup before a different download fits.
- S3 distribution does not consume local cache quota.
- Local distribution checks free space at the destination with the same reserve value. The reserve
  is not a remote S3 policy.
- `storage` scans the cache tree; on very large caches this is I/O-bound but does not hash file
  contents.
