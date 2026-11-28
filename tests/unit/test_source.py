from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from model_artifact_manager.errors import PathSafetyError, SourceError
from model_artifact_manager.paths import validate_relative_path
from model_artifact_manager.source import (
    HuggingFaceSource,
    RemoteFile,
    select_files,
)


class FakeApi:
    def __init__(self, info) -> None:
        self.info = info
        self.calls: list[dict[str, object]] = []

    def model_info(self, repo_id: str, **kwargs):
        self.calls.append({"repo_id": repo_id, **kwargs})
        if isinstance(self.info, Exception):
            raise self.info
        return self.info


def _info():
    siblings = [
        SimpleNamespace(
            rfilename="config.json",
            size=12,
            blob_id="a" * 40,
            lfs=None,
        ),
        SimpleNamespace(
            rfilename="model.safetensors",
            size=1024,
            blob_id=None,
            lfs=SimpleNamespace(size=1024, sha256="b" * 64, pointer_size=128),
        ),
    ]
    return SimpleNamespace(
        sha="f" * 40,
        siblings=siblings,
        card_data=SimpleNamespace(license="apache-2.0", license_name=None),
        tags=["license:apache-2.0"],
    )


def test_metadata_uses_lfs_sha_and_does_not_invent_hashes() -> None:
    api = FakeApi(_info())
    source = HuggingFaceSource(api=api)
    model = source.metadata("acme/model", "main", token="hf_" + "a" * 30)
    assert model.license == "apache-2.0"
    assert model.resolved_revision == "f" * 40
    by_path = {item.path: item for item in model.files}
    assert by_path["config.json"].sha256 is None
    assert by_path["config.json"].checksum_source == "none"
    assert by_path["model.safetensors"].sha256 == "b" * 64
    assert by_path["model.safetensors"].checksum_source == "hf_lfs_sha256"
    assert api.calls[0]["files_metadata"] is True


def test_metadata_wraps_and_redacts_errors() -> None:
    token = "hf_" + "c" * 30
    api = FakeApi(RuntimeError(f"request failed with Authorization: Bearer {token}"))
    source = HuggingFaceSource(api=api)
    with pytest.raises(SourceError) as excinfo:
        source.metadata("acme/model", "main", token=token)
    assert token not in str(excinfo.value)
    assert "redacted" in str(excinfo.value)


def test_metadata_rejects_traversal_from_hub() -> None:
    info = _info()
    info.siblings[0].rfilename = "../escape"
    source = HuggingFaceSource(api=FakeApi(info))
    with pytest.raises(PathSafetyError):
        source.metadata("acme/model", "main")


def test_metadata_rejects_unknown_size() -> None:
    info = _info()
    info.siblings[0].size = None
    source = HuggingFaceSource(api=FakeApi(info))
    with pytest.raises(SourceError, match="size"):
        source.metadata("acme/model", "main")


def test_select_files_uses_hub_glob_semantics() -> None:
    files = [
        RemoteFile("config.json", 1, None, "none"),
        RemoteFile("model.safetensors", 2, None, "none"),
        RemoteFile("weights/shard.safetensors", 3, None, "none"),
        RemoteFile("README.md", 4, None, "none"),
    ]
    assert [item.path for item in select_files(files, allow_patterns=["*.json"])] == [
        "config.json"
    ]
    selected = select_files(files, ignore_patterns=["*.safetensors"])
    assert {item.path for item in selected} == {"config.json", "README.md"}


def test_source_download_delegates_to_snapshot_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    captured: dict[str, object] = {}

    def fake_snapshot_download(
        *args, tqdm_class=None, local_dir_use_symlinks=None, **kwargs
    ):
        captured["args"] = args
        captured["kwargs"] = kwargs
        captured["tqdm_class"] = tqdm_class
        captured["local_dir_use_symlinks"] = local_dir_use_symlinks
        local_dir = Path(kwargs["local_dir"])
        local_dir.mkdir(parents=True, exist_ok=True)
        (local_dir / "config.json").write_text("{}")
        return str(local_dir)

    monkeypatch.setattr(
        "model_artifact_manager.source.snapshot_download", fake_snapshot_download
    )
    source = HuggingFaceSource(api=FakeApi(_info()))
    token = "hf_" + "d" * 30
    local = tmp_path / "download"
    result = source.download(
        "acme/model",
        "main",
        local,
        allow_patterns=["*.json"],
        ignore_patterns=["*.bin"],
        max_workers=2,
        token=token,
        progress=lambda event: None,
    )
    assert result == local
    kwargs = captured["kwargs"]
    assert isinstance(kwargs, dict)
    assert captured["args"] == ("acme/model",)
    assert kwargs["revision"] == "main"
    assert kwargs["local_dir"] == str(local)
    assert kwargs["allow_patterns"] == ["*.json"]
    assert kwargs["ignore_patterns"] == ["*.bin"]
    assert kwargs["max_workers"] == 2
    assert kwargs["token"] == token
    assert captured["tqdm_class"] is not None
    assert captured["local_dir_use_symlinks"] is False


def test_source_download_error_is_redacted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token = "hf_" + "e" * 30

    def fake_snapshot_download(*args, **kwargs):
        raise RuntimeError(f"download failed for token {token}")

    monkeypatch.setattr(
        "model_artifact_manager.source.snapshot_download", fake_snapshot_download
    )
    source = HuggingFaceSource(api=FakeApi(_info()))
    with pytest.raises(SourceError) as excinfo:
        source.download("acme/model", "main", tmp_path / "download", token=token)
    assert token not in str(excinfo.value)
    assert "staging directory" in str(excinfo.value)


def test_hub_relative_path_validation_helper() -> None:
    assert validate_relative_path("nested/config.json") == "nested/config.json"
