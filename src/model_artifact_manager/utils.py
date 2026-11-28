"""Small shared helpers: UTC timestamps, canonical JSON, atomic writes, sizes."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import ConfigError, PathSafetyError


def utcnow() -> datetime:
    return datetime.now(UTC)


def utcnow_iso() -> str:
    """RFC 3339 UTC timestamp with a ``Z`` suffix."""

    return isoformat_z(utcnow())


def isoformat_z(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    value = value.astimezone(UTC).replace(microsecond=0)
    return value.isoformat().replace("+00:00", "Z")


def parse_datetime(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def pretty_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return isoformat_z(value)
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


def fsync_directory(path: Path) -> None:
    """Best-effort directory fsync so renames survive a crash."""

    if os.name != "posix":
        return
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def ensure_directory(path: Path, mode: int = 0o755) -> Path:
    if path.is_dir():
        return path
    path.mkdir(parents=True, exist_ok=True)
    try:
        if path.is_dir():
            os.chmod(path, mode)
    except OSError:
        pass
    return path


def atomic_write_bytes(path: Path, content: bytes, *, mode: int = 0o600) -> None:
    """Write bytes to *path* atomically (temp file + fsync + replace)."""

    parent = path.parent
    ensure_directory(parent)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=parent)
    temp_path = Path(temp_name)
    try:
        try:
            os.fchmod(fd, mode)
        except OSError:
            pass
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        fsync_directory(parent)
    finally:
        try:
            temp_path.unlink()
        except FileNotFoundError:
            pass


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    atomic_write_bytes(path, text.encode("utf-8"), mode=mode)


def set_file_mode(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


@contextmanager
def temporary_directory(parent: Path, prefix: str) -> Iterator[Path]:
    ensure_directory(parent)
    path = Path(tempfile.mkdtemp(prefix=prefix, dir=parent))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def safe_rmtree(path: Path) -> None:
    """Remove a directory tree without following symlinks out of it."""

    if not path.exists() and not path.is_symlink():
        return
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
        return
    shutil.rmtree(path)


def format_bytes(value: int | None) -> str:
    if value is None:
        return "unknown"
    size = float(value)
    units = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
    for unit in units:
        if abs(size) < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(size)} B"
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{value} B"


def parse_env_int(name: str, value: str | None) -> int | None:
    if value is None or value.strip() == "":
        return None
    try:
        return int(value, 10)
    except ValueError as exc:
        raise ConfigError(f"environment variable {name} must be an integer") from exc


def nearest_existing(path: Path) -> Path:
    candidate = path
    while not candidate.exists():
        if candidate.parent == candidate:
            break
        candidate = candidate.parent
    return candidate


def directory_size(path: Path, *, follow_symlinks: bool = False) -> int:
    """Sum of regular-file sizes under *path*; symlinks are never followed."""

    if not path.exists():
        return 0
    total = 0
    for root, dirnames, filenames in os.walk(path, followlinks=follow_symlinks):
        if not follow_symlinks:
            dirnames[:] = [name for name in dirnames if not Path(root, name).is_symlink()]
        for name in filenames:
            file_path = Path(root, name)
            try:
                info = file_path.lstat()
            except OSError:
                continue
            if stat.S_ISREG(info.st_mode):
                total += info.st_size
    return total


def file_mode(path: Path) -> int:
    try:
        return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return 0


def mtime_iso(path: Path) -> str | None:
    try:
        return isoformat_z(datetime.fromtimestamp(path.stat().st_mtime, tz=UTC))
    except OSError:
        return None


def validate_owner_only_mode(path: Path, *, label: str) -> None:
    if os.name != "posix":
        return
    mode = file_mode(path)
    if mode & 0o077:
        raise ConfigError(
            f"{label} must not be readable by group or others "
            f"(found mode {mode:04o}); run: chmod 600 {path}"
        )


def assert_within(root: Path, candidate: Path, *, label: str = "path") -> Path:
    """Resolve and bracket *candidate* under *root*."""

    try:
        resolved_root = root.resolve()
    except OSError as exc:
        raise PathSafetyError(f"cannot resolve {label} root: {exc}") from exc
    try:
        resolved = candidate.resolve()
    except OSError as exc:
        raise PathSafetyError(f"cannot resolve {label}: {exc}") from exc
    if resolved != resolved_root and resolved_root not in resolved.parents:
        raise PathSafetyError(f"{label} escapes the permitted root: {candidate}")
    return resolved


def sleep(seconds: float) -> None:
    time.sleep(seconds)
