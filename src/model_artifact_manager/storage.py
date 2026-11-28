"""Storage accounting, quota checks, and the best-effort in-flight guard."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

from .config import Settings
from .errors import FreeSpaceError, QuotaExceededError
from .paths import assert_within
from .registry import Registry
from .utils import directory_size, format_bytes, nearest_existing, parse_datetime, utcnow


def disk_free(path: Path) -> int:
    existing = nearest_existing(path)
    try:
        return int(shutil.disk_usage(existing).free)
    except OSError as exc:
        raise FreeSpaceError(f"cannot determine free space for {path}: {exc}") from exc


def cache_usage(cache_dir: Path) -> int:
    if not cache_dir.exists():
        return 0
    return directory_size(cache_dir)


def check_capacity(settings: Settings, additional_bytes: int) -> None:
    """Refuse a download/import that would exceed quota or the free-space reserve."""

    if additional_bytes < 0:
        raise ValueError("additional_bytes must not be negative")
    usage = cache_usage(settings.cache_dir)
    if settings.quota_bytes is not None and usage + additional_bytes > settings.quota_bytes:
        raise QuotaExceededError(
            f"quota exceeded: cache uses {format_bytes(usage)}, requested "
            f"{format_bytes(additional_bytes)}, quota is {format_bytes(settings.quota_bytes)}"
        )
    free = disk_free(settings.cache_dir)
    reserve = settings.free_space_reserve_bytes
    if free - additional_bytes < reserve:
        raise FreeSpaceError(
            f"insufficient free space: {format_bytes(free)} free, "
            f"{format_bytes(additional_bytes)} required, reserve is {format_bytes(reserve)}"
        )


@dataclass
class CapacityGuard:
    """Throttled guard called from download progress callbacks.

    It cannot make the remote side stop instantly, but raising from a
    huggingface_hub progress update aborts the worker loop.  The deterministic
    pre-download check remains the primary enforcement point.
    """

    settings: Settings
    interval_seconds: float = 2.0
    _last_check: float = 0.0

    def __call__(self) -> None:
        now = time.monotonic()
        if now - self._last_check < self.interval_seconds:
            return
        self._last_check = now
        usage = cache_usage(self.settings.cache_dir)
        if self.settings.quota_bytes is not None and usage > self.settings.quota_bytes:
            raise QuotaExceededError(
                f"quota exceeded during download: {format_bytes(usage)} used, "
                f"quota is {format_bytes(self.settings.quota_bytes)}"
            )
        free = disk_free(self.settings.cache_dir)
        if free < self.settings.free_space_reserve_bytes:
            raise FreeSpaceError(
                f"free-space reserve breached during download: {format_bytes(free)} free, "
                f"reserve is {format_bytes(self.settings.free_space_reserve_bytes)}"
            )


@dataclass(frozen=True)
class StorageModel:
    model_id: str
    revision: str
    path: str
    registry_size_bytes: int
    actual_size_bytes: int
    file_count: int
    status: str
    lease_owners: list[str]
    last_accessed_at: str
    unused: bool
    issue: str | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "registry_size_bytes": self.registry_size_bytes,
            "actual_size_bytes": self.actual_size_bytes,
            "file_count": self.file_count,
            "status": self.status,
            "lease_owners": self.lease_owners,
            "last_accessed_at": self.last_accessed_at,
            "unused": self.unused,
            "issue": self.issue,
        }


@dataclass
class StorageReport:
    cache_dir: str
    state_dir: str
    actual_usage_bytes: int
    registered_usage_bytes: int
    unregistered_bytes: int
    disk_free_bytes: int
    disk_total_bytes: int
    quota_bytes: int | None
    quota_remaining_bytes: int | None
    free_space_reserve_bytes: int
    models: list[StorageModel] = field(default_factory=list)
    unused_models: list[str] = field(default_factory=list)
    generated_at: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "cache_dir": self.cache_dir,
            "state_dir": self.state_dir,
            "actual_usage_bytes": self.actual_usage_bytes,
            "registered_usage_bytes": self.registered_usage_bytes,
            "unregistered_bytes": self.unregistered_bytes,
            "disk_free_bytes": self.disk_free_bytes,
            "disk_total_bytes": self.disk_total_bytes,
            "quota_bytes": self.quota_bytes,
            "quota_remaining_bytes": self.quota_remaining_bytes,
            "free_space_reserve_bytes": self.free_space_reserve_bytes,
            "models": [model.as_dict() for model in self.models],
            "unused_models": self.unused_models,
            "generated_at": self.generated_at,
        }


def storage_report(
    registry: Registry,
    settings: Settings,
    *,
    max_age_days: int = 30,
    now: datetime | None = None,
) -> StorageReport:
    moment = now or utcnow()
    cutoff = moment - timedelta(days=max_age_days)
    actual_total = cache_usage(settings.cache_dir)
    records = registry.list_models()
    models: list[StorageModel] = []
    registered_actual = 0
    unused: list[str] = []
    for record in records:
        path = Path(record.path)
        issue: str | None = None
        actual = 0
        try:
            assert_within(settings.cache_dir, path, label="registry model path")
            actual = directory_size(path)
        except Exception as exc:
            issue = str(exc)
        registered_actual += actual
        leases = registry.list_leases(record.model_id, record.revision)
        try:
            last_accessed = parse_datetime(record.last_accessed_at)
        except ValueError:
            last_accessed = datetime.min.replace(tzinfo=UTC)
        is_unused = not leases and last_accessed < cutoff
        if is_unused:
            unused.append(f"{record.model_id}@{record.revision}")
        models.append(
            StorageModel(
                model_id=record.model_id,
                revision=record.revision,
                path=record.path,
                registry_size_bytes=record.size_bytes,
                actual_size_bytes=actual,
                file_count=record.file_count,
                status=record.status,
                lease_owners=sorted(lease.owner for lease in leases),
                last_accessed_at=record.last_accessed_at,
                unused=is_unused,
                issue=issue,
            )
        )
    existing = nearest_existing(settings.cache_dir)
    try:
        usage = shutil.disk_usage(existing)
        total_disk = int(usage.total)
        free_disk = int(usage.free)
    except OSError:
        total_disk = 0
        free_disk = 0
    quota_remaining = None
    if settings.quota_bytes is not None:
        quota_remaining = max(0, settings.quota_bytes - actual_total)
    return StorageReport(
        cache_dir=str(settings.cache_dir),
        state_dir=str(settings.state_dir),
        actual_usage_bytes=actual_total,
        registered_usage_bytes=registered_actual,
        unregistered_bytes=max(0, actual_total - registered_actual),
        disk_free_bytes=free_disk,
        disk_total_bytes=total_disk,
        quota_bytes=settings.quota_bytes,
        quota_remaining_bytes=quota_remaining,
        free_space_reserve_bytes=settings.free_space_reserve_bytes,
        models=models,
        unused_models=unused,
        generated_at=moment.isoformat().replace("+00:00", "Z"),
    )
