# Contributing

Thanks for improving `model-artifact-manager`. The project is a real CLI/library: changes must keep
the offline test suite meaningful, checksum claims honest, and destructive operations safe.

By participating, you agree to follow the [Code of Conduct](CODE_OF_CONDUCT.md). Report unacceptable
behavior privately via GitHub at [@oasabdul](https://github.com/oasabdul).

## Development setup

```bash
cd model-artifact-manager
uv venv
uv pip install -e '.[dev]'
uv run model-cache demo
```

## Optional pre-commit hooks

The repository ships a `.pre-commit-config.yaml` with Ruff lint fixes and Ruff formatting for staged
Python files. `pre-commit` is not a project dependency; install it into the development environment
if you want the hooks:

```bash
uv pip install pre-commit
uv run pre-commit install
uv run pre-commit run --all-files
```

Hooks are a convenience, not a substitute for the required checks below. Ruff formatting may rewrite
staged files, so review the result before committing. CI does not run `pre-commit`.

## Required checks

```bash
uv run ruff check .
uv run mypy src
uv run pytest -q
uv run model-cache demo
uv build
```

or:

```bash
make check
make demo
make build
```

Every check must pass. Tests must not use the network, download models, pull containers, or contact
a real S3 endpoint.

## What to include

- A focused code change with tests for success and failure paths.
- Documentation updates for user-visible behaviour, configuration, or limitations.
- A CHANGELOG entry under `[Unreleased]`.
- No credentials, real tokens, model weights, SQLite databases, or generated caches.
- No modification of sibling repositories or global Git configuration.

## Safety invariants

Contributions must preserve:

1. **Nonexistent checksum means no verification claim.** A `verified: true` file requires a matching
   SHA-256. Size-only files use `sha256: null`, `verified: false`, and explicit UI/docs.
2. **Traversal and symlink rejection.** Model IDs, revisions, manifest paths, destination paths, and
   import sources are validated and bracketed under configured roots.
3. **Atomicity.** Manifests use temp+fsync+replace. Model promotion/deletion uses same-filesystem
   renames. Registry multi-row writes use a transaction. Lock ordering is model lock then registry
   lock.
4. **Destructive gating.** Actual prune/remove need `--yes`; active leases block unless
   `remove --force` with a warning; overwrite needs `--replace` and confirmation.
5. **Secret hygiene.** No `--token` flag; only `HF_TOKEN`/owner-only token file; no S3 secrets in
   YAML/registry; redact errors, logs, and markers.
6. **Offline default tests.** Use the local fake Hub/S3 doubles. Real service tests require both an
   `integration` marker and an explicit opt-in environment variable.

## Style

- Python 3.11+; Ruff (line length 100) and mypy must pass.
- Prefer small, explicit functions over clever abstractions.
- Keep CLI output scriptable: stdout results, stderr diagnostics, `--json` errors on stderr.
- Error messages must be actionable and redact secrets.
- Do not claim upstream verification from locally computed import hashes; document the trust
  boundary.
- New dependencies need a justification, license check, and lock update. The optional S3 extra must
  stay optional.

## Tests

```bash
uv run pytest -q tests/unit/test_download.py
uv pip install pytest-xdist  # optional local convenience, not a project dependency
```

Use `tmp_path`, not a real cache. The fixtures in `tests/conftest.py` provide a synthetic model,
settings, a fake Hub, and a fake S3 client. Add new fake behaviours to `tests/support.py` rather than
adding network mocking frameworks.

See [docs/testing.md](docs/testing.md) and [docs/development.md](docs/development.md).

## Pull requests

1. Describe the problem, user impact, and safety implications.
2. List commands run and results.
3. Note known limitations or follow-up work.
4. Keep the diff focused; do not reformat unrelated files.
5. By submitting, you agree your contribution is licensed under Apache-2.0.

## Release checklist (maintainers)

- `VERSION` == `pyproject.toml` version == `model_artifact_manager.__version__`.
- Update `CHANGELOG.md` from `[Unreleased]` to the new version/date.
- Run the full checks and demo.
- `uv build`.
- Commit and tag `vX.Y.Z`; do not create or push a remote without explicit authorization.
