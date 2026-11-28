"""Filesystem promotion and deletion primitives.

Directories are only ever promoted or deleted with a same-filesystem rename.
A failed registry update can roll the rename back, and deletion is a rename to
``<cache>/.trash`` followed by recursive removal.
"""

from __future__ import annotations

import os
import uuid
from pathlib import Path

from .utils import ensure_directory, fsync_directory, safe_rmtree


def _safe_label(label: str) -> str:
    cleaned = "".join(
        character if character.isalnum() or character in "._-" else "_" for character in label
    )
    return cleaned[:120] or "model"


def trash_root(cache_dir: Path) -> Path:
    return ensure_directory(cache_dir / ".trash", mode=0o700)


def trash_path(cache_dir: Path, label: str) -> Path:
    return trash_root(cache_dir) / f"{_safe_label(label)}-{uuid.uuid4().hex[:12]}"


def promote_staging(
    staging: Path,
    target: Path,
    cache_dir: Path,
    *,
    label: str,
) -> Path | None:
    """Rename *staging* to *target*, backing up an existing target.

    Returns the backup path when an existing target was moved aside.
    """

    ensure_directory(target.parent)
    backup: Path | None = None
    if target.exists() or target.is_symlink():
        backup = trash_path(cache_dir, label)
        os.rename(target, backup)
    try:
        os.rename(staging, target)
    except OSError:
        if backup is not None and backup.exists() and not target.exists():
            os.rename(backup, target)
        raise
    fsync_directory(target.parent)
    return backup


def rollback_promotion(target: Path, backup: Path | None, staging: Path) -> None:
    """Best-effort reversal of :func:`promote_staging`."""

    if target.exists() and not staging.exists():
        try:
            os.rename(target, staging)
        except OSError:
            return
    if backup is not None and backup.exists() and not target.exists():
        try:
            os.rename(backup, target)
        except OSError:
            pass


def remove_backup(backup: Path | None) -> None:
    if backup is not None and backup.exists():
        safe_rmtree(backup)


def move_to_trash(target: Path, cache_dir: Path, *, label: str) -> Path | None:
    """Atomically remove *target* from its path by renaming it to trash."""

    if not target.exists() and not target.is_symlink():
        return None
    trash = trash_path(cache_dir, label)
    os.rename(target, trash)
    fsync_directory(target.parent)
    return trash


def purge_trash(trash: Path | None) -> None:
    if trash is not None and trash.exists():
        safe_rmtree(trash)
