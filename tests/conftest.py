"""Shared pytest fixtures. No fixture performs network I/O."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from model_artifact_manager import config as config_module
from model_artifact_manager.config import LocalDestination, Settings
from model_artifact_manager.service import ModelCache
from tests.support import FakeHubSource, FakeS3Client, make_model_fixture

_ENV_VARS = (
    "HF_TOKEN",
    "HUGGING_FACE_HUB_TOKEN",
    "PAI_CONFIG_FILE",
    "MODEL_CACHE_CONFIG_FILE",
    "MODEL_CACHE_DIR",
    "MODEL_CACHE_STATE_DIR",
    "MODEL_CACHE_QUOTA_BYTES",
    "MODEL_CACHE_FREE_SPACE_RESERVE_BYTES",
    "MODEL_CACHE_LEASE_TTL_SECONDS",
    "MODEL_CACHE_MAX_WORKERS",
    "MODEL_CACHE_LEASE_OWNER",
    "S3_ENDPOINT",
    "S3_BUCKET",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "S3_SESSION_TOKEN",
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
)


@pytest.fixture(autouse=True)
def isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in _ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    # Prevent a developer's real ~/.config/pai/model-cache.yaml from affecting tests.
    monkeypatch.setattr(config_module, "DEFAULT_CONFIG_PATH", tmp_path / "no-such-config.yaml")


@pytest.fixture
def fixture_model(tmp_path: Path) -> Path:
    return make_model_fixture(tmp_path / "fixture-model")


@pytest.fixture
def pickle_model(tmp_path: Path) -> Path:
    return make_model_fixture(tmp_path / "pickle-model", include_pickle=True)


@pytest.fixture
def fake_source(fixture_model: Path) -> FakeHubSource:
    return FakeHubSource(fixture_model)


@pytest.fixture
def settings_factory(tmp_path: Path) -> Callable[..., Settings]:
    counter = {"value": 0}

    def make(
        *,
        destinations: dict[str, Any] | None = None,
        quota_bytes: int | None = 1024**3,
        free_space_reserve_bytes: int = 0,
        lease_ttl_seconds: int = 3600,
        max_workers: int = 4,
        cache_dir: Path | None = None,
        state_dir: Path | None = None,
    ) -> Settings:
        counter["value"] += 1
        suffix = counter["value"]
        peer = tmp_path / f"peer-{suffix}"
        destination_map = destinations
        if destination_map is None:
            destination_map = {
                "peer": LocalDestination(name="peer", type="local", path=peer)
            }
        return Settings(
            cache_dir=cache_dir or (tmp_path / f"cache-{suffix}"),
            state_dir=state_dir or (tmp_path / f"state-{suffix}"),
            quota_bytes=quota_bytes,
            free_space_reserve_bytes=free_space_reserve_bytes,
            lease_ttl_seconds=lease_ttl_seconds,
            max_workers=max_workers,
            destinations=destination_map,
        )

    return make


@pytest.fixture
def manager_factory(fake_source: FakeHubSource) -> Callable[..., ModelCache]:
    def make(settings: Settings, source: Any = None) -> ModelCache:
        return ModelCache(settings, source=source or fake_source)

    return make


@pytest.fixture
def fake_s3() -> FakeS3Client:
    return FakeS3Client()
