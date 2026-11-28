from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from model_artifact_manager.checksums import sha256_file
from model_artifact_manager.errors import ManifestError, PathSafetyError
from model_artifact_manager.manifest import (
    MANIFEST_FILENAME,
    Manifest,
    ManifestFile,
    build_manifest,
    manifest_dict,
    manifest_hash,
    read_manifest,
    validate_manifest_paths,
    write_manifest,
)
from model_artifact_manager.utils import utcnow


def _file(path: str, content: bytes, *, checksum: bool = True) -> ManifestFile:
    import hashlib

    return ManifestFile(
        path=path,
        size_bytes=len(content),
        sha256=hashlib.sha256(content).hexdigest() if checksum else None,
        verified=checksum,
        checksum_source="local_import" if checksum else "none",
    )


def _manifest(files: list[ManifestFile] | None = None) -> Manifest:
    return build_manifest(
        model_id="acme/tiny-model",
        revision="main",
        source="import",
        files=files or [_file("config.json", b"{}")],
        license="apache-2.0",
    )


def test_build_manifest_sets_size_and_verified() -> None:
    manifest = _manifest([_file("a", b"1"), _file("dir/b", b"22")])
    assert manifest.size_bytes == 3
    assert manifest.verified is True
    assert [item.path for item in manifest.files] == ["a", "dir/b"]


def test_manifest_write_read_hash_stable(tmp_path: Path) -> None:
    manifest = _manifest()
    path = tmp_path / MANIFEST_FILENAME
    digest = write_manifest(path, manifest)
    stored_mode = stat.S_IMODE(path.stat().st_mode)
    assert stored_mode == 0o600
    loaded = read_manifest(path)
    assert manifest_dict(loaded) == manifest_dict(manifest)
    assert manifest_hash(loaded) == digest
    assert not list(tmp_path.glob(".*.tmp"))


def test_manifest_verified_requires_checksum() -> None:
    with pytest.raises(ValueError):
        ManifestFile(
            path="config.json",
            size_bytes=2,
            sha256=None,
            verified=True,
            checksum_source="none",
        )


def test_manifest_size_must_match_files() -> None:
    payload = manifest_dict(_manifest())
    payload["size_bytes"] = 999
    with pytest.raises(ValueError):
        Manifest.model_validate(payload)


def test_manifest_rejects_traversal_path() -> None:
    payload = manifest_dict(_manifest())
    payload["files"][0]["path"] = "../../etc/passwd"
    with pytest.raises(ValueError):
        Manifest.model_validate(payload)


def test_manifest_rejects_false_verification() -> None:
    payload = manifest_dict(_manifest())
    payload["files"][0]["sha256"] = None
    payload["files"][0]["verified"] = False
    payload["files"][0]["checksum_source"] = "none"
    payload["verified"] = True
    with pytest.raises(ValueError):
        Manifest.model_validate(payload)


def test_manifest_missing_checksum_records_null() -> None:
    manifest = _manifest([_file("config.json", b"{}", checksum=False)])
    assert manifest.verified is False
    payload = manifest_dict(manifest)
    assert payload["files"][0]["sha256"] is None
    assert payload["files"][0]["verified"] is False


def test_read_manifest_errors(tmp_path: Path) -> None:
    with pytest.raises(ManifestError):
        read_manifest(tmp_path / "missing.json")
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{")
    with pytest.raises(ManifestError):
        read_manifest(invalid)
    wrong_shape = tmp_path / "shape.json"
    wrong_shape.write_text("[]")
    with pytest.raises(ManifestError):
        read_manifest(wrong_shape)


def test_manifest_symlink_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real.json"
    real.write_text(json.dumps(manifest_dict(_manifest())))
    link = tmp_path / "link.json"
    link.symlink_to(real)
    with pytest.raises(ManifestError):
        read_manifest(link)


def test_validate_manifest_paths_rejects_symlink_escape(tmp_path: Path) -> None:
    model_dir = tmp_path / "model"
    model_dir.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("secret")
    (model_dir / "config.json").symlink_to(outside)
    manifest = _manifest([_file("config.json", b"secret")])
    with pytest.raises(ManifestError):
        validate_manifest_paths(model_dir, manifest)


def test_manifest_created_at_serializes_with_z() -> None:
    manifest = _manifest()
    payload = manifest_dict(manifest)
    assert str(payload["created_at"]).endswith("Z")
    parsed = Manifest.model_validate(payload)
    assert manifest_hash(parsed) == manifest_hash(manifest)


def test_manifest_detects_duplicate_paths() -> None:
    payload = manifest_dict(_manifest([_file("a", b"1")]))
    payload["files"].append(dict(payload["files"][0]))
    with pytest.raises(ValueError):
        Manifest.model_validate(payload)


def test_manifest_hash_changes_with_warning_metadata() -> None:
    base = _manifest()
    with_warning = build_manifest(
        model_id=base.model_id,
        revision=base.revision,
        source=base.source,
        files=list(base.files),
        license=base.license,
        warnings=["unsafe format"],
        created_at=base.created_at,
    )
    assert manifest_hash(base) != manifest_hash(with_warning)


def test_manifest_path_symlink_component_rejected(tmp_path: Path) -> None:
    model_dir = tmp_path / "model"
    (model_dir / "nested").mkdir(parents=True)
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (model_dir / "nested" / "config.json").symlink_to(outside)
    manifest = build_manifest(
        model_id="acme/model",
        revision="main",
        source="import",
        files=[
            ManifestFile(
                path="nested/config.json",
                size_bytes=2,
                sha256=sha256_file(outside),
                verified=True,
                checksum_source="local_import",
            )
        ],
    )
    with pytest.raises(ManifestError):
        validate_manifest_paths(model_dir, manifest)


def test_manifest_is_rejected_for_empty_files() -> None:
    with pytest.raises(ValueError):
        build_manifest(model_id="a/b", revision="main", source="import", files=[])


def test_manifest_selection_fields() -> None:
    files = [_file("config.json", b"{}")]
    partial = build_manifest(
        model_id="a/b",
        revision="main",
        source="huggingface",
        files=files,
        allow_patterns=["config.json"],
        complete=False,
    )
    assert partial.complete is False
    assert partial.allow_patterns == ["config.json"]
    with pytest.raises(ValueError):
        build_manifest(
            model_id="a/b",
            revision="main",
            source="huggingface",
            files=files,
            allow_patterns=["config.json"],
            complete=True,
        )


def test_manifest_created_at_default_is_utc() -> None:
    before = utcnow()
    manifest = _manifest()
    assert manifest.created_at.tzinfo is not None
    assert manifest.created_at >= before


def test_path_safety_imported_error_type() -> None:
    assert issubclass(PathSafetyError, Exception)
