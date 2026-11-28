from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from model_artifact_manager.checksums import compare_checksum, sha256_file, sha256_text
from model_artifact_manager.errors import ChecksumMismatchError


def test_sha256_file(tmp_path: Path) -> None:
    path = tmp_path / "data.bin"
    payload = b"hello model artifact\n" * 1000
    path.write_bytes(payload)
    assert sha256_file(path) == hashlib.sha256(payload).hexdigest()


def test_sha256_text() -> None:
    assert sha256_text("abc") == hashlib.sha256(b"abc").hexdigest()


def test_compare_checksum_success(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"payload")
    expected = hashlib.sha256(b"payload").hexdigest()
    assert compare_checksum(path, expected) == expected


def test_compare_checksum_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"payload")
    with pytest.raises(ChecksumMismatchError) as excinfo:
        compare_checksum(path, "0" * 64, relative="file")
    assert excinfo.value.path == "file"
    assert excinfo.value.expected == "0" * 64


def test_missing_checksum_does_not_claim_verification(tmp_path: Path) -> None:
    path = tmp_path / "file"
    path.write_bytes(b"payload")
    assert compare_checksum(path, None) is None
