from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.config import LocalDestination, S3Destination
from model_artifact_manager.errors import ConflictError, DistributionError
from model_artifact_manager.manifest import MANIFEST_FILENAME, manifest_hash, read_manifest
from model_artifact_manager.redact import redact_text
from tests.support import FakeHubSource, FakeS3Client


def _import(settings, manager, fixture_model: Path):
    return manager.import_model(fixture_model, "acme/tiny-model", "main")


def test_local_distribution_and_resume(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    imported = _import(settings, manager, fixture_model)
    result = manager.distribute("acme/tiny-model", "main", "peer")
    assert result.status == "distributed"
    assert result.destination_type == "local"
    assert result.files_transferred == 5
    assert result.files_skipped == 0
    assert result.verified is True
    target = Path(result.target)
    assert target.is_dir()
    manifest = read_manifest(target / MANIFEST_FILENAME)
    assert manifest_hash(manifest) == imported.manifest_hash
    assert (target / MANIFEST_FILENAME).stat().st_mode & 0o077 == 0

    second = manager.distribute("acme/tiny-model", "main", "peer")
    assert second.files_transferred == 0
    assert second.files_skipped == result.files_transferred
    assert second.verified is True
    assert second.manifest_written is False


def test_local_distribution_dry_run(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    target = settings.destinations["peer"].path / "acme" / "tiny-model" / "main"  # type: ignore[union-attr]
    result = manager.distribute("acme/tiny-model", "main", "peer", dry_run=True)
    assert result.status == "dry_run"
    assert result.files_transferred == 5
    assert result.bytes_transferred > 0
    assert not target.exists()
    assert not (settings.destinations["peer"].path / ".pai-locks").exists()  # type: ignore[union-attr]


def test_local_distribution_conflict_and_replace(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    first = manager.distribute("acme/tiny-model", "main", "peer")
    target = Path(first.target)
    (target / "extra.txt").write_text("unexpected")
    with pytest.raises(ConflictError, match="--replace"):
        manager.distribute("acme/tiny-model", "main", "peer")
    replaced = manager.distribute(
        "acme/tiny-model", "main", "peer", replace=True
    )
    assert replaced.replaced is True
    assert replaced.files_transferred == 5
    assert not (target / "extra.txt").exists()
    assert read_manifest(target / MANIFEST_FILENAME).verified is True


def test_local_distribution_repairs_missing_destination_file(
    settings_factory, fixture_model, manager_factory
) -> None:
    settings = settings_factory()
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    first = manager.distribute("acme/tiny-model", "main", "peer")
    target = Path(first.target)
    (target / "config.json").unlink()
    (target / ".pai-part-stale").write_text("left by a crashed copy")
    repaired = manager.distribute("acme/tiny-model", "main", "peer")
    assert repaired.files_transferred == 1
    assert repaired.files_skipped == 4
    assert (target / "config.json").is_file()
    assert not (target / ".pai-part-stale").exists()


def test_local_distribution_rejects_destination_inside_cache(
    settings_factory, fixture_model, manager_factory
) -> None:
    base = settings_factory()
    settings = settings_factory(
        cache_dir=base.cache_dir,
        state_dir=base.state_dir,
        destinations={
            "inside": LocalDestination(
                name="inside", type="local", path=base.cache_dir / "peer"
            )
        },
    )
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    with pytest.raises(DistributionError, match="inside the cache"):
        manager.distribute("acme/tiny-model", "main", "inside")


def _s3_settings(settings_factory, fake_s3: FakeS3Client):
    return settings_factory(
        destinations={
            "backup": S3Destination(
                name="backup",
                type="s3",
                bucket="models",
                prefix="pai",
                region="us-east-1",
            )
        }
    )


def test_s3_distribution_uploads_and_skips(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    result = manager.distribute(
        "acme/tiny-model", "main", "backup", s3_client=fake_s3
    )
    assert result.status == "distributed"
    assert result.destination_type == "s3"
    assert result.files_transferred == 5
    assert result.verified is True
    assert result.manifest_written is True
    uploaded = [key for _, key in fake_s3.upload_calls]
    assert uploaded[-1].endswith("/pai-manifest.json")
    assert any(key.endswith("/config.json") for key in uploaded)
    assert all(key.startswith("pai/acme/tiny-model/main/") for key in uploaded)
    manifest = fake_s3.objects[("models", "pai/acme/tiny-model/main/pai-manifest.json")]
    assert manifest["Metadata"]["pai-manifest-hash"]
    config = fake_s3.objects[("models", "pai/acme/tiny-model/main/config.json")]
    assert config["Metadata"]["pai-verified"] == "true"
    assert config["Metadata"]["pai-sha256"]

    calls_before = len(fake_s3.upload_calls)
    second = manager.distribute(
        "acme/tiny-model", "main", "backup", s3_client=fake_s3
    )
    assert second.files_skipped == 5
    assert second.files_transferred == 0
    assert len(fake_s3.upload_calls) == calls_before


def test_s3_distribution_dry_run(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    result = manager.distribute(
        "acme/tiny-model", "main", "backup", dry_run=True, s3_client=fake_s3
    )
    assert result.status == "dry_run"
    assert result.files_transferred == 5
    assert result.bytes_transferred > 0
    assert fake_s3.upload_calls == []
    assert fake_s3.objects == {}


def test_s3_distribution_conflict_requires_replace(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    fake_s3.seed(
        "models",
        "pai/acme/tiny-model/main/config.json",
        b"different",
        {"pai-sha256": "0" * 64, "pai-size": "9"},
    )
    fake_s3.seed(
        "models",
        "pai/acme/tiny-model/main/pai-manifest.json",
        b"{}",
        {"pai-manifest-hash": "0" * 64, "pai-size": "2"},
    )
    with pytest.raises(ConflictError, match="--replace"):
        manager.distribute("acme/tiny-model", "main", "backup", s3_client=fake_s3)
    result = manager.distribute(
        "acme/tiny-model", "main", "backup", replace=True, s3_client=fake_s3
    )
    assert result.replaced is True
    assert fake_s3.get("models", "pai/acme/tiny-model/main/config.json") is not None


def test_s3_distribution_upload_failure_is_atomic(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    manager = manager_factory(settings)
    _import(settings, manager, fixture_model)
    fake_s3.fail_on_key = "config.json"
    with pytest.raises(DistributionError, match="upload failed"):
        manager.distribute("acme/tiny-model", "main", "backup", s3_client=fake_s3)
    assert ("models", "pai/acme/tiny-model/main/pai-manifest.json") not in fake_s3.objects


def test_s3_size_only_files_do_not_claim_verification(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    source = FakeHubSource(fixture_model)
    source.omit_checksums = True
    manager = manager_factory(settings, source=source)
    manager.download("acme/tiny-model", "main")
    result = manager.distribute(
        "acme/tiny-model", "main", "backup", s3_client=fake_s3
    )
    assert result.verified is False
    assert result.unverified_files == 5
    config = fake_s3.objects[("models", "pai/acme/tiny-model/main/config.json")]
    assert config["Metadata"]["pai-verified"] == "false"
    assert "pai-sha256" not in config["Metadata"]


def test_s3_distribution_encodes_slash_revision(
    settings_factory, fixture_model, manager_factory, fake_s3
) -> None:
    settings = _s3_settings(settings_factory, fake_s3)
    manager = manager_factory(settings)
    manager.import_model(
        fixture_model, "acme/tiny-model", "refs/pr/12"
    )
    result = manager.distribute(
        "acme/tiny-model", "refs/pr/12", "backup", s3_client=fake_s3
    )
    assert "refs%2Fpr%2F12" in result.target
    assert any(
        "refs%2Fpr%2F12/config.json" in key
        for _, key in fake_s3.upload_calls
    )
    assert not any("refs/pr/12" in key for _, key in fake_s3.upload_calls)


def test_s3_client_uses_s3_env_credentials(monkeypatch) -> None:
    from model_artifact_manager import distribute as distribute_module

    captured: dict[str, object] = {}

    class FakeSession:
        def __init__(self, **kwargs):
            captured["session"] = kwargs

        def client(self, service, **kwargs):
            captured["client"] = {"service": service, **kwargs}
            return object()

    monkeypatch.setattr("boto3.session.Session", FakeSession)
    monkeypatch.setenv("S3_ENDPOINT", "https://minio.internal")
    monkeypatch.setenv("S3_ACCESS_KEY_ID", "test-access-key-id")
    monkeypatch.setenv("S3_SECRET_ACCESS_KEY", "test-secret-value-123456")
    destination = S3Destination(
        name="backup", type="s3", bucket="models", prefix="pai"
    )
    distribute_module._make_s3_client(destination)
    session = captured["session"]
    assert isinstance(session, dict)
    assert session["aws_access_key_id"] == "test-access-key-id"
    assert session["aws_secret_access_key"] == "test-secret-value-123456"
    client = captured["client"]
    assert isinstance(client, dict)
    assert client["endpoint_url"] == "https://minio.internal"
    assert "test-secret-value-123456" not in redact_text(repr(session))
