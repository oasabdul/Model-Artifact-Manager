"""Token resolution and restrictive token-file handling.

There is deliberately no ``--token`` flag: tokens come from ``HF_TOKEN`` or a
``--token-file`` whose mode is owner-only.  The value is registered with the
process redactor and never returned in output.
"""

from __future__ import annotations

import os
from pathlib import Path

from .errors import ConfigError
from .redact import register_secret
from .utils import validate_owner_only_mode

_MAX_TOKEN_BYTES = 16 * 1024


def read_token_file(path: Path) -> str:
    expanded = path.expanduser()
    try:
        info = expanded.lstat()
    except FileNotFoundError as exc:
        raise ConfigError(f"token file not found: {expanded}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot inspect token file {expanded}: {exc}") from exc
    if expanded.is_symlink() or not expanded.is_file():
        raise ConfigError("token file must be a regular file, not a symlink")
    if info.st_size > _MAX_TOKEN_BYTES:
        raise ConfigError("token file is unreasonably large")
    validate_owner_only_mode(expanded, label="token file")
    try:
        token = expanded.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ConfigError(f"cannot read token file {expanded}: {exc}") from exc
    if not token:
        raise ConfigError("token file is empty")
    if any(character.isspace() for character in token):
        raise ConfigError("token file must contain a single token without whitespace")
    register_secret(token)
    return token


def resolve_token(token_file: Path | None = None) -> str | None:
    if token_file is not None:
        return read_token_file(token_file)
    token = os.environ.get("HF_TOKEN") or os.environ.get("HUGGING_FACE_HUB_TOKEN")
    if token:
        token = token.strip()
        if token:
            register_secret(token)
            return token
    return None
