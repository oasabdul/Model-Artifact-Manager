# Security Policy

## Supported versions

| Version | Security updates |
|---|---|
| 0.1.x | Yes |

Until a 1.0 release, only the latest `0.1.x` patch is supported.

## Reporting a vulnerability

Do **not** open a public GitHub issue containing:

- a Hugging Face or S3 credential;
- a path-traversal or deletion exploit payload against a real deployment;
- private model metadata or registry contents;
- logs with authorization headers.

Use a private GitHub security advisory on the repository, or contact the maintainer through the
repository's private reporting channel. If no private channel is available, open a minimal issue
asking for a secure contact method without details.

Please include:

- affected version (`model-cache version`);
- operating system and Python version;
- command/configuration (redacted);
- reproduction steps;
- impact, especially: token exposure, path escape, unintended deletion, checksum false claim,
  lease bypass, or quota bypass;
- whether the issue requires local access or can be triggered by untrusted Hub content.

We will acknowledge as soon as practical, investigate, and coordinate disclosure. This project has
no bug bounty.

## Security scope

In scope:

- credential leakage in CLI output, logs, manifests, registry, or errors;
- path traversal or symlink escape from model IDs, revisions, manifests, import sources, or
  destinations;
- false checksum verification claims;
- unsafe overwrite/deletion, lease protection bypass, prune races;
- SQLite or staging corruption caused by normal operation;
- S3 credential handling or metadata confusion;
- denial of service through unbounded paths/sizes where preventable.

Out of scope:

- malicious model code executed later by a model runtime;
- a local administrator/root attacker bypassing filesystem permissions or advisory locks;
- Hugging Face/S3 provider outages or their internal security;
- pickle/safetensors format vulnerabilities themselves;
- attacks requiring a pre-compromised host or stolen valid credentials;
- S3 bucket policy and object immutability beyond this tool's writes.

## Safety limitations

This tool is not a sandbox. It never executes model code, but downstream inference servers may.
Pickle-based weights and custom Python code are flagged with warnings, not neutralized. Software
isolation is not physical isolation.

Model SHA-256 verification proves content matches a recorded hash. It does not prove publisher
identity unless you trust the digest through a separate signed channel. Import hashes are a local
baseline, not upstream authenticity.

S3 verification uses HEAD metadata; it does not rehash object bodies. Multipart ETags are not
SHA-256. Local lease locks and SQLite are not distributed across hosts.

## Secure deployment checklist

- Dedicated service account; state directory `0700`; token files `0600`.
- `HF_TOKEN` from a secrets manager/environment, never YAML, shell history, or a Git repository.
- S3 credentials from boto3 environment/profile/instance role.
- Pin model revisions to commit SHAs.
- Require full `verify` before sensitive runtime promotion.
- Lease models while deployed; monitor lease heartbeat.
- Review prune dry-runs and preserve audit logs.
- Prefer safetensors; review custom code; disable remote code execution unless required.
- Use bucket versioning/lifecycle for S3 artifacts.
- Keep dependencies patched; run Ruff/mypy/pytest in CI.

## Dependency and supply-chain posture

- `huggingface_hub` is the only Hugging Face access path.
- `boto3` is optional and used only for S3 distribution.
- The default test suite never downloads models or contacts external services.
- Examples and `.env.example` contain placeholders, never credentials.
- There is no custom HTTP downloader, model hub, or OCI implementation in 0.1.0.
