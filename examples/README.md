# Examples

- `config.yaml` — production-shaped cache config with a local peer and S3/MinIO destination.
  Validates without real credentials; S3 credentials must come from boto3's chain.
- `pai-manifest.example.json` — schema-version-1 manifest with all fields, including explicit
  null semantics elsewhere in the docs. Placeholder digests are not real.
- `airgap-import.sh` — dry-run/import/verify sequence for an offline host.
- `lease-wrapper.sh` — verify, lease, run, and release pattern for a runtime deployment.

Try the offline end-to-end flow without these files:

```bash
uv run model-cache demo
```

Validate the example config:

```bash
uv run model-cache config validate --config examples/config.yaml
```

Do not commit real tokens or S3 secrets. The example digests and bucket endpoint are placeholders.
