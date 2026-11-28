from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.errors import ConfigError
from model_artifact_manager.redact import redact_data, redact_text, register_secret
from model_artifact_manager.tokens import read_token_file, resolve_token


def test_owner_only_token_file(tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text("hf_" + "b" * 30 + "\n")
    path.chmod(0o600)
    token = read_token_file(path)
    assert token.startswith("hf_")
    assert redact_text(token) == "<redacted>"
    assert resolve_token(path) == token


def test_token_file_permissions_are_enforced(tmp_path: Path) -> None:
    path = tmp_path / "token"
    path.write_text("hf_" + "c" * 30)
    path.chmod(0o644)
    with pytest.raises(ConfigError, match="mode"):
        read_token_file(path)


def test_token_file_symlink_rejected(tmp_path: Path) -> None:
    real = tmp_path / "real-token"
    real.write_text("hf_" + "d" * 30)
    real.chmod(0o600)
    link = tmp_path / "link-token"
    link.symlink_to(real)
    with pytest.raises(ConfigError, match="symlink"):
        read_token_file(link)


def test_token_file_empty_and_whitespace(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.write_text("")
    empty.chmod(0o600)
    with pytest.raises(ConfigError):
        read_token_file(empty)
    spaced = tmp_path / "spaced"
    spaced.write_text("two words")
    spaced.chmod(0o600)
    with pytest.raises(ConfigError):
        read_token_file(spaced)


def test_token_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HF_TOKEN", "hf_" + "e" * 30)
    token = resolve_token()
    assert token is not None
    assert token.startswith("hf_")


def test_redaction_of_registered_secret() -> None:
    secret = "custom-secret-value-1234567890"
    register_secret(secret)
    assert secret not in redact_text(f"failed with {secret} in message")


def test_common_token_patterns_are_redacted() -> None:
    fake_aws_key = "AKIA" + "ABCDEFGHIJKLMNOP"
    text = (
        "Authorization: Bearer abc.def.ghi\n"
        "token=hf_" + "f" * 30 + "\n"
        f"aws {fake_aws_key}\n"
        "url ?X-Amz-Signature=deadbeef&x=1"
    )
    redacted = redact_text(text)
    assert "abc.def.ghi" not in redacted
    assert "hf_" + "f" * 30 not in redacted
    assert fake_aws_key not in redacted
    assert "deadbeef" not in redacted


def test_redact_data_by_key() -> None:
    payload = {
        "token": "anything",
        "nested": {"secret_key": "value", "normal": "hf_" + "g" * 30},
        "list": [{"password": "xyz"}],
    }
    redacted = redact_data(payload)
    assert redacted["token"] == "<redacted>"
    assert redacted["nested"]["secret_key"] == "<redacted>"
    assert "hf_" + "g" * 30 not in str(redacted)
    assert redacted["list"][0]["password"] == "<redacted>"
