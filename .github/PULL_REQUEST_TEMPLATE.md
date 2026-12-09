## Summary

<!-- What problem does this change solve, and what is the user-visible behaviour? -->

## Type of change

- [ ] Bug fix
- [ ] New feature
- [ ] Refactor or internal cleanup
- [ ] Documentation, examples, or packaging
- [ ] CI, tooling, or tests only

## Safety checklist

- [ ] Checksum claims remain honest: `verified: true` only with a matching SHA-256, otherwise
      `sha256: null`, `verified: false`, and explicit size-only messaging.
- [ ] Paths, revisions, manifest entries, destinations, and symlinks remain validated and bracketed
      under their configured roots.
- [ ] Manifests, promotion, deletion, and registry writes remain atomic or transactional.
- [ ] Destructive operations still require `--yes`; active leases are still protected unless
      `remove --force` is explicit.
- [ ] No credentials, tokens, private model data, SQLite databases, or generated caches are included.
- [ ] Default tests make no network calls and do not download real models.

## Testing

<!-- List the commands run and their results. -->

```text
uv run ruff check .
uv run mypy src
uv run pytest -q
```

## Documentation and changelog

- [ ] User-visible changes are documented (README or `docs/`).
- [ ] Code and test changes include a `CHANGELOG.md` entry under `[Unreleased]`.
- [ ] Known limitations or follow-up work are described below.

## Notes for reviewers

<!-- Anything risky, intentionally deferred, or worth a closer look. -->
