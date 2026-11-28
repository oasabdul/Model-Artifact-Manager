# Development

## Setup

```bash
cd private-ai-infra/model-artifact-manager
uv venv
uv pip install -e '.[dev]'
uv run model-cache version
```

`uv venv` selects Python 3.11+ (the project requires `>=3.11`). CI tests 3.11, 3.12, and 3.13.

## Make targets

```bash
make install    # uv venv && uv pip install -e '.[dev]'
make lint       # ruff check .
make format     # ruff check --fix .
make typecheck  # mypy src
make test       # pytest -q (offline units; integration deselected)
make config-validate  # validate examples/config.yaml
make demo       # model-cache demo
make build      # uv build
make check      # lint + typecheck + test
make clean      # remove caches/build artifacts
```

## Layout

```text
src/model_artifact_manager/
  cli.py           Typer commands and output
  config.py        strict YAML/Pydantic settings
  paths.py         identifier/path safety
  locks.py         advisory lock wrappers
  fsops.py         atomic promotion/deletion helpers
  manifest.py      manifest schema/hash/atomic I/O
  checksums.py     streaming hashes
  registry.py      SQLite registry
  source.py        official huggingface_hub adapter
  download.py      download transaction
  verify.py        verification
  storage.py       quota/accounting
  distribute.py    local/S3 distribution
  importer.py      offline import
  service.py       leases/prune/remove/facade
  demo.py          offline demo
  redact.py        secret redaction
  tokens.py        token file handling
tests/
  unit/            offline tests with local fakes
  integration/     opt-in real Hub/S3 tests, deselected by default
```

## Code conventions

- Python 3.11 syntax; `from __future__ import annotations`.
- Ruff line length 100, import sorting, pyupgrade, bugbear, simplify, Ruff-specific rules.
- Mypy runs over `src` with typed function definitions; tests are not type-checked.
- No custom HTTP downloader. Hugging Face transfers must remain in `source.py` via
  `huggingface_hub`.
- Secrets never enter config models, registry rows, manifests, logs, examples, or tests.
- Checksum provenance must remain explicit. Do not set `verified=True` without a matching SHA-256.
- Destructive operations need `--yes`, dry-run support, safety re-checks, and atomic renames.
- Add tests for new path inputs, failure paths, and safety invariants.
- Default tests must not use the network or download real models.

## Adding a source adapter

Implement the `ModelSource` protocol from `source.py`:

```python
class ModelSource(Protocol):
    name: str
    def metadata(model_id, revision, *, token=None) -> RemoteModel: ...
    def download(model_id, revision, local_dir, *, allow_patterns=None,
                 ignore_patterns=None, max_workers=8, token=None,
                 progress=None, guard=None) -> Path: ...
```

Rules:

- metadata must declare a real size and either a real SHA-256 with provenance or `None`;
- download must populate the provided staging directory and may resume;
- never implement a bespoke HTTP stack where an official client exists;
- register tokens with `register_secret`.

Add tests with a local fake; never network in unit tests.

## Adding a destination

1. Add a strict Pydantic destination model in `config.py`, add it to the discriminated union, and
   extend `render_destination` without credentials.
2. Add an adapter in `distribute.py` and select it in `distribute_model`.
3. Use HEAD/stat-style checks to skip identical objects; write the manifest last.
4. Redact errors, support a client injection seam for tests, and document remote limitations.
5. Add local fake tests and an opt-in integration test.

OCI is intentionally absent in `0.1.0`.

## Registry migrations

- Bump `SCHEMA_VERSION` and add an ordered migration.
- Never silently reinterpret a newer schema; the current code refuses it.
- Test upgrade from a fixture database in `tests/unit`.
- Preserve usage history unless a documented retention policy says otherwise.

## Release process

1. Update `VERSION` and `pyproject.toml` version (must match), and `CHANGELOG.md`.
2. Run `make check`, `uv run model-cache demo`, and `uv build`.
3. Commit; tag `v0.1.0` when releasing.
4. A remote is not created or pushed by this repository's automation; the collection owner does
   that explicitly.

The package version is exposed by `model_artifact_manager.__version__`, the `VERSION` file, the
package metadata, and `model-cache version`.

## CI

`.github/workflows/ci.yml` runs on Python 3.11/3.12/3.13:

- install with `uv` using the committed `uv.lock`;
- `ruff check .`;
- `mypy src`;
- `pytest -q` (integration deselected);
- demo on one matrix entry;
- `uv build` and upload artifacts.

No test or CI job downloads a model.

## Commit hygiene

- Keep changes scoped; do not touch sibling repositories.
- Include tests and documentation for behaviour changes.
- Do not commit generated caches, `.venv`, SQLite databases, or secrets.
- Use conventional, descriptive commit messages.
