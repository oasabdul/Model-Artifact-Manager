# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and this project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- `model-cache export-manifest MODEL [--revision REV] [--output FILE] [--json]` writes a validated
  canonical `pai-manifest.json` to stdout or an atomically created owner-only file for air-gapped
  verification and handoff. It refuses unregistered models, missing cache paths, identity or
  manifest-hash mismatches, unexpected or missing files, and size drift.

### Changed

- Clarify `download --max-workers` and `verify --sample` help, and explain that partial verification
  means source checksums are missing rather than that a manifest was incomplete.

### Tests

- Cover supplied-manifest identity and revision mismatches during offline import, asserting that the
  target and registry remain unchanged.

## [0.1.0] - 2026-11-28

### Added

- `model-cache` CLI (Typer) with `download`, `list`, `inspect`, `verify`, `distribute`, `storage`,
  `prune`, `import`, `remove`, `mark-in-use`, `release`, `demo`, `version`, and
  `config validate|show`.
- Official `huggingface_hub` download adapter with revision/pattern/worker/token support.
- Deterministic revision-encoded cache layout and path-traversal/symlink rejection.
- Resumable staging with `.incomplete` markers, checksum verification, and atomic promotion.
- SQLite registry (WAL, transactions, foreign keys, owner-only mode) for models, files, leases,
  usage, and destinations.
- Strict schema-version-1 `pai-manifest.json` with explicit nullable checksums and canonical hashes.
- Full and sampled verification with nonzero exit on missing/modified/extra files.
- Quota and free-space-reserve checks before and during download, storage accounting, unused model
  reporting.
- Lease lifecycle with multiple owners, heartbeat, staleness TTL, and fail-safe protection.
- Prune dry-run with reasons, explicit `--yes`, lease re-check under lock, stale-lease expiry opt-in,
  and atomic trash-rename deletion.
- `remove` with `--yes`, active-lease protection, and explicit `--force` warning.
- Local distribution with hash-checked resume, dry-run, conflict protection, and atomic manifest.
- S3/MinIO distribution via optional `boto3`, `upload_file`, HEAD metadata skip/repair, manifest
  last, and secret-free destination records.
- Offline import with hashing, optional supplied-manifest verification, copy/move, and strict
  file-set checks.
- Token redaction for Hub/S3/authorization patterns; owner-only token files; no `--token` flag.
- Offline repeatable demo, unit tests with local fake Hub/S3 doubles, opt-in integration tests.
- CI matrix for Python 3.11/3.12/3.13, Ruff, mypy, pytest, demo, and package build.
- Apache-2.0 licence, complete documentation, examples, Makefile, and environment template.

### Security

- Manifests, registry, WAL, lock files, and token files are owner-only where practical.
- No credentials are accepted in YAML or stored in the registry.
- Symlinks are rejected in model trees and import sources.
- Active-lease deletion requires explicit force; prune never deletes active leases.
- Checksum verification is never claimed when the upstream source provides no SHA-256.

### Known limitations

- Real HTTP range resume is delegated to `huggingface_hub`; offline tests simulate resume at the
  staging/source boundary and document that boundary.
- Duplicate download detection trusts the recorded manifest hash and current file sizes; run
  `verify` to rehash. Pattern selection is part of duplicate detection; a subset is marked
  `complete: false`.
- S3 skip/repair trusts HEAD metadata, not object bodies; multipart ETags are not treated as
  SHA-256.
- S3 replacement leaves stale keys for files no longer in the manifest.
- Replacement uses multiple same-filesystem renames or remote object uploads; a crash between
  steps can leave a recoverable old copy in `.trash` or a partial destination tree.
- No OCI/ORAS adapter, archive extraction, signature verification, or remote S3 lease support.
- Symlinks are rejected entirely rather than resolved.
- Lease locks are advisory and local; SQLite is not a multi-host database.
- Stale leases remain protective until explicitly expired.

[Unreleased]: https://github.com/oasabdul/Model-Artifact-Manager/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/oasabdul/Model-Artifact-Manager/releases/tag/v0.1.0
