"""Export a registered model's canonical manifest for offline handoff.

The exported document is the same ``pai-manifest.json`` schema that a cache
directory carries.  Before writing it, the cache is checked for structural
consistency with the registry: identity, canonical hash, recorded size/count,
symlink safety, the on-disk file set, and per-file sizes.  A full checksum
rehash is intentionally left to ``model-cache verify``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings
from .errors import ManifestError, ModelNotFoundError, PathSafetyError, ValidationError
from .manifest import (
    MANIFEST_FILENAME,
    Manifest,
    manifest_bytes,
    manifest_dict,
    manifest_hash,
    read_manifest,
    validate_manifest_paths,
    write_manifest,
)
from .paths import assert_within, validate_model_id, validate_revision, walk_model_files
from .registry import ModelRecord, Registry
from .utils import format_bytes


@dataclass(frozen=True)
class ExportResult:
    model_id: str
    revision: str
    path: str
    output: str | None
    manifest_hash: str
    size_bytes: int
    file_count: int
    verified: bool
    complete: bool
    manifest: Manifest
    warnings: list[str] = field(default_factory=list)

    @property
    def size_human(self) -> str:
        return format_bytes(self.size_bytes)

    def manifest_bytes(self) -> bytes:
        return manifest_bytes(self.manifest)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "exported",
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "output": self.output,
            "manifest_hash": self.manifest_hash,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "file_count": self.file_count,
            "verified": self.verified,
            "complete": self.complete,
            "warnings": self.warnings,
            "manifest": manifest_dict(self.manifest),
        }


def export_manifest(
    registry: Registry,
    settings: Settings,
    model_id: str,
    revision: str = "main",
    *,
    output: Path | None = None,
) -> ExportResult:
    """Validate a cached model and return (or write) its manifest document."""

    model_id = validate_model_id(model_id)
    revision = validate_revision(revision)
    record = registry.get_model(model_id, revision)
    if record is None:
        raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")

    path = Path(record.path)
    assert_within(settings.cache_dir, path, label="registered model path")
    if path.is_symlink():
        raise ManifestError(f"refusing to export a symlinked model directory: {path}")
    if not path.is_dir():
        raise ManifestError(
            f"registered model directory is missing: {path}; "
            "the registry entry exists but the cache content does not"
        )

    manifest = _consistent_manifest(record, path)
    output_path: str | None = None
    if output is not None:
        target = output.expanduser()
        if target.is_dir():
            raise ValidationError(f"--output must be a file, not a directory: {target}")
        try:
            write_manifest(target, manifest)
        except OSError as exc:
            raise ManifestError(f"cannot write manifest to {target}: {exc}") from exc
        output_path = str(target)

    return ExportResult(
        model_id=manifest.model_id,
        revision=manifest.revision,
        path=str(path),
        output=output_path,
        manifest_hash=manifest_hash(manifest),
        size_bytes=manifest.size_bytes,
        file_count=len(manifest.files),
        verified=manifest.verified,
        complete=manifest.complete,
        warnings=list(manifest.warnings),
        manifest=manifest,
    )


def _consistent_manifest(record: ModelRecord, path: Path) -> Manifest:
    manifest = read_manifest(path / MANIFEST_FILENAME)
    identity = f"{record.model_id}@{record.revision}"
    if manifest.model_id != record.model_id or manifest.revision != record.revision:
        raise ManifestError(
            f"manifest identity {manifest.model_id}@{manifest.revision} "
            f"does not match the registry entry {identity}"
        )

    current_hash = manifest_hash(manifest)
    if current_hash != record.manifest_hash:
        raise ManifestError(
            f"manifest hash for {identity} does not match the registry "
            f"(cache {current_hash}, registry {record.manifest_hash}); "
            "run `model-cache verify` and re-import if the cache is damaged"
        )
    if manifest.size_bytes != record.size_bytes or len(manifest.files) != record.file_count:
        raise ManifestError(
            f"manifest size/file count for {identity} is inconsistent with the registry "
            f"(manifest {len(manifest.files)} files/{manifest.size_bytes} bytes, "
            f"registry {record.file_count} files/{record.size_bytes} bytes)"
        )

    try:
        validate_manifest_paths(path, manifest)
        actual_files = walk_model_files(path)
    except (ManifestError, PathSafetyError, OSError) as exc:
        raise ManifestError(f"cannot validate cached files for {identity}: {exc}") from exc

    expected = {item.path: item for item in manifest.files}
    actual_paths = {relative for relative, _ in actual_files}
    missing = sorted(set(expected) - actual_paths)
    if missing:
        raise ManifestError(
            f"manifest for {identity} lists files that are missing from the cache: "
            + ", ".join(missing[:5])
            + (f" (and {len(missing) - 5} more)" if len(missing) > 5 else "")
        )
    extra = sorted(actual_paths - set(expected))
    if extra:
        raise ManifestError(
            f"cache for {identity} contains files not listed in the manifest: "
            + ", ".join(extra[:5])
            + (f" (and {len(extra) - 5} more)" if len(extra) > 5 else "")
        )

    for relative, file_path in actual_files:
        expected_size = expected[relative].size_bytes
        try:
            actual_size = file_path.lstat().st_size
        except OSError as exc:
            raise ManifestError(f"cannot inspect {relative!r}: {exc}") from exc
        if actual_size != expected_size:
            raise ManifestError(
                f"file size differs from the manifest for {relative!r}: "
                f"manifest {expected_size}, cache {actual_size}"
            )
    return manifest
