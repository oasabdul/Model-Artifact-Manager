from __future__ import annotations

import stat
from pathlib import Path

import pytest

from model_artifact_manager.errors import (
    ChecksumMismatchError,
    ConflictError,
    FreeSpaceError,
    IncompleteDownloadError,
    PathSafetyError,
    QuotaExceededError,
    SourceError,
)
from model_artifact_manager.manifest import MANIFEST_FILENAME, manifest_hash, read_manifest
from model_artifact_manager.paths import model_path, staging_path
from tests.support import FakeHubSource


def _manifest_path(settings, model_id: str = "acme/tiny-model") -> Path:
    return model_path(settings.cache_dir, model_id, "main") / MANIFEST_FILENAME


def _staging(settings, model_id: str = "acme/tiny-model") -> Path:
    return staging_path(settings.cache_dir, model_id, "main")


def test_download_success_writes_manifest_and_registry(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.download("acme/tiny-model", "main")
    assert result.status == "downloaded"
    assert result.verified is True
    assert result.unverified_files == 0
    assert result.file_count == 5
    target = Path(result.path)
    assert target.is_dir()
    manifest = read_manifest(target / MANIFEST_FILENAME)
    assert manifest.verified is True
    assert manifest.license == "apache-2.0"
    assert manifest.resolved_revision == "f" * 40
    assert result.manifest_hash == manifest_hash(manifest)
    record = manager.registry.get_model("acme/tiny-model", "main")
    assert record is not None
    assert record.path == str(target)
    assert record.file_count == 5
    assert record.last_verified_at is not None
    assert not (target / ".incomplete").exists()
    assert (target / MANIFEST_FILENAME).stat().st_mode & 0o077 == 0
    assert stat.S_IMODE((target / "config.json").stat().st_mode) == 0o644


def test_duplicate_download_is_skipped(settings_factory, fake_source, manager_factory) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    first = manager.download("acme/tiny-model", "main")
    assert first.status == "downloaded"
    assert fake_source.download_calls == 1
    calls_before = fake_source.download_calls
    metadata_before = fake_source.metadata_calls
    second = manager.download("acme/tiny-model", "main")
    assert second.status == "already_present"
    assert second.manifest_hash == first.manifest_hash
    assert fake_source.download_calls == calls_before
    assert fake_source.metadata_calls == metadata_before


def test_force_without_replace_is_refused(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    manager.download("acme/tiny-model", "main")
    with pytest.raises(ConflictError, match="--replace"):
        manager.download("acme/tiny-model", "main", force=True)
    replaced = manager.download("acme/tiny-model", "main", force=True, replace=True)
    assert replaced.status == "downloaded"
    assert replaced.replaced_manifest_hash is not None
    assert fake_source.download_calls == 2


def test_partial_download_resumes_staging(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    fake_source.fail_after_bytes = 80
    staging = _staging(settings)
    with pytest.raises(IncompleteDownloadError):
        manager.download("acme/tiny-model", "main")
    assert staging.is_dir()
    assert (staging / ".incomplete").is_file()
    assert not (staging / MANIFEST_FILENAME).exists()
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None
    marker_text = (staging / ".incomplete").read_text()
    assert "partial transfer" in marker_text
    assert "attempts" in marker_text

    result = manager.download("acme/tiny-model", "main")
    assert result.status == "downloaded"
    assert result.resumed is True
    assert fake_source.download_calls == 2
    assert fake_source.resumed_from_bytes > 0
    assert not staging.exists()


def test_checksum_mismatch_is_honest_and_recoverable(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    fake_source.corrupt_once = "model.safetensors"
    target = model_path(settings.cache_dir, "acme/tiny-model", "main")
    with pytest.raises(ChecksumMismatchError, match="checksum mismatch"):
        manager.download("acme/tiny-model", "main")
    assert not target.exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None
    staging = _staging(settings)
    assert (staging / ".incomplete").is_file()
    assert not (staging / "model.safetensors").exists()
    assert "checksum" in (staging / ".incomplete").read_text().lower()

    retry = manager.download("acme/tiny-model", "main")
    assert retry.status == "downloaded"
    assert retry.verified is True


def test_size_metadata_mismatch_is_rejected(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    fake_source.size_override = {"config.json": 9999}
    with pytest.raises(ChecksumMismatchError, match="size mismatch"):
        manager.download("acme/tiny-model", "main")
    assert manager.registry.get_model("acme/tiny-model", "main") is None
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()


def test_quota_is_checked_before_download(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory(quota_bytes=10)
    manager = manager_factory(settings)
    with pytest.raises(QuotaExceededError):
        manager.download("acme/tiny-model", "main")
    assert fake_source.download_calls == 0
    assert not _staging(settings).exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None


def test_free_space_reserve_is_checked(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory(free_space_reserve_bytes=2**62)
    manager = manager_factory(settings)
    with pytest.raises(FreeSpaceError):
        manager.download("acme/tiny-model", "main")
    assert fake_source.download_calls == 0


def test_dry_run_has_no_side_effects(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.download("acme/tiny-model", "main", dry_run=True)
    assert result.status == "dry_run"
    assert result.plan is not None
    assert result.plan.total_files == 5
    assert result.plan.total_bytes > 0
    assert fake_source.metadata_calls == 1
    assert fake_source.download_calls == 0
    assert not model_path(settings.cache_dir, "acme/tiny-model", "main").exists()
    assert not _staging(settings).exists()
    assert manager.registry.get_model("acme/tiny-model", "main") is None


def test_no_source_checksum_is_recorded_as_null(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    fake_source.omit_checksums = True
    manager = manager_factory(settings)
    result = manager.download("acme/tiny-model", "main")
    assert result.status == "downloaded"
    assert result.verified is False
    assert result.unverified_files == 5
    manifest = read_manifest(Path(result.path) / MANIFEST_FILENAME)
    assert manifest.verified is False
    assert all(item.sha256 is None and item.verified is False for item in manifest.files)
    assert any("no source SHA-256" in warning for warning in manifest.warnings)
    verified = manager.verify("acme/tiny-model", "main")
    assert verified.status == "partial"
    assert verified.size_only_files == 5
    assert verified.checked_files == 0


def test_unsafe_format_warning(
    settings_factory, pickle_model: Path, manager_factory
) -> None:
    settings = settings_factory()
    source = FakeHubSource(pickle_model)
    manager = manager_factory(settings, source=source)
    result = manager.download("acme/pickle-model", "main")
    assert any("pickle" in warning for warning in result.warnings)
    manifest = read_manifest(Path(result.path) / MANIFEST_FILENAME)
    assert any("safetensors" in warning for warning in manifest.warnings)


def test_allow_and_ignore_patterns(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    result = manager.download("acme/tiny-model", "main", allow_patterns=["config.json"])
    assert result.file_count == 1
    manifest = read_manifest(Path(result.path) / MANIFEST_FILENAME)
    assert [item.path for item in manifest.files] == ["config.json"]
    assert manifest.complete is False
    assert manifest.allow_patterns == ["config.json"]

    duplicate = manager.download(
        "acme/tiny-model", "main", allow_patterns=["config.json"]
    )
    assert duplicate.status == "already_present"
    assert fake_source.download_calls == 1

    with pytest.raises(ConflictError, match="selection differs"):
        manager.download("acme/tiny-model", "main")
    full = manager.download("acme/tiny-model", "main", replace=True)
    assert full.status == "downloaded"
    assert full.file_count == 5
    full_manifest = read_manifest(Path(full.path) / MANIFEST_FILENAME)
    assert full_manifest.complete is True

    settings2 = settings_factory()
    manager2 = manager_factory(settings2)
    result2 = manager2.download(
        "acme/tiny-model", "main", ignore_patterns=["*.safetensors"]
    )
    assert result2.file_count < 5


def test_path_traversal_model_id_is_rejected(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    with pytest.raises(PathSafetyError):
        manager.download("../evil", "main")
    assert fake_source.metadata_calls == 0


def test_existing_unregistered_directory_requires_replace(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    target = model_path(settings.cache_dir, "acme/tiny-model", "main")
    target.mkdir(parents=True)
    (target / "config.json").write_text("old")
    with pytest.raises(ConflictError, match="--replace"):
        manager.download("acme/tiny-model", "main")
    assert fake_source.metadata_calls == 0


def test_unexpected_staging_files_are_removed(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    staging = _staging(settings)
    staging.mkdir(parents=True)
    (staging / "stale-extra.bin").write_bytes(b"stale")
    result = manager.download("acme/tiny-model", "main")
    assert result.status == "downloaded"
    target = model_path(settings.cache_dir, "acme/tiny-model", "main")
    assert not (target / "stale-extra.bin").exists()
    manifest = read_manifest(target / MANIFEST_FILENAME)
    assert "stale-extra.bin" not in [item.path for item in manifest.files]
    assert any("unexpected file" in warning for warning in result.warnings)


def test_symlinked_model_target_is_rejected(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    target = model_path(settings.cache_dir, "acme/tiny-model", "main")
    target.parent.mkdir(parents=True)
    elsewhere = settings.cache_dir / "elsewhere"
    elsewhere.mkdir()
    target.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(PathSafetyError, match="symlink"):
        manager.download("acme/tiny-model", "main")
    assert fake_source.metadata_calls == 0


def test_token_is_redacted_from_source_errors(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    fake_source.token_error = True
    token = "hf_" + "a" * 30
    with pytest.raises(SourceError) as excinfo:
        manager.download("acme/tiny-model", "main", token=token)
    assert fake_source.token_seen[-1] == token
    assert token not in str(excinfo.value)
    assert "redacted" in str(excinfo.value).lower()


def test_progress_events_are_emitted(
    settings_factory, fake_source, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    events: list[dict[str, object]] = []
    result = manager.download("acme/tiny-model", "main", progress=events.append)
    names = [event["event"] for event in events]
    assert "download.planned" in names
    assert "download.started" in names
    assert "download.file_progress" in names
    assert names[-1] == "download.completed"
    assert result.status == "downloaded"
