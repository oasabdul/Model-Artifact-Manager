# Testing

## Commands

```bash
# Required local verification
uv run ruff check .
uv run mypy src
uv run pytest -q

# Demo (offline)
uv run model-cache demo

# Build
uv build
```

`pyproject.toml` sets:

```text
addopts = -m 'not integration and not gpu'
markers = integration, gpu
```

The default suite is fully offline and does not download models, contact the Hub, contact S3, or
pull containers. Integration tests are deselected, not executed.

## Test architecture

| Area | File(s) | What is verified |
|---|---|---|
| Identifier/path safety | `tests/unit/test_paths.py` | model ID/revision validation, encoded paths, traversal, symlink escape, reserved entries |
| Checksums | `test_checksums.py` | streaming SHA-256, mismatch, null means unverified |
| Manifest | `test_manifest.py` | schema invariants, null checksums, atomic write, permissions, hash stability, path/symlink rejection |
| Config | `test_config.py` | interpolation, precedence, strict unknown keys, duplicate destinations, secret-field rejection, rendering |
| Registry | `test_registry.py` | transactions/rollback, cascade, lease lifecycle, usage, destinations, newer-schema refusal, file lock |
| Download | `test_download.py` | success, duplicate skip, force/replace, partial download, resume staging, checksum/size mismatch, quota/reserve, dry-run, null checksums, patterns, unsafe warning, token redaction, progress events |
| Verify | `test_verify.py` | full/sample verification, modified/missing/extra files, manifest hash mismatch, missing tree, symlink rejection, registry update |
| Import | `test_import.py` | offline hashing, supplied manifest, mismatches, extra files, move, replace, symlink/non-model rejection, no network |
| Distribution | `test_distribute.py` | local copy/resume/dry-run/conflict/repair/overlap, S3 upload/skip/dry-run/conflict/failure/HEAD metadata/size-only |
| Prune/remove | `test_prune_remove.py` | lease protection, stale expiry, candidate rules, recheck race, symlink refusal, force warning, storage/unused |
| Storage/capacity | `test_storage_capacity.py` | quota, reserve, in-flight guard, unregistered bytes |
| Security | `test_security.py` | token file modes, symlink token, env token, registered/pattern redaction, key-based data redaction |
| Source adapter | `test_source.py` | LFS/metadata SHA-256 provenance, licence, missing size, traversal, hub pattern filtering, delegated `snapshot_download`, error redaction |
| CLI | `test_cli.py` | version, import/list/inspect/verify/storage, download events/dry-run/duplicate, prune blocked, remove safety, local distribute via config, config validate, JSON redaction, demo, sample verify, move refusal |
| Demo | `test_demo.py` | offline repeatable flow, manifest, distribution, prune candidate |
| Integration | `tests/integration/` | real Hub metadata and S3 list; opt-in and deselected by default |

## Fake Hugging Face source

`tests/support.py::FakeHubSource` implements the `ModelSource` protocol over a local fixture
directory. It can inject:

- a partial first transfer followed by append/resume on retry (`fail_after_bytes`);
- one-time same-size corruption (`corrupt_once`);
- missing checksums (`omit_checksums`);
- wrong metadata sizes (`size_override`);
- token-bearing failures (`token_error`);
- recorded token/progress/metadata calls.

The fake proves this package's staging/marker/retry/promotion contract. **Real HTTP range resume is
provided by `huggingface_hub`; it is not exercised by the offline suite.** The source delegation test
monkeypatches `snapshot_download` to verify repository, revision, staging path, patterns, workers,
token, and progress class without network. The live metadata test is marked `integration` and
deselected. This is the honest tested boundary: network resume cannot be fully exercised without
network access.

## Fake S3 client

`FakeS3Client` implements exactly the protocol used by the distributor:

```python
head_object(Bucket=..., Key=...) -> mapping
upload_file(Filename=..., Bucket=..., Key=..., ExtraArgs=...) -> None
```

It records HEAD/upload calls, stores bodies and metadata, can pre-seed conflicting objects, and can
fail a key. Tests cover skip, upload, HEAD verification, dry-run, conflicts, manifest-last ordering,
failure leaving no manifest, and size-only metadata. Real multipart upload and real HEAD responses
are not exercised offline; `upload_file` is the boto3 production path.

## CLI tests

`typer.testing.CliRunner` invokes the real application and entry semantics. Tests parse JSON from
stdout, verify exit codes and stderr errors, pass temporary cache/state/config paths, and inject a
fake Hub through the service module. No shell commands or network are used.

## Writing tests

- Put offline tests in `tests/unit`; mark external tests `@pytest.mark.integration`.
- Use `tmp_path`; never write to the developer's home or a real cache.
- Use `settings_factory`, `fixture_model`, `fake_source`, `fake_s3`, and `manager_factory`.
- Do not commit real model weights. Fixture content is synthetic bytes in `tests/support.py`.
- Assert safety invariants, not implementation details where possible.
- Do not add a test that silently reaches the network when run by default.
- If a test needs a real service, gate it on both the marker and an explicit environment variable,
  and document required variables.

## Optional integration tests

Hugging Face metadata only:

```bash
PAI_RUN_HF_INTEGRATION=1 uv run pytest -q -m integration tests/integration/test_huggingface_live.py
```

Real S3 bucket listing:

```bash
PAI_RUN_S3_INTEGRATION=1 S3_BUCKET=... S3_ENDPOINT=... \
  uv run pytest -q -m integration tests/integration/test_s3_live.py
```

These are not part of the default verification and must never run in CI without explicitly
provisioned, disposable credentials and network policy.

## CI

CI installs `.[dev]`, runs Ruff, mypy, the offline pytest suite, the demo on one Python version, and
builds the package. It does not download models or images.
