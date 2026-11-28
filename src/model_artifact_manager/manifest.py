"""The on-disk ``pai-manifest.json`` schema and atomic I/O.

Schema version 1 intentionally distinguishes "checksum was available and
matched" from "only size could be checked".  A file is never marked verified
unless a SHA-256 exists for it, and the manifest-level ``verified`` flag is true
only when every file has a matched checksum.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_serializer,
    field_validator,
    model_validator,
)

from .checksums import sha256_text
from .errors import ManifestError, PathSafetyError
from .paths import (
    ensure_no_symlinks,
    resolve_manifest_path,
    validate_model_id,
    validate_relative_path,
    validate_revision,
)
from .utils import (
    atomic_write_text,
    canonical_json,
    ensure_directory,
    isoformat_z,
    utcnow,
)

MANIFEST_FILENAME = "pai-manifest.json"
_SCHEMA_VERSION = "1"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

ChecksumSource = Literal[
    "hf_lfs_sha256",
    "hf_metadata_sha256",
    "supplied_manifest",
    "local_import",
    "none",
]


class ManifestFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    path: str
    size_bytes: int = Field(ge=0)
    sha256: str | None = None
    verified: bool = False
    checksum_source: ChecksumSource = "none"

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        try:
            return validate_relative_path(value)
        except PathSafetyError as exc:
            raise ValueError(str(exc)) from exc

    @field_validator("sha256")
    @classmethod
    def _validate_sha256(cls, value: str | None) -> str | None:
        if value is None:
            return None
        lowered = value.lower()
        if not _SHA256_RE.fullmatch(lowered):
            raise ValueError("sha256 must be 64 lowercase hexadecimal characters")
        return lowered

    @model_validator(mode="after")
    def _verified_requires_checksum(self) -> ManifestFile:
        if self.verified and self.sha256 is None:
            raise ValueError(f"file {self.path!r} claims verification without a sha256")
        if self.sha256 is None and self.checksum_source != "none":
            raise ValueError(
                f"file {self.path!r} has checksum_source={self.checksum_source!r} "
                "but no sha256"
            )
        return self


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: Literal["1"] = "1"
    model_id: str
    revision: str
    source: Literal["huggingface", "import"]
    created_at: datetime
    license: str | None = None
    size_bytes: int = Field(ge=0)
    files: list[ManifestFile] = Field(min_length=1)
    verified: bool = False
    resolved_revision: str | None = None
    warnings: list[str] = Field(default_factory=list)
    allow_patterns: list[str] | None = None
    ignore_patterns: list[str] | None = None
    complete: bool = True

    @field_validator("model_id")
    @classmethod
    def _validate_model_id(cls, value: str) -> str:
        return validate_model_id(value)

    @field_validator("revision")
    @classmethod
    def _validate_revision(cls, value: str) -> str:
        return validate_revision(value)

    @field_validator("created_at")
    @classmethod
    def _validate_created_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("created_at must include a timezone")
        return value

    @field_serializer("created_at")
    def _serialize_created_at(self, value: datetime) -> str:
        return isoformat_z(value)

    @field_validator("files")
    @classmethod
    def _validate_files(cls, value: list[ManifestFile]) -> list[ManifestFile]:
        paths = [item.path for item in value]
        if len(paths) != len(set(paths)):
            raise ValueError("manifest contains duplicate file paths")
        return sorted(value, key=lambda item: item.path)

    @model_validator(mode="after")
    def _cross_field_invariants(self) -> Manifest:
        expected_size = sum(item.size_bytes for item in self.files)
        if self.size_bytes != expected_size:
            raise ValueError(
                f"size_bytes={self.size_bytes} does not match file total {expected_size}"
            )
        if self.verified:
            if not self.files:
                raise ValueError("an empty manifest cannot be verified")
            missing = [item.path for item in self.files if not item.verified or item.sha256 is None]
            if missing:
                raise ValueError(
                    "manifest claims verified=true but unverified files exist: "
                    + ", ".join(missing[:5])
                )
        if self.complete and (self.allow_patterns or self.ignore_patterns):
            raise ValueError(
                "complete=true cannot be combined with allow/ignore patterns"
            )
        return self


def build_manifest(
    *,
    model_id: str,
    revision: str,
    source: Literal["huggingface", "import"],
    files: list[ManifestFile],
    license: str | None = None,
    resolved_revision: str | None = None,
    warnings: list[str] | None = None,
    created_at: datetime | None = None,
    allow_patterns: list[str] | None = None,
    ignore_patterns: list[str] | None = None,
    complete: bool = True,
) -> Manifest:
    return Manifest(
        model_id=model_id,
        revision=revision,
        source=source,
        created_at=created_at or utcnow(),
        license=license,
        size_bytes=sum(item.size_bytes for item in files),
        files=files,
        verified=bool(files) and all(item.verified and item.sha256 for item in files),
        resolved_revision=resolved_revision,
        warnings=list(warnings or []),
        allow_patterns=list(allow_patterns) if allow_patterns else None,
        ignore_patterns=list(ignore_patterns) if ignore_patterns else None,
        complete=complete,
    )


def manifest_dict(manifest: Manifest) -> dict[str, object]:
    return manifest.model_dump(mode="json")


def manifest_hash(manifest: Manifest) -> str:
    """SHA-256 of canonical JSON (includes null checksums, timestamps, warnings)."""

    return sha256_text(canonical_json(manifest_dict(manifest)))


def manifest_bytes(manifest: Manifest) -> bytes:
    return (json.dumps(manifest_dict(manifest), indent=2, ensure_ascii=False) + "\n").encode(
        "utf-8"
    )


def write_manifest(path: Path, manifest: Manifest) -> str:
    ensure_directory(path.parent)
    atomic_write_text(path, manifest_bytes(manifest).decode("utf-8"), mode=0o600)
    return manifest_hash(manifest)


def read_manifest(path: Path) -> Manifest:
    try:
        info = path.lstat()
    except FileNotFoundError as exc:
        raise ManifestError(f"manifest not found: {path}") from exc
    except OSError as exc:
        raise ManifestError(f"cannot inspect manifest {path}: {exc}") from exc
    if os.path.islink(path):
        raise ManifestError(f"refusing to read symlinked manifest: {path}")
    if not os.path.isfile(path):
        raise ManifestError(f"manifest is not a regular file: {path}")
    del info
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest {path} is not valid JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise ManifestError(f"manifest {path} must contain a JSON object")
    try:
        return Manifest.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError and ValueError
        raise ManifestError(f"manifest {path} failed validation: {exc}") from exc


def load_manifest_for_model(model_dir: Path, *, model_id: str, revision: str) -> Manifest:
    manifest = read_manifest(model_dir / MANIFEST_FILENAME)
    if manifest.model_id != model_id or manifest.revision != revision:
        raise ManifestError(
            f"manifest identity mismatch: {manifest.model_id}@{manifest.revision} "
            f"does not match {model_id}@{revision}"
        )
    return manifest


def validate_manifest_paths(model_dir: Path, manifest: Manifest) -> None:
    for item in manifest.files:
        try:
            path = resolve_manifest_path(model_dir, item.path)
            ensure_no_symlinks(model_dir, path)
        except PathSafetyError as exc:
            raise ManifestError(str(exc)) from exc
        except OSError as exc:
            raise ManifestError(f"cannot validate {item.path!r}: {exc}") from exc
