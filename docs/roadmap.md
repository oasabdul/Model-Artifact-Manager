# Roadmap

This roadmap lists improvements that fit the project's constraints: offline-default tests, explicit
checksum provenance, traversal safety, atomic state changes, and gated destructive operations. It is
intent, not a schedule or a compatibility promise. Order within each section is the intended order.

## Near term

### Verification and integrity

- Add an optional, content-addressed verification cache so repeated full checks do not rehash
  unchanged files. It must not weaken the current rule that `verified: true` requires a matching
  SHA-256; the cache would store observed stat metadata plus the verified digest.
- Report verification progress for very large model trees. The current `verify` is silent until it
  finishes; a stderr progress line or JSON event would make timeouts easier to diagnose.
- Add a regression test for verification when the registered directory is replaced by a symlink or
  moved outside the cache root, covering the remaining unsafe-path branches.
- Document and test sampled verification for manifests that mix verified and size-only files, where
  `checked_files` and `size_only_files` are easy to misread.

### Distribution

- Add an opt-in destination cleanup command for S3 that deletes keys absent from the current
  manifest. It must require a dry run, a confirmation flag, and a lease/verification precondition;
  today stale keys are intentionally left in place.
- Compare S3 object checksums from metadata only, and refuse to claim body verification. Add tests
  for multipart ETags and missing metadata so the limitation stays visible.
- Add a local destination "verify after copy" option that rehashes the copied tree before the
  destination manifest is written. The current local adapter compares sizes and hashes during the
  copy loop, but a final independent pass would catch media or filesystem faults.

### Air-gapped workflows

- Add an `export-bundle` command that writes the model directory plus manifest and a transport
  digest file, without archive extraction. Import remains directory-based.
- Make manifest export include an explicit provenance summary for operators: source, checksum
  sources present, partial-selection status, and unresolved warnings.

### Operations

- Add a machine-readable `doctor` command that checks cache/state permissions, free space, registry
  schema version, stale locks, incomplete staging directories, and lease age.
- Provide a documented retention recipe for usage rows. Usage is append-only today; a bounded
  history policy needs an explicit command rather than silent deletion.
- Improve prune reporting with per-candidate estimated reclaimable bytes and a total, so operators
  can decide before `--yes`.

### CLI and documentation

- Add a `--quiet` mode for scripts that need only the final result and exit status.
- Publish JSON output schemas as documented fixtures and test them, so integrations can detect
  breaking changes. Today the output is stable in practice but not schema-tested.
- Add a short runbook for common incidents: checksum mismatch after a mirror change, registry hash
  drift, stale staging after a crash, and S3 credential failures.

## Later

- OCI/ORAS distribution with digest verification. This needs a real client or a carefully reviewed
  protocol implementation and must not replace checksum provenance with registry tags.
- Signature verification (for example Sigstore or a detached minisign signature) as an optional layer
  above SHA-256. It must remain opt-in and clearly separate publisher identity from content integrity.
- Multi-host lease coordination using an external database or object-store lock. SQLite and advisory
  file locks are local-only; a distributed design needs fencing tokens, not just heartbeats.
- Pluggable retention policies per model or destination, still with dry-run and explicit execution.
- Parallel hashing with bounded workers for verification and import. Any concurrency must preserve
  deterministic manifest ordering and avoid unbounded file descriptors.

## Not planned

- Archive extraction during import. It adds traversal and decompression risk; use a trusted extractor.
- Silent overwrite of an existing revision. Replacement stays explicit through `--replace`.
- Storing Hugging Face or S3 secrets in YAML, the registry, manifests, or command history.
- Treating an import-computed hash as upstream publisher verification.
- Using S3 multipart ETags or Hugging Face git blob SHA-1 values as SHA-256.
- A custom HTTP downloader where `huggingface_hub` already owns transfer, resume, and LFS handling.

## How to influence the order

Open a feature request with the operational problem, the affected workflow, and the safety impact.
Changes that preserve the invariants in [CONTRIBUTING.md](../CONTRIBUTING.md) and can be tested
offline are easiest to accept. See the [FAQ](faq.md) for current behaviour and limitations.
