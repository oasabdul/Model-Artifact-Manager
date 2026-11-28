"""Secret detection and redaction.

Nothing in this package should ever write a Hugging Face token or an S3 secret
to the terminal, a manifest, the registry, or a log line.  All user-visible
error strings pass through :func:`redact_text`.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Mapping
from typing import Any

_REDACTED = "<redacted>"
_REGISTERED: set[str] = set()
_LOCK = threading.Lock()

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # Authorization headers, including bearer tokens.
    (
        re.compile(r"(?i)(authorization\s*[:=]\s*)(?:bearer\s+)?[^\s,;'\"]+"),
        r"\1<redacted>",
    ),
    # Hugging Face user access tokens.
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}\b"), _REDACTED),
    # OpenAI-style keys, which may appear in unrelated error strings.
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), _REDACTED),
    # AWS access key IDs.
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), _REDACTED),
    # Common URL credential or signature material.
    (re.compile(r"(?i)([?&](?:sig|signature|x-amz-signature|x-amz-credential)=)[^&\s]+"),
     r"\1<redacted>"),
    # JSON/YAML-style secret assignments.
    (
        re.compile(
            r"(?i)((?:api[_-]?key|secret|token|password|authorization)"
            r"[\"']?\s*[:=]\s*[\"']?)[^\s,\"'}]+"
        ),
        r"\1<redacted>",
    ),
)

_ENV_SECRET_NAMES = (
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "S3_SESSION_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
)


def register_secret(value: str | None) -> None:
    """Register an exact secret value for redaction for this process."""

    if value and len(value) >= 4:
        with _LOCK:
            _REGISTERED.add(value)


def _known_secrets() -> tuple[str, ...]:
    values: set[str] = set(_REGISTERED)
    for name in _ENV_SECRET_NAMES:
        value = os.environ.get(name)
        if value and len(value) >= 4:
            values.add(value)
    # Longest first so overlapping values are fully removed.
    return tuple(sorted(values, key=len, reverse=True))


def redact_text(text: str) -> str:
    """Return *text* with credentials and secret-like material replaced."""

    if not text:
        return text
    output = text
    for secret in _known_secrets():
        output = output.replace(secret, _REDACTED)
    for pattern, replacement in _PATTERNS:
        output = pattern.sub(replacement, output)
    return output


_SECRET_KEY_PARTS = ("token", "secret", "password", "passwd", "authorization", "api_key")


def redact_data(value: Any) -> Any:
    """Recursively redact values under sensitive mapping keys."""

    if isinstance(value, str):
        return redact_text(value)
    if isinstance(value, Mapping):
        cleaned: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if any(part in key_text.lower() for part in _SECRET_KEY_PARTS):
                cleaned[key_text] = _REDACTED
            else:
                cleaned[key_text] = redact_data(item)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [redact_data(item) for item in value]
    return value
