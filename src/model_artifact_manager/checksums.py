"""Streaming checksum helpers.

A SHA-256 value is only ever recorded when it came from an upstream source or
was computed locally during import.  Size-only files are represented with
``sha256=None`` and ``verified=False``.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from .errors import ChecksumMismatchError

_CHUNK_SIZE = 1024 * 1024


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def compare_checksum(
    path: Path,
    expected: str | None,
    *,
    relative: str | None = None,
) -> str | None:
    """Hash *path* and compare when *expected* is present.

    Returns the computed digest.  When ``expected`` is ``None`` the file is
    size-only; no verification is claimed and the function returns ``None``.
    """

    if expected is None:
        return None
    actual = sha256_file(path)
    if actual.lower() != expected.lower():
        raise ChecksumMismatchError(
            f"checksum mismatch for {relative or path.name}: "
            f"expected {expected}, got {actual}",
            path=relative or str(path),
            expected=expected,
            actual=actual,
        )
    return actual
