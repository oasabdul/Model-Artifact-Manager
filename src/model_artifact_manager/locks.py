"""Advisory file locks for registry and per-model mutations.

Locks use ``flock`` on POSIX and ``msvcrt.locking`` on Windows.  They are
advisory, so every mutating code path in this package must go through
:class:`FileLock`; they do not protect the directory from unrelated tools.
"""

from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from types import TracebackType
from typing import BinaryIO

from .errors import LockError
from .paths import lock_name
from .utils import ensure_directory

try:  # pragma: no cover - platform dependent
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

try:  # pragma: no cover - platform dependent
    import msvcrt
except ImportError:  # pragma: no cover
    msvcrt = None  # type: ignore[assignment]


class FileLock:
    def __init__(self, path: Path, *, timeout: float = 30.0) -> None:
        self.path = path
        self.timeout = timeout
        self._handle: BinaryIO | None = None

    def acquire(self) -> None:
        ensure_directory(self.path.parent)
        handle = self.path.open("a+b")
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                if fcntl is not None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                elif msvcrt is not None:  # pragma: no cover - Windows
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:  # pragma: no cover - unsupported platform
                    raise LockError("no supported file-locking primitive is available")
                self._handle = handle
                return
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                    handle.close()
                    raise LockError(f"cannot acquire lock {self.path}: {exc}") from exc
                if time.monotonic() >= deadline:
                    handle.close()
                    raise LockError(
                        f"timed out after {self.timeout:.1f}s waiting for lock {self.path}"
                    ) from exc
                time.sleep(0.05)

    def release(self) -> None:
        handle = self._handle
        if handle is None:
            return
        self._handle = None
        try:
            if fcntl is not None:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
            elif msvcrt is not None:  # pragma: no cover - Windows
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()

    def __enter__(self) -> FileLock:
        self.acquire()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.release()


def registry_lock(state_dir: Path, *, timeout: float = 30.0) -> FileLock:
    return FileLock(state_dir / "registry.lock", timeout=timeout)


def model_lock(
    state_dir: Path,
    model_id: str,
    revision: str,
    *,
    timeout: float = 30.0,
) -> FileLock:
    return FileLock(
        ensure_directory(state_dir / "locks") / lock_name(model_id, revision),
        timeout=timeout,
    )
