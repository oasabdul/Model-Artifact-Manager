"""YAML configuration, environment interpolation, and precedence.

Precedence is CLI flag > ``MODEL_CACHE_*`` environment variable > YAML > default.
Human-authored configuration is YAML with ``apiVersion: pai/v1`` and known keys
only; unknown keys are rejected.  Secrets are never accepted in YAML: S3
credentials come from boto3's environment/instance/profile chain, and Hugging
Face tokens come from ``HF_TOKEN`` or ``--token-file``.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic import ValidationError as PydanticValidationError

from .errors import ConfigError, ValidationError
from .paths import validate_destination_name
from .utils import canonical_json, parse_env_int

DEFAULT_STATE_DIR = Path("~/.local/share/pai/model-cache").expanduser()
DEFAULT_CONFIG_PATH = Path("~/.config/pai/model-cache.yaml").expanduser()
DEFAULT_FREE_SPACE_RESERVE = 1024**3
DEFAULT_LEASE_TTL_SECONDS = 86_400
DEFAULT_MAX_WORKERS = 8

_ENV_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def interpolate_env(text: str) -> str:
    """Expand ``${VAR}`` and ``${VAR:-default}`` in configuration text."""

    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        default = match.group(2)
        value = os.environ.get(name)
        if value is not None:
            return value
        if default is not None:
            return default
        raise ConfigError(
            f"configuration references environment variable {name} but it is not set"
        )

    return _ENV_RE.sub(replace, text)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ConfigMetadata(_StrictModel):
    name: str = Field(min_length=1)
    labels: dict[str, str] = Field(default_factory=dict)


class LocalDestination(_StrictModel):
    name: str
    type: Literal["local"] = "local"
    path: Path

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return validate_destination_name(value)

    @field_validator("path")
    @classmethod
    def _path(cls, value: Path) -> Path:
        expanded = value.expanduser()
        if not str(expanded):
            raise ValueError("local destination path must not be empty")
        return expanded


class S3Destination(_StrictModel):
    name: str
    type: Literal["s3"] = "s3"
    endpoint: str | None = None
    bucket: str
    prefix: str = "models"
    region: str | None = None
    profile: str | None = None

    @field_validator("name")
    @classmethod
    def _name(cls, value: str) -> str:
        return validate_destination_name(value)

    @field_validator("bucket")
    @classmethod
    def _bucket(cls, value: str) -> str:
        bucket = value.strip()
        if not bucket:
            raise ValueError("S3 bucket must not be empty")
        if "/" in bucket or "\\" in bucket:
            raise ValueError("S3 bucket must not contain path separators")
        return bucket

    @field_validator("endpoint")
    @classmethod
    def _endpoint(cls, value: str | None) -> str | None:
        if value is None:
            return None
        endpoint = value.strip()
        if not endpoint:
            return None
        candidate = endpoint if "://" in endpoint else "//" + endpoint
        parsed = urlsplit(candidate)
        if parsed.username or parsed.password or "@" in endpoint:
            raise ValueError("S3 endpoint must not contain embedded credentials")
        if parsed.query or parsed.fragment:
            raise ValueError("S3 endpoint must not contain query or fragment credentials")
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("S3 endpoint must be an http(s) URL with a host")
        return endpoint

    @field_validator("prefix")
    @classmethod
    def _prefix(cls, value: str) -> str:
        prefix = value.strip().strip("/")
        parts = prefix.split("/") if prefix else []
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("S3 prefix must not contain empty, '.' or '..' segments")
        return prefix

    @field_validator("profile")
    @classmethod
    def _profile(cls, value: str | None) -> str | None:
        if value is None:
            return None
        profile = value.strip()
        return profile or None


Destination = Annotated[LocalDestination | S3Destination, Field(discriminator="type")]


class ModelCacheSpec(_StrictModel):
    cache_dir: Path | None = None
    state_dir: Path | None = None
    quota_bytes: int | None = Field(default=None, ge=0)
    free_space_reserve_bytes: int = Field(default=DEFAULT_FREE_SPACE_RESERVE, ge=0)
    lease_ttl_seconds: int = Field(default=DEFAULT_LEASE_TTL_SECONDS, gt=0)
    max_workers: int = Field(default=DEFAULT_MAX_WORKERS, ge=1, le=64)
    destinations: list[Destination] = Field(default_factory=list)

    @field_validator("cache_dir", "state_dir")
    @classmethod
    def _expand_path(cls, value: Path | None) -> Path | None:
        return value.expanduser() if value is not None else None

    @model_validator(mode="after")
    def _unique_destinations(self) -> ModelCacheSpec:
        names = [destination.name for destination in self.destinations]
        duplicates = {name for name in names if names.count(name) > 1}
        if duplicates:
            raise ValueError(f"duplicate destination names: {', '.join(sorted(duplicates))}")
        return self


class ModelCacheDocument(_StrictModel):
    apiVersion: Literal["pai/v1"]
    kind: Literal["ModelCacheConfig"]
    metadata: ConfigMetadata
    spec: ModelCacheSpec = Field(default_factory=ModelCacheSpec)


@dataclass(frozen=True)
class Settings:
    cache_dir: Path
    state_dir: Path
    quota_bytes: int | None
    free_space_reserve_bytes: int
    lease_ttl_seconds: int
    max_workers: int
    destinations: dict[str, LocalDestination | S3Destination] = field(default_factory=dict)
    config_path: Path | None = None
    config_name: str = "defaults"

    @property
    def registry_path(self) -> Path:
        return self.state_dir / "registry.db"

    def destination(self, name: str) -> LocalDestination | S3Destination:
        key = validate_destination_name(name)
        try:
            return self.destinations[key]
        except KeyError as exc:
            available = ", ".join(sorted(self.destinations)) or "none configured"
            raise ValidationError(
                f"unknown destination {name!r}; available: {available}"
            ) from exc

    def public_dict(self) -> dict[str, Any]:
        return {
            "config_path": str(self.config_path) if self.config_path else None,
            "config_name": self.config_name,
            "cache_dir": str(self.cache_dir),
            "state_dir": str(self.state_dir),
            "registry_path": str(self.registry_path),
            "quota_bytes": self.quota_bytes,
            "free_space_reserve_bytes": self.free_space_reserve_bytes,
            "lease_ttl_seconds": self.lease_ttl_seconds,
            "max_workers": self.max_workers,
            "destinations": [
                render_destination(destination)
                for destination in sorted(self.destinations.values(), key=lambda d: d.name)
            ],
        }


def render_destination(destination: LocalDestination | S3Destination) -> dict[str, object]:
    """Render a destination without credentials (credentials are never stored)."""

    if isinstance(destination, LocalDestination):
        return {"name": destination.name, "type": "local", "path": str(destination.path)}
    return {
        "name": destination.name,
        "type": "s3",
        "endpoint": destination.endpoint,
        "bucket": destination.bucket,
        "prefix": destination.prefix,
        "region": destination.region,
        "profile": destination.profile,
    }


def destination_config_json(destination: LocalDestination | S3Destination) -> str:
    return canonical_json(render_destination(destination))


def _config_path(explicit: Path | None) -> tuple[Path | None, bool]:
    if explicit is not None:
        return explicit.expanduser(), True
    for variable in ("MODEL_CACHE_CONFIG_FILE", "PAI_CONFIG_FILE"):
        value = os.environ.get(variable)
        if value:
            return Path(value).expanduser(), True
    if DEFAULT_CONFIG_PATH.exists():
        return DEFAULT_CONFIG_PATH, False
    return None, False


def load_document(path: Path) -> ModelCacheDocument:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"configuration file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read configuration file {path}: {exc}") from exc
    interpolated = interpolate_env(text)
    try:
        payload = yaml.safe_load(interpolated)
    except yaml.YAMLError as exc:
        raise ConfigError(f"configuration file {path} is not valid YAML: {exc}") from exc
    if payload is None:
        raise ConfigError(f"configuration file {path} is empty")
    if not isinstance(payload, dict):
        raise ConfigError(f"configuration file {path} must contain a YAML mapping")
    try:
        return ModelCacheDocument.model_validate(payload)
    except PydanticValidationError as exc:
        details = []
        for error in exc.errors(include_input=False, include_url=False):
            location = ".".join(str(part) for part in error.get("loc", ()))
            details.append(f"{location}: {error.get('msg', 'invalid value')}")
        raise ConfigError(
            f"configuration file {path} failed validation: " + "; ".join(details)
        ) from exc
    except Exception as exc:
        raise ConfigError(f"configuration file {path} failed validation: {exc}") from exc


def _normalize_root_path(value: Path) -> Path:
    expanded = value.expanduser()
    if not expanded.is_absolute():
        expanded = Path.cwd() / expanded
    return expanded.resolve()


def load_settings(
    *,
    config_path: Path | None = None,
    cache_dir: Path | None = None,
    state_dir: Path | None = None,
) -> Settings:
    path, required = _config_path(config_path)
    document: ModelCacheDocument | None = None
    if path is not None:
        if required or path.exists():
            document = load_document(path)
        elif path == DEFAULT_CONFIG_PATH:
            document = None
    spec = document.spec if document else ModelCacheSpec()

    config_state = spec.state_dir or DEFAULT_STATE_DIR
    quota = spec.quota_bytes
    reserve = spec.free_space_reserve_bytes
    ttl = spec.lease_ttl_seconds
    workers = spec.max_workers

    env_state = os.environ.get("MODEL_CACHE_STATE_DIR")
    if env_state:
        config_state = Path(env_state).expanduser()
    if state_dir is not None:
        config_state = state_dir
    state = _normalize_root_path(config_state)

    cache_value = spec.cache_dir
    env_cache = os.environ.get("MODEL_CACHE_DIR")
    if env_cache:
        cache_value = Path(env_cache).expanduser()
    if cache_dir is not None:
        cache_value = cache_dir
    cache = _normalize_root_path(cache_value if cache_value is not None else state / "models")

    env_quota = parse_env_int(
        "MODEL_CACHE_QUOTA_BYTES", os.environ.get("MODEL_CACHE_QUOTA_BYTES")
    )
    if env_quota is not None:
        quota = None if env_quota == 0 else env_quota
    env_reserve = parse_env_int(
        "MODEL_CACHE_FREE_SPACE_RESERVE_BYTES",
        os.environ.get("MODEL_CACHE_FREE_SPACE_RESERVE_BYTES"),
    )
    if env_reserve is not None:
        reserve = env_reserve
    env_ttl = parse_env_int(
        "MODEL_CACHE_LEASE_TTL_SECONDS", os.environ.get("MODEL_CACHE_LEASE_TTL_SECONDS")
    )
    if env_ttl is not None:
        ttl = env_ttl
    env_workers = parse_env_int(
        "MODEL_CACHE_MAX_WORKERS", os.environ.get("MODEL_CACHE_MAX_WORKERS")
    )
    if env_workers is not None:
        workers = env_workers

    quota = None if quota in (0, None) else quota
    if quota is not None and quota < 0:
        raise ConfigError("quota_bytes must be non-negative")
    if reserve < 0:
        raise ConfigError("free_space_reserve_bytes must be non-negative")
    if ttl <= 0:
        raise ConfigError("lease_ttl_seconds must be positive")
    if workers < 1 or workers > 64:
        raise ConfigError("max_workers must be between 1 and 64")

    if cache == Path(cache.anchor):
        raise ConfigError("cache_dir must not be the filesystem root")
    if state == Path(state.anchor):
        raise ConfigError("state_dir must not be the filesystem root")
    destinations = {destination.name: destination for destination in spec.destinations}
    config_name = document.metadata.name if document else "defaults"
    return Settings(
        cache_dir=cache,
        state_dir=state,
        quota_bytes=quota,
        free_space_reserve_bytes=reserve,
        lease_ttl_seconds=ttl,
        max_workers=workers,
        destinations=destinations,
        config_path=path if document else None,
        config_name=config_name,
    )
