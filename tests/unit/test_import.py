from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from model_artifact_manager.errors import (
    ChecksumMismatchError,
    ConflictError,
    ManifestError,
    PathSafetyError,
    ValidationError,
)
from model_artifact_manager.manifest import (
    MANIFEST_FILENAME,
    Manifest,
    ManifestFile,
    build_manifest,
    manifest_hash,
    read_manifest,
    write_manifest,
)
from model_artifact_manager.paths import model_path, walk_model_files
from tests.support import make_model_fixture


def _expected_manifest(
    source: Path,
    *,
    license: str | None = None,
    model_id: str = "acme/tiny-model",
    revision: str = "main",
) -> Manifest:
    files = []
    for relative, path in walk_model_files(source):
        content = path.read_bytes()
        files.append(
            ManifestFile(
                path=relative,
                size_bytes=len(content),
                sha256=hashlib.sha256(content).hexdigest(),
                verified=True,
                checksum_source="local_import",
            )
        )
    return build_manifest(
        model_id=model_id,
        revision=revision,
        source="import",
        files=files,
        license=license,
    )


def test_import_success_and_registry(settings_factory, fixture_model, manager_factory) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.import_model(
        fixture_model,
        "acme/tiny-model",
        "main",
        license="apache-2.0",
    )
    assert result.status == "imported"
    assert result.verified is True
    assert result.file_count == 5
    target = Path(result.target_path)
    assert target == model_path(settings.cache_dir, "acme/tiny-model", "main")
    assert fixture_model.is_dir()
    manifest = read_manifest(target / MANIFEST_FILENAME)
    assert manifest.source == "import"
    assert manifest.license == "apache-2.0"
    assert manifest.verified is True
    assert result.manifest_hash == manifest_hash(manifest)
    assert (target / MANIFEST_FILENAME).stat().st_mode & 0o077 == 0
    record = manager.registry.get_model("acme/tiny-model", "main")
    assert record is not None
    assert record.source == "import"
    verified = manager.verify("acme/tiny-model", "main")
    assert verified.status == "ok"


def test_import_is_offline_and_dry_run(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.import_model(
        fixture_model,
        "acme/tiny-model",
        "main",
        dry_run=True,
    )
    assert result.status == "dry_run"
    assert result.manifest_hash is not None
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None
    assert fixture_model.is_dir()


def test_second_import_is_already_present(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    first = manager.import_model(fixture_model, "acme/tiny-model", "main")
    second = manager.import_model(fixture_model, "acme/tiny-model", "main")
    assert first.status == "imported"
    assert second.status == "already_present"
    assert second.manifest_hash == first.manifest_hash
    assert len(manager.registry.list_models()) == 1


def test_import_rejects_changed_content_without_replace(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    first = manager.import_model(fixture_model, "acme/tiny-model", "main")
    (fixture_model / "config.json").write_text('{"changed": true}\n')
    with pytest.raises(ConflictError, match="--replace"):
        manager.import_model(fixture_model, "acme/tiny-model", "main")
    second = manager.import_model(
        fixture_model,
        "acme/tiny-model",
        "main",
        replace=True,
    )
    assert second.status == "imported"
    assert second.manifest_hash != first.manifest_hash


def test_import_with_supplied_checksum_manifest(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    expected = _expected_manifest(fixture_model, license="mit")
    manifest_path = tmp_path / "expected-manifest.json"
    write_manifest(manifest_path, expected)
    result = manager.import_model(
        fixture_model,
        "acme/tiny-model",
        "main",
        manifest_path=manifest_path,
        verify_checksums=True,
    )
    assert result.status == "imported"
    assert result.verified is True
    imported = read_manifest(Path(result.target_path) / MANIFEST_FILENAME)
    assert imported.license == "mit"
    assert all(item.checksum_source == "supplied_manifest" for item in imported.files)


def test_import_with_supplied_manifest_checksum_mismatch(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    expected = _expected_manifest(fixture_model)
    broken = expected.model_copy(
        update={
            "files": [
                ManifestFile(
                    path=expected.files[0].path,
                    size_bytes=expected.files[0].size_bytes,
                    sha256="0" * 64,
                    verified=True,
                    checksum_source="supplied_manifest",
                ),
                *expected.files[1:],
            ]
        }
    )
    manifest_path = tmp_path / "bad-manifest.json"
    write_manifest(manifest_path, broken)
    with pytest.raises(ChecksumMismatchError):
        manager.import_model(
            fixture_model,
            "acme/tiny-model",
            "main",
            manifest_path=manifest_path,
            verify_checksums=True,
        )
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None


@pytest.mark.parametrize(
    ("manifest_model_id", "manifest_revision"),
    [
        ("acme/other-model", "main"),
        ("acme/tiny-model", "v9"),
    ],
)
def test_import_supplied_manifest_identity_mismatch_is_refused(
    settings_factory,
    fixture_model,
    manager_factory,
    tmp_path: Path,
    manifest_model_id: str,
    manifest_revision: str,
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    expected = _expected_manifest(
        fixture_model,
        model_id=manifest_model_id,
        revision=manifest_revision,
    )
    manifest_path = tmp_path / "wrong-identity.json"
    write_manifest(manifest_path, expected)
    with pytest.raises(ManifestError, match="does not match"):
        manager.import_model(
            fixture_model,
            "acme/tiny-model",
            "main",
            manifest_path=manifest_path,
            verify_checksums=True,
        )
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None


def test_import_supplied_manifest_extra_file_rejected(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    expected = _expected_manifest(fixture_model)
    config_file = next(item for item in expected.files if item.path == "config.json")
    only_config = expected.model_copy(
        update={
            "files": [config_file],
            "size_bytes": config_file.size_bytes,
            "verified": True,
        }
    )
    manifest_path = tmp_path / "partial.json"
    write_manifest(manifest_path, only_config)
    with pytest.raises(ChecksumMismatchError, match="not listed"):
        manager.import_model(
            fixture_model,
            "acme/tiny-model",
            "main",
            manifest_path=manifest_path,
            verify_checksums=True,
        )


def test_import_manifest_requires_verify_flag(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    manifest_path = tmp_path / "manifest.json"
    write_manifest(manifest_path, _expected_manifest(fixture_model))
    with pytest.raises(ValidationError):
        manager.import_model(
            fixture_model,
            "acme/tiny-model",
            "main",
            manifest_path=manifest_path,
        )
    with pytest.raises(ValidationError):
        manager.import_model(
            fixture_model,
            "acme/tiny-model",
            "main",
            verify_checksums=True,
        )


def test_import_move_removes_source(settings_factory, tmp_path: Path, manager_factory) -> None:
    source = make_model_fixture(tmp_path / "move-source")
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.import_model(
        source,
        "acme/moved-model",
        "main",
        move=True,
    )
    assert result.status == "imported"
    assert result.source_removed is True
    assert not source.exists()
    assert Path(result.target_path).is_dir()


def test_import_move_of_cache_path_is_refused(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.import_model(fixture_model, "acme/tiny-model", "main")
    with pytest.raises(ValidationError, match="inside the cache"):
        manager.import_model(
            Path(result.target_path),
            "acme/other-model",
            "main",
            move=True,
            replace=True,
        )


def test_import_rejects_symlink_inside_source(
    settings_factory, fixture_model, manager_factory, tmp_path: Path
) -> None:
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (fixture_model / "escape").symlink_to(outside)
    settings = settings_factory()
    manager = manager_factory(settings)
    with pytest.raises(PathSafetyError):
        manager.import_model(fixture_model, "acme/tiny-model", "main")
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()


def test_import_rejects_non_model_directory(
    settings_factory, tmp_path: Path, manager_factory
) -> None:
    source = tmp_path / "plain"
    source.mkdir()
    (source / "README.md").write_text("# not a model\n")
    settings = settings_factory()
    manager = manager_factory(settings)
    with pytest.raises(ValidationError, match="does not look like a model"):
        manager.import_model(source, "acme/plain", "main")


def test_import_warns_about_pickle(
    settings_factory, pickle_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.import_model(pickle_model, "acme/pickle-model", "main")
    assert any("pickle" in warning for warning in result.warnings)


def test_import_source_does_not_need_network(
    settings_factory, fixture_model, manager_factory, monkeypatch
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)

    def boom(*args, **kwargs):
        raise AssertionError("network source must not be used by import")

    monkeypatch.setattr(manager.source, "metadata", boom)
    monkeypatch.setattr(manager.source, "download", boom)
    result = manager.import_model(fixture_model, "acme/tiny-model", "main")
    assert result.status == "imported"
