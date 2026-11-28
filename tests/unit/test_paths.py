from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.errors import PathSafetyError, ValidationError
from model_artifact_manager.paths import (
    assert_within,
    check_source_safety,
    model_path,
    revision_component,
    safe_model_path,
    validate_model_id,
    validate_relative_path,
    validate_revision,
    walk_model_files,
)


def test_valid_model_ids() -> None:
    assert validate_model_id("Qwen/Qwen2.5-7B-Instruct") == "Qwen/Qwen2.5-7B-Instruct"
    assert validate_model_id("acme/tiny_model.v1") == "acme/tiny_model.v1"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "../evil",
        "/absolute/model",
        "a/b/c",
        "a/..",
        "..",
        "publisher\\model",
        " publisher/model",
        ".hidden/model",
        "publisher/.hidden",
        "publisher/",
        "publisher model/name",
    ],
)
def test_invalid_model_ids_are_rejected(value: str) -> None:
    with pytest.raises((ValidationError, PathSafetyError)):
        validate_model_id(value)


def test_revision_encoding_is_deterministic_and_safe() -> None:
    assert revision_component("main") == "main"
    assert revision_component("refs/pr/12") == "refs%2Fpr%2F12"
    assert revision_component("f" * 40) == "f" * 40
    long_revision = "feature/" + "x" * 130
    encoded = revision_component(long_revision)
    assert "/" not in encoded
    assert len(encoded) <= 120
    assert revision_component(long_revision) == encoded


@pytest.mark.parametrize(
    "value",
    ["", ".", "..", "../main", "/main", "main/../../x", "a//b", "a\\b", ".hidden", "bad name"],
)
def test_invalid_revisions_are_rejected(value: str) -> None:
    with pytest.raises((ValidationError, PathSafetyError)):
        validate_revision(value)


def test_model_path_stays_under_cache(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    target = safe_model_path(cache, "acme/model", "refs/pr/1")
    assert target == cache / "acme" / "model" / "refs%2Fpr%2F1"
    assert target.is_relative_to(cache)


def test_escaping_symlink_is_rejected(tmp_path: Path) -> None:
    cache = tmp_path / "cache"
    outside = tmp_path / "outside"
    outside.mkdir()
    cache.mkdir()
    (cache / "acme").symlink_to(outside)
    with pytest.raises(PathSafetyError):
        safe_model_path(cache, "acme/model", "main")


def test_assert_within_rejects_outside(tmp_path: Path) -> None:
    with pytest.raises(PathSafetyError):
        assert_within(tmp_path / "root", tmp_path / "elsewhere" / "file")


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/etc/passwd",
        "../secret",
        "a/../../b",
        "a/./b",
        "a//b",
        "a\\b",
        "C:/windows",
        "a:b",
        "dir/\x00file",
    ],
)
def test_invalid_relative_paths(value: str) -> None:
    with pytest.raises(PathSafetyError):
        validate_relative_path(value)


def test_valid_nested_relative_path() -> None:
    assert validate_relative_path("weights/shard-0001.safetensors") == (
        "weights/shard-0001.safetensors"
    )


def test_walk_model_files_skips_reserved_and_rejects_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "model"
    (root / ".cache" / "huggingface").mkdir(parents=True)
    (root / ".cache" / "huggingface" / "meta").write_text("x")
    (root / "pai-manifest.json").write_text("{}")
    (root / "config.json").write_text("{}")
    (root / "nested").mkdir()
    (root / "nested" / "tokenizer.json").write_text("{}")
    files = walk_model_files(root)
    assert [relative for relative, _ in files] == ["config.json", "nested/tokenizer.json"]

    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (root / "escape").symlink_to(outside)
    with pytest.raises(PathSafetyError):
        walk_model_files(root)


def test_directory_symlink_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "model"
    root.mkdir()
    (root / "config.json").write_text("{}")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "data").write_text("x")
    (root / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(PathSafetyError):
        walk_model_files(root)


def test_check_source_safety(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    assert check_source_safety(source) == source.resolve()

    file_source = tmp_path / "file.txt"
    file_source.write_text("x")
    with pytest.raises(ValidationError):
        check_source_safety(file_source)

    link = tmp_path / "source-link"
    link.symlink_to(source)
    with pytest.raises(PathSafetyError):
        check_source_safety(link)

    with pytest.raises(PathSafetyError):
        check_source_safety(Path("/"))
    with pytest.raises(PathSafetyError):
        check_source_safety(Path.home())
    with pytest.raises(ValidationError):
        check_source_safety(tmp_path / "missing")


def test_model_path_is_still_pure_helper(tmp_path: Path) -> None:
    assert model_path(tmp_path, "a/b", "main").is_relative_to(tmp_path)
