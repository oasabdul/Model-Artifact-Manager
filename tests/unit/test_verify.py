from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.errors import ModelNotFoundError
from model_artifact_manager.manifest import (
    MANIFEST_FILENAME,
    read_manifest,
    write_manifest,
)


def _import(manager, fixture_model: Path):
    return manager.import_model(fixture_model, "acme/tiny-model", "main")


def test_verify_ok_and_updates_registry(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "ok"
    assert result.scope == "full"
    assert result.checked_files == result.file_count == 5
    assert result.verified_files == 5
    assert result.size_only_files == 0
    assert not result.problems
    assert result.manifest_hash_match is True
    record = manager.registry.get_model("acme/tiny-model", "main")
    assert record is not None
    assert record.last_verified_at is not None


def test_verify_detects_modified_file(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    config = Path(imported.target_path) / "config.json"
    config.write_text(config.read_text() + "tampered")
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
    assert any(problem.kind in {"checksum", "size"} for problem in result.problems)
    assert result.checked_files < result.file_count


def test_verify_detects_missing_and_extra_files(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    (target / "config.json").unlink()
    (target / "unexpected.txt").write_text("extra")
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
    assert result.missing_files == 1
    kinds = {problem.kind for problem in result.problems}
    assert "missing" in kinds
    assert "unexpected" in kinds


def test_verify_detects_manifest_hash_mismatch(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    manifest = read_manifest(target / MANIFEST_FILENAME)
    altered = manifest.model_copy(update={"warnings": ["tampered metadata"]})
    write_manifest(target / MANIFEST_FILENAME, altered)
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
    assert result.manifest_hash_match is False
    assert any(problem.kind == "manifest_hash" for problem in result.problems)


def test_verify_reports_missing_model_directory(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    for path in sorted(target.rglob("*"), reverse=True):
        if path.is_file():
            path.unlink()
        elif path.is_dir():
            path.rmdir()
    target.rmdir()
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
    assert any(problem.kind == "missing_model" for problem in result.problems)
    record = manager.registry.get_model("acme/tiny-model", "main")
    assert record is not None
    assert record.status == "missing"


def test_verify_sample_is_labelled_and_partial(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    result = manager.verify("acme/tiny-model", "main", sample=2)
    assert result.status == "partial"
    assert result.scope == "sample"
    assert result.sample_size == 2
    assert result.checked_files == 2
    assert result.verified_files == 2
    assert result.size_only_files == 0


def test_verify_sample_larger_than_file_count_is_full_coverage(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(manager, fixture_model)
    result = manager.verify("acme/tiny-model", "main", sample=99)
    assert result.status == "ok"
    assert result.checked_files == 5
    assert result.scope == "sample"


def test_verify_sample_detects_any_corruption(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    for path in target.rglob("*"):
        if path.is_file() and path.name != MANIFEST_FILENAME:
            path.write_bytes(b"corrupted")
    result = manager.verify("acme/tiny-model", "main", sample=1)
    assert result.status == "failed"
    assert result.problems


def test_verify_manifest_missing(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    (Path(imported.target_path) / MANIFEST_FILENAME).unlink()
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
    assert any(problem.kind == "manifest" for problem in result.problems)


def test_verify_unknown_model(settings_factory, manager_factory) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    with pytest.raises(ModelNotFoundError):
        manager.verify("acme/missing", "main")


def test_verify_rejects_symlink_escape(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(manager, fixture_model)
    target = Path(imported.target_path)
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (target / "link").symlink_to(outside)
    result = manager.verify("acme/tiny-model", "main")
    assert result.status == "failed"
