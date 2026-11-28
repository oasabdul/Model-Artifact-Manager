# Security and supply chain

## Threat model

This tool manages files. It protects against:

- accidental token leakage in output, logs, manifests, or registry;
- path traversal from model IDs, revisions, manifest entries, and destination names;
- symlink escapes and unexpected files during copy/verify;
- silently claiming checksum verification that did not happen;
- concurrent deletion of a model while a runtime is using it;
- overwriting a revision without an explicit, confirmed replacement;
- quota exhaustion and low-disk writes;
- S3 credentials landing in committed YAML or SQLite.

It does not provide:

- a sandbox for model loading or execution;
- authenticity/signature guarantees for model publishers;
- protection from a privileged local attacker who can bypass filesystem permissions and advisory
  locks;
- immutable remote storage policy on S3;
- network egress control;
- hardware or inference security.

## Tokens

- Hugging Face token sources: `HF_TOKEN`, `HUGGING_FACE_HUB_TOKEN`, or `--token-file`.
- There is intentionally no `--token` option, avoiding shell history and process listings.
- Token files must be regular files, not symlinks, mode `0600` (no group/other bits), and contain a
  single non-whitespace token.
- Tokens are registered with the process redactor and are never stored in manifests, the registry,
  destination records, or YAML.
- `Authorization` headers, `hf_...`, `sk-...`, AWS access key IDs, URL signatures, and common
  secret assignments are redacted from errors and logs.
- The S3 secret comes from boto3's credential chain, not this application. `S3_ACCESS_KEY_ID`,
  `S3_SECRET_ACCESS_KEY`, `S3_SESSION_TOKEN` and the standard `AWS_*` names are accepted as
  environment inputs and registered with the redactor; none are stored in configuration.

## Filesystem safety

- Model IDs are exactly `publisher/model`, restricted characters, no `..`, no hidden leading dot.
- Revisions are validated and percent-encoded into one path component.
- The target is resolved and bracketed under the configured cache root before use.
- Manifest paths use POSIX relative form; absolute paths, `..`, backslashes, drive letters, control
  characters, and escapes are rejected.
- Symlinks are rejected throughout model trees rather than followed. A symlink that resolves inside
  the cache is still rejected to avoid time-of-check/time-of-use surprises.
- Deletion is a same-filesystem rename to a mode-`0700` trash directory followed by removal; it is
  never a traversal-driven recursive delete of an unresolved path.
- Local distribution refuses a destination inside the cache or overlapping the source.
- Import refuses archives, roots, home, and source symlinks.

## Permissions

| Artifact | Mode |
|---|---|
| state directory | `0700` |
| registry, WAL, shared memory | `0600` |
| manifest | `0600` |
| lock files | `0600` |
| token file | required owner-only |
| model/cache files | `0644` for same-user runtimes |
| cache directories | `0755` |
| trash root, local lock directory | `0700` |

Model files are not secret by default, but they may be licensed or proprietary. Configure the cache
root with deployment-level ACLs if a wider group must not read it. The application assumes a
dedicated service account.

Advisory locks protect cooperating `model-cache` processes. They do not stop an administrator or
another tool from deleting a staging directory or leased model. Run destructive commands only
through the CLI.

## Checksum honesty and supply chain

- Upstream SHA-256 values come from Hugging Face LFS metadata. The git blob ID (SHA-1) is never
  substituted.
- Non-LFS files without a SHA-256 get `sha256: null`, `verified: false`, and size-only validation.
- No computed hash is described as upstream verification.
- Import hashes are a local integrity baseline; docs and code distinguish this from publisher
  authenticity.
- Verification reports missing, extra, modified, and symlinked files; a checksum failure exits
  nonzero.
- Duplicate downloads trust the previously verified manifest plus current file sizes and the
  manifest hash. They do not rehash every file on every invocation. Pattern selection is part of
  duplicate detection; a subset is marked `complete: false`. Schedule `verify` for
  independent integrity checks; use full verification for high-assurance gates.
- S3 resume compares user metadata written by this tool, not object bodies. Multipart ETags are not
  treated as SHA-256.
- There is no signature verification. For stronger provenance, distribute signed digests of
  manifests and verify them in your release pipeline.

## Unsafe model formats

- `.bin`, `.pt`, `.pth`, `.ckpt`, `.pickle`, and `.pkl` may execute code when loaded by a model
  framework. Import/download record a warning and recommend safetensors.
- Python files in a model repository are flagged. This tool never imports or executes them, but
  another runtime may if configured with `trust_remote_code`.
- Treat model files as untrusted content. Loading them is a separate security boundary.

## S3 and network

- S3 credentials are never accepted as configuration fields and never logged.
- The boto3 session can use profiles or instance roles.
- Endpoint and bucket are public metadata; do not put credentials in endpoint URLs.
- S3 distribution is additive on replacement; stale keys remain unless bucket policy handles them.
- No model download occurs during tests, CI, or demo.
- Hugging Face access is only through the official library. There is no custom HTTP downloader or
  Hub implementation.

## Privacy and logs

- Default logs are JSON Lines to stderr with timestamp, level, service, version, and message.
- Prompts, completions, model data, and tokens are never logged.
- Usage events record actions, bytes, file counts, and paths, not model content.
- Error strings are redacted before display and before writing into `.incomplete` markers.

## Reporting a vulnerability

Do not open a public issue with exploit details or secrets. Follow [SECURITY.md](../SECURITY.md):
use a private GitHub security advisory on the repository, or contact the maintainer through the
repository's private reporting channel. Include affected version, reproduction steps, impact, and
whether the issue involves tokens, path traversal, deletion safety, or verification integrity.

## Operational recommendations

1. Use a dedicated service account with an owner-only state directory.
2. Keep `HF_TOKEN` out of shell history; use a systemd `EnvironmentFile` or secrets manager with
   restricted access.
3. Pin revisions to commit SHAs for immutable deployments.
4. Require full `verify` before promoting an artifact to sensitive runtimes.
5. Lease models for the lifetime of deployments; heartbeat before TTL expiry.
6. Review prune dry-runs and retain deletion logs.
7. Prefer safetensors and reviewed model code.
8. Use bucket versioning and lifecycle rules for S3 artifacts.
9. Run the test suite in CI; do not add tests that download real models.
