from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.errors import LeaseActiveError, ModelNotFoundError, ValidationError


def _import(manager, fixture_model: Path):
    return manager.import_model(fixture_model, "acme/tiny-model", "main")


def _make_old(manager) -> None:
    manager.registry.touch_accessed("acme/tiny-model", "main", "2020-01-01T00:00:00Z")


def test_mark_in_use_and_release(settings_factory, fixture_model, manager_factory) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    lease = manager.mark_in_use("acme/tiny-model", "main", owner="runtime-a")
    assert lease["status"] == "leased"
    assert lease["owner"] == "runtime-a"
    inspected = manager.inspect("acme/tiny-model", "main")
    leases = inspected["leases"]
    assert isinstance(leases, list)
    assert leases[0]["owner"] == "runtime-a"
    assert leases[0]["active"] is True
    released = manager.release("acme/tiny-model", "main", owner="runtime-a")
    assert released["removed"] == 1
    assert released["status"] == "released"
    second = manager.release("acme/tiny-model", "main", owner="runtime-a")
    assert second["status"] == "no_lease"


def test_prune_never_deletes_active_lease(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    _make_old(manager)
    manager.mark_in_use("acme/tiny-model", "main", owner="runtime-a")
    dry = manager.prune(max_age_days=0, dry_run=True)
    assert dry.candidates == []
    assert any("active lease" in str(item["reason"]) for item in dry.blocked)
    result = manager.prune(max_age_days=0, dry_run=False, yes=True)
    assert result.deleted == []
    assert any("active lease" in str(item["reason"]) for item in result.blocked)
    assert target.is_dir()
    assert manager.registry.get_model("acme/tiny-model", "main") is not None


def test_prune_candidate_selection_and_deletion(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    _make_old(manager)
    with pytest.raises(ValidationError, match="--yes"):
        manager.prune(max_age_days=0)
    assert target.is_dir()
    dry = manager.prune(max_age_days=0, dry_run=True)
    assert len(dry.candidates) == 1
    assert dry.candidates[0].model_id == "acme/tiny-model"
    assert "not accessed since" in dry.candidates[0].reason
    assert dry.deleted == []
    assert target.is_dir()
    result = manager.prune(max_age_days=0, dry_run=False, yes=True)
    assert len(result.deleted) == 1
    assert result.errors == []
    assert not target.exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None
    assert not list((settings.cache_dir / ".trash").glob("*"))


def test_recent_model_is_not_a_prune_candidate(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    result = manager.prune(max_age_days=30, dry_run=True)
    assert result.candidates == []
    assert any("newer than cutoff" in str(item["reason"]) for item in result.blocked)


def test_stale_lease_requires_explicit_expiry(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    _make_old(manager)
    manager.registry.acquire_lease(
        "acme/tiny-model", "main", "stale-runtime", at="2020-01-01T00:00:00Z"
    )
    blocked = manager.prune(max_age_days=0, dry_run=True)
    assert blocked.candidates == []
    assert any("stale lease" in str(item["reason"]) for item in blocked.blocked)
    expired = manager.prune(
        max_age_days=0, dry_run=False, yes=True, expire_leases=True
    )
    assert len(expired.deleted) == 1
    assert expired.expired_leases
    assert expired.expired_leases[0]["owner"] == "stale-runtime"
    assert not target.exists()


def test_expire_leases_never_expires_active_lease(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    _make_old(manager)
    manager.mark_in_use("acme/tiny-model", "main", owner="runtime-a")
    result = manager.prune(
        max_age_days=0, dry_run=False, yes=True, expire_leases=True
    )
    assert result.deleted == []
    assert target.is_dir()
    assert manager.registry.list_leases("acme/tiny-model", "main")


def test_prune_reports_unsafe_symlink_and_keeps_registry(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("keep")
    _make_old(manager)
    import shutil

    shutil.rmtree(target)
    target.symlink_to(outside, target_is_directory=True)
    result = manager.prune(max_age_days=0, dry_run=False, yes=True)
    assert result.deleted == []
    assert result.errors
    assert manager.registry.get_model("acme/tiny-model", "main") is not None
    assert outside.is_dir()
    assert (outside / "keep.txt").exists()


def test_remove_requires_yes_and_protects_lease(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    with pytest.raises(ValidationError, match="--yes"):
        manager.remove("acme/tiny-model", "main")
    manager.mark_in_use("acme/tiny-model", "main", owner="runtime-a")
    dry = manager.remove("acme/tiny-model", "main", dry_run=True, yes=False)
    assert dry.status == "dry_run"
    assert any("refused" in warning for warning in dry.warnings)
    with pytest.raises(LeaseActiveError):
        manager.remove("acme/tiny-model", "main", yes=True)
    assert target.is_dir()
    forced = manager.remove("acme/tiny-model", "main", yes=True, force=True)
    assert forced.status == "removed"
    assert forced.forced is True
    assert any("--force" in warning for warning in forced.warnings)
    assert not target.exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None


def test_remove_unregistered_path_cleanup(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    import shutil

    shutil.rmtree(target)
    dry = manager.remove("acme/tiny-model", "main", dry_run=True)
    assert dry.path_existed is False
    result = manager.remove("acme/tiny-model", "main", yes=True)
    assert result.status == "removed"
    assert result.path_existed is False
    assert manager.registry.get_model("acme/tiny-model", "main") is None


def test_remove_unknown_model(settings_factory, manager_factory) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    with pytest.raises(ModelNotFoundError):
        manager.remove("acme/missing", "main", dry_run=True)


def test_prune_rechecks_leases_after_candidate_selection(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    _make_old(manager)
    dry = manager.prune(max_age_days=0, dry_run=True)
    assert len(dry.candidates) == 1
    manager.mark_in_use("acme/tiny-model", "main", owner="runtime-late")
    result = manager.prune(max_age_days=0, dry_run=False, yes=True)
    assert result.deleted == []
    assert any("active lease" in str(item["reason"]) for item in result.blocked)
    assert target.is_dir()


def test_storage_and_unused_models(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    report = manager.storage(max_age_days=30)
    assert report.actual_usage_bytes > 0
    assert len(report.models) == 1
    assert report.models[0].model_id == "acme/tiny-model"
    assert report.models[0].actual_size_bytes > 0
    assert report.quota_bytes == 1024**3
    assert report.unused_models == []

    manager.mark_in_use("acme/tiny-model", "main", owner="runtime")
    report = manager.storage(max_age_days=0)
    assert report.unused_models == []
    manager.release("acme/tiny-model", "main", owner="runtime")
    manager.registry.touch_accessed("acme/tiny-model", "main", "2020-01-01T00:00:00Z")
    report = manager.storage(max_age_days=30)
    assert report.unused_models == ["acme/tiny-model@main"]
    assert Path(imported.target_path).is_dir()


def test_inspect_shows_usage_and_verification(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    manager.verify("acme/tiny-model", "main")
    manager.mark_in_use("acme/tiny-model", "main", owner="runtime")
    inspected = manager.inspect("acme/tiny-model", "main")
    assert inspected["verified"] is True
    assert inspected["manifest_hash_match"] is True
    assert inspected["path_exists"] is True
    usage = inspected["recent_usage"]
    assert isinstance(usage, list)
    assert any(item["action"] == "lease_acquired" for item in usage)
