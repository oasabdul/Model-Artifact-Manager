from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from model_artifact_manager.errors import LeaseActiveError, LockError, RegistryError
from model_artifact_manager.locks import FileLock
from model_artifact_manager.registry import (
    FileRecord,
    LeaseProtection,
    ModelRecord,
    Registry,
)
from model_artifact_manager.utils import utcnow_iso


def _record(model_id: str = "acme/model", revision: str = "main") -> ModelRecord:
    now = utcnow_iso()
    return ModelRecord(
        model_id=model_id,
        revision=revision,
        source="import",
        path=f"/cache/{model_id}/{revision}",
        size_bytes=10,
        file_count=1,
        license="apache-2.0",
        downloaded_at=now,
        last_verified_at=now,
        status="ready",
        manifest_hash="a" * 64,
        last_accessed_at=now,
    )


def _file() -> list[FileRecord]:
    return [FileRecord(relative_path="config.json", size_bytes=10, sha256="b" * 64, verified=True)]


def test_registry_model_and_file_lifecycle(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "state" / "registry.db")
    registry.initialize()
    record = _record()
    registry.upsert_model(record, _file())
    loaded = registry.get_model(record.model_id, record.revision)
    assert loaded == record
    assert registry.list_files(record.model_id, record.revision)[0].sha256 == "b" * 64
    assert registry.list_models() == [record]
    assert registry.delete_model(record.model_id, record.revision) is True
    assert registry.get_model(record.model_id, record.revision) is None
    assert registry.list_files(record.model_id, record.revision) == []
    assert registry.delete_model(record.model_id, record.revision) is False


def test_upsert_replaces_files_atomically(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    record = _record()
    registry.upsert_model(record, _file())
    updated = ModelRecord(
        **{**record.__dict__, "size_bytes": 20, "manifest_hash": "c" * 64}
    )
    registry.upsert_model(
        updated,
        [FileRecord("second.bin", 20, "d" * 64, True)],
    )
    assert registry.get_model(record.model_id, record.revision) == updated
    files = registry.list_files(record.model_id, record.revision)
    assert [item.relative_path for item in files] == ["second.bin"]


def test_registry_rolls_back_bad_file_write(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    record = _record()
    registry.upsert_model(record, _file())
    with pytest.raises(RegistryError):
        registry.upsert_model(
            ModelRecord(**{**record.__dict__, "size_bytes": 99}),
            [FileRecord("bad.bin", -1, None, False)],
        )
    assert registry.get_model(record.model_id, record.revision) == record
    assert registry.list_files(record.model_id, record.revision)[0].relative_path == "config.json"


def test_registry_database_is_owner_only(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    assert (registry.path.stat().st_mode & 0o077) == 0


def test_lease_lifecycle_and_protection(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    registry.upsert_model(_record(), _file())
    first = registry.acquire_lease("acme/model", "main", "runtime-a", at="2026-01-01T00:00:00Z")
    assert first.owner == "runtime-a"
    second = registry.acquire_lease("acme/model", "main", "runtime-b", at="2026-01-01T00:00:01Z")
    assert second.owner == "runtime-b"
    heartbeat = registry.acquire_lease(
        "acme/model", "main", "runtime-a", at="2026-01-01T01:00:00Z"
    )
    assert heartbeat.acquired_at == "2026-01-01T00:00:00Z"
    assert heartbeat.heartbeat_at == "2026-01-01T01:00:00Z"
    leases = registry.list_leases("acme/model", "main")
    assert {lease.owner for lease in leases} == {"runtime-a", "runtime-b"}
    assert [lease.owner for lease in LeaseProtection.active(
        leases, heartbeat_after="2026-01-01T00:30:00Z"
    )] == ["runtime-a"]
    assert [lease.owner for lease in LeaseProtection.stale(
        leases, heartbeat_after="2026-01-01T00:30:00Z"
    )] == ["runtime-b"]
    with pytest.raises(LeaseActiveError):
        LeaseProtection.ensure_removable(leases, force=False)
    LeaseProtection.ensure_removable(leases, force=True)
    assert registry.release_lease("acme/model", "main", "runtime-a") == 1
    assert [lease.owner for lease in registry.list_leases("acme/model", "main")] == ["runtime-b"]
    assert registry.release_lease("acme/model", "main", "runtime-a") == 0
    assert registry.release_all_leases("acme/model", "main") == 1
    assert registry.list_leases("acme/model", "main") == []


def test_expire_stale_leases(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    registry.upsert_model(_record(), _file())
    registry.acquire_lease("acme/model", "main", "old", at="2026-01-01T00:00:00Z")
    registry.acquire_lease("acme/model", "main", "new", at="2026-03-01T00:00:00Z")
    expired = registry.expire_stale_leases(
        "acme/model", "main", before="2026-02-01T00:00:00Z"
    )
    assert [lease.owner for lease in expired] == ["old"]
    assert [lease.owner for lease in registry.list_leases("acme/model", "main")] == ["new"]


def test_usage_and_destinations(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    registry.upsert_model(_record(), _file())
    registry.record_usage("acme/model", "main", "verified", at="2026-01-01T00:00:00Z")
    registry.record_usage(
        "acme/model",
        "main",
        "downloaded",
        at="2026-01-02T00:00:00Z",
        detail={"bytes": 10},
    )
    usage = registry.recent_usage("acme/model", "main", limit=1)
    assert usage[0].action == "downloaded"
    assert usage[0].detail == {"bytes": 10}
    registry.upsert_destination("peer", "local", '{"path":"/mnt/models"}')
    destinations = registry.list_destinations()
    assert destinations[0].name == "peer"
    assert destinations[0].config == {"path": "/mnt/models"}


def test_lease_on_unregistered_model_fails(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    with pytest.raises(RegistryError):
        registry.acquire_lease("acme/missing", "main", "owner", at=utcnow_iso())


def test_newer_schema_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "registry.db"
    registry = Registry(path)
    registry.initialize()
    connection = sqlite3.connect(path)
    connection.execute("PRAGMA user_version=99")
    connection.commit()
    connection.close()
    with pytest.raises(RegistryError):
        Registry(path).initialize()


def test_file_lock_excludes_second_holder(tmp_path: Path) -> None:
    path = tmp_path / "lock"
    first = FileLock(path, timeout=0.1)
    first.acquire()
    second = FileLock(path, timeout=0.1)
    with pytest.raises(LockError):
        second.acquire()
    first.release()
    second.acquire()
    second.release()


def test_lease_cascades_on_model_delete(tmp_path: Path) -> None:
    registry = Registry(tmp_path / "registry.db")
    registry.initialize()
    registry.upsert_model(_record(), _file())
    registry.acquire_lease("acme/model", "main", "runtime", at=utcnow_iso())
    registry.delete_model("acme/model", "main")
    assert registry.list_leases("acme/model", "main") == []
