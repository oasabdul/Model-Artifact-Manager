from __future__ import annotations

from pathlib import Path

import pytest

from model_artifact_manager.config import (
    LocalDestination,
    S3Destination,
    load_document,
    load_settings,
    render_destination,
)
from model_artifact_manager.errors import ConfigError, ValidationError


def _write_config(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


BASE = """
apiVersion: pai/v1
kind: ModelCacheConfig
metadata:
  name: test-cache
spec:
  cache_dir: ${TEST_CACHE}
  state_dir: ${TEST_STATE}
  quota_bytes: 5000
  free_space_reserve_bytes: 10
  lease_ttl_seconds: 120
  max_workers: 3
  destinations:
    - name: peer
      type: local
      path: ${TEST_PEER}
    - name: backup
      type: s3
      endpoint: ${TEST_ENDPOINT:-}
      bucket: models
      prefix: models
      region: us-east-1
"""


def test_config_interpolation_and_destinations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cache = tmp_path / "cache"
    state = tmp_path / "state"
    peer = tmp_path / "peer"
    monkeypatch.setenv("TEST_CACHE", str(cache))
    monkeypatch.setenv("TEST_STATE", str(state))
    monkeypatch.setenv("TEST_PEER", str(peer))
    config = _write_config(tmp_path / "config.yaml", BASE)
    settings = load_settings(config_path=config)
    assert settings.cache_dir == cache.resolve()
    assert settings.state_dir == state.resolve()
    assert settings.quota_bytes == 5000
    assert settings.free_space_reserve_bytes == 10
    assert settings.lease_ttl_seconds == 120
    assert settings.max_workers == 3
    assert settings.config_name == "test-cache"
    assert isinstance(settings.destinations["peer"], LocalDestination)
    assert isinstance(settings.destinations["backup"], S3Destination)
    assert settings.destinations["backup"].endpoint is None
    public = settings.public_dict()
    assert public["destinations"]
    serialized = str(public)
    assert "secret" not in serialized.lower()


def test_env_overrides_config_and_cli_overrides_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "config-cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "config-state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    config = _write_config(tmp_path / "config.yaml", BASE)
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "config-cache"))
    # Config values are used when no environment/config override for the final fields.
    monkeypatch.setenv("MODEL_CACHE_DIR", str(tmp_path / "env-cache"))
    monkeypatch.setenv("MODEL_CACHE_MAX_WORKERS", "5")
    settings = load_settings(config_path=config)
    assert settings.cache_dir == (tmp_path / "env-cache").resolve()
    assert settings.max_workers == 5
    cli = load_settings(
        config_path=config,
        cache_dir=tmp_path / "cli-cache",
        state_dir=tmp_path / "cli-state",
    )
    assert cli.cache_dir == (tmp_path / "cli-cache").resolve()
    assert cli.state_dir == (tmp_path / "cli-state").resolve()


def test_env_quota_zero_means_unlimited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    config = _write_config(tmp_path / "config.yaml", BASE)
    monkeypatch.setenv("MODEL_CACHE_QUOTA_BYTES", "0")
    assert load_settings(config_path=config).quota_bytes is None


def test_unknown_keys_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    text = BASE + "\n  unexpected_key: true\n"
    config = _write_config(tmp_path / "config.yaml", text)
    with pytest.raises(ConfigError):
        load_document(config)
    top = BASE.replace("metadata:\n", "unknown_top: 1\nmetadata:\n")
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "top.yaml", top))


def test_missing_interpolation_variable_is_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    config = _write_config(
        tmp_path / "config.yaml",
        BASE.replace("${TEST_PEER}", "${DOES_NOT_EXIST}"),
    )
    with pytest.raises(ConfigError, match="DOES_NOT_EXIST"):
        load_document(config)


def test_interpolation_default_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    config = _write_config(tmp_path / "config.yaml", BASE)
    document = load_document(config)
    assert document.spec.destinations[1].endpoint is None


def test_invalid_config_values(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    bad_quota = BASE.replace("quota_bytes: 5000", "quota_bytes: -1")
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "bad-quota.yaml", bad_quota))
    bad_worker = BASE.replace("max_workers: 3", "max_workers: 0")
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "bad-worker.yaml", bad_worker))
    bad_api = BASE.replace("pai/v1", "pai/v2")
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "bad-api.yaml", bad_api))


def test_secret_fields_rejected(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    text = BASE.replace("      prefix: models\n", "      prefix: models\n      secret_key: abc\n")
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "secret.yaml", text))


def test_duplicate_destinations_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    text = BASE.replace(
        "    - name: backup\n",
        "    - name: peer\n      type: local\n      path: /tmp/other\n    - name: backup\n",
    )
    with pytest.raises(ConfigError):
        load_document(_write_config(tmp_path / "duplicate.yaml", text))


def test_destination_rendering_has_no_secrets() -> None:
    local = LocalDestination(name="peer", type="local", path=Path("/mnt/models"))
    assert render_destination(local)["type"] == "local"
    s3 = S3Destination(
        name="backup",
        type="s3",
        endpoint="https://minio.example",
        bucket="models",
        prefix="pai",
        region="us-east-1",
    )
    rendered = render_destination(s3)
    assert rendered["bucket"] == "models"
    assert "secret" not in str(rendered).lower()
    assert "access" not in str(rendered).lower()


def test_settings_destination_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    settings = load_settings(config_path=_write_config(tmp_path / "config.yaml", BASE))
    assert settings.destination("peer").name == "peer"
    with pytest.raises(ValidationError):
        settings.destination("missing")


def test_quota_negative_environment_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    config = _write_config(tmp_path / "config.yaml", BASE)
    monkeypatch.setenv("MODEL_CACHE_QUOTA_BYTES", "-5")
    with pytest.raises(ConfigError):
        load_settings(config_path=config)


def test_required_config_missing(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(config_path=tmp_path / "missing.yaml")


def test_filesystem_root_state_dir_rejected(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="state_dir"):
        load_settings(cache_dir=tmp_path / "cache", state_dir=Path("/"))


def test_state_override_derives_cache_when_cache_not_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "config-state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    text = BASE.replace("  cache_dir: ${TEST_CACHE}\n", "")
    config = _write_config(tmp_path / "derived.yaml", text)
    settings = load_settings(config_path=config, state_dir=tmp_path / "cli-state")
    assert settings.state_dir == (tmp_path / "cli-state").resolve()
    assert settings.cache_dir == (tmp_path / "cli-state" / "models").resolve()


def test_s3_endpoint_credentials_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("TEST_CACHE", str(tmp_path / "cache"))
    monkeypatch.setenv("TEST_STATE", str(tmp_path / "state"))
    monkeypatch.setenv("TEST_PEER", str(tmp_path / "peer"))
    monkeypatch.setenv("TEST_ENDPOINT", "https://user:pass@minio.example")
    config = _write_config(tmp_path / "config.yaml", BASE)
    with pytest.raises(ConfigError):
        load_document(config)
