from __future__ import annotations

import time
from pathlib import Path

import pytest

from model_artifact_manager.errors import FreeSpaceError, QuotaExceededError
from model_artifact_manager.storage import CapacityGuard, check_capacity, storage_report


def _write(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)


def test_check_capacity_quota(settings_factory) -> None:
    settings = settings_factory(quota_bytes=100)
    settings.cache_dir.mkdir(parents=True)
    _write(settings.cache_dir / "existing.bin", 90)
    with pytest.raises(QuotaExceededError):
        check_capacity(settings, 20)
    check_capacity(settings, 10)


def test_check_capacity_free_reserve(settings_factory) -> None:
    settings = settings_factory(free_space_reserve_bytes=2**62)
    with pytest.raises(FreeSpaceError):
        check_capacity(settings, 1)


def test_capacity_guard_during_download(settings_factory) -> None:
    settings = settings_factory(quota_bytes=10)
    settings.cache_dir.mkdir(parents=True)
    _write(settings.cache_dir / "partial.bin", 11)
    guard = CapacityGuard(settings, interval_seconds=0)
    with pytest.raises(QuotaExceededError):
        guard()


def test_capacity_guard_free_reserve(settings_factory) -> None:
    settings = settings_factory(free_space_reserve_bytes=2**62)
    guard = CapacityGuard(settings, interval_seconds=0)
    with pytest.raises(FreeSpaceError):
        guard()


def test_storage_counts_unregistered_bytes(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    manager.import_model(fixture_model, "acme/tiny-model", "main")
    assert settings.cache_dir.is_dir()
    (settings.cache_dir / "orphan" / "blob.bin").parent.mkdir(parents=True)
    (settings.cache_dir / "orphan" / "blob.bin").write_bytes(b"orphan")
    report = storage_report(manager.registry, settings, max_age_days=30)
    assert report.unregistered_bytes > 0
    assert report.actual_usage_bytes > report.registered_usage_bytes


def test_capacity_guard_throttles(settings_factory) -> None:
    settings = settings_factory(quota_bytes=1)
    settings.cache_dir.mkdir(parents=True)
    _write(settings.cache_dir / "oversize", 2)
    guard = CapacityGuard(settings, interval_seconds=1000)
    guard._last_check = time.monotonic()
    guard()
    guard()
