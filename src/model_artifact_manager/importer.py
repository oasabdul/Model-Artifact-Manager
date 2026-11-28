"""Offline/air-gapped model import with hashing and atomic promotion."""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .checksums import sha256_file
from .config import Settings
from .errors import (
    ChecksumMismatchError,
    ConflictError,
    ManifestError,
    ModelCacheError,
    PathSafetyError,
    ValidationError,
)
from .fsops import promote_staging, remove_backup, rollback_promotion
from .locks import model_lock, registry_lock
from .manifest import (
    MANIFEST_FILENAME,
    Manifest,
    ManifestFile,
    build_manifest,
    manifest_hash,
    read_manifest,
    validate_manifest_paths,
    write_manifest,
)
from .paths import (
    check_source_safety,
    looks_like_model_dir,
    revision_component,
    safe_model_path,
    unsafe_format_warnings,
    validate_model_id,
    validate_revision,
    walk_model_files,
)
from .records import record_from_manifest
from .registry import Registry
from .storage import check_capacity
from .utils import (
    ensure_directory,
    format_bytes,
    fsync_directory,
    safe_rmtree,
    utcnow_iso,
)

_COPY_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class PreparedFile:
    relative: str
    source: Path
    size_bytes: int
    computed_sha256: str
    manifest_sha256: str | None
    verified: bool
    checksum_source: str


@dataclass
class ImportResult:
    status: Literal["imported", "already_present", "dry_run"]
    model_id: str
    revision: str
    source_path: str
    target_path: str
    size_bytes: int
    file_count: int
    verified: bool
    unverified_files: int
    manifest_hash: str | None
    warnings: list[str] = field(default_factory=list)
    moved_requested: bool = False
    source_removed: bool = False
    move_error: str | None = None
    replaced_manifest_hash: str | None = None

    @property
    def size_human(self) -> str:
        return format_bytes(self.size_bytes)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "model_id": self.model_id,
            "revision": self.revision,
            "source_path": self.source_path,
            "target_path": self.target_path,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "file_count": self.file_count,
            "verified": self.verified,
            "unverified_files": self.unverified_files,
            "manifest_hash": self.manifest_hash,
            "warnings": self.warnings,
            "moved_requested": self.moved_requested,
            "source_removed": self.source_removed,
            "move_error": self.move_error,
            "replaced_manifest_hash": self.replaced_manifest_hash,
        }


def _prepared_from_source(
    files: list[tuple[str, Path]],
    supplied: Manifest | None,
) -> list[PreparedFile]:
    supplied_files = {item.path: item for item in supplied.files} if supplied else None
    if supplied_files is not None:
        actual = {relative for relative, _ in files}
        missing = sorted(set(supplied_files) - actual)
        extra = sorted(actual - set(supplied_files))
        if missing:
            raise ChecksumMismatchError(
                "supplied manifest lists files that are absent: " + ", ".join(missing[:5])
            )
        if extra:
            raise ChecksumMismatchError(
                "source contains files not listed in the supplied manifest: "
                + ", ".join(extra[:5])
            )
    prepared: list[PreparedFile] = []
    for relative, path in files:
        info = path.lstat()
        computed = sha256_file(path)
        if supplied_files is None:
            expected = computed
            verified = True
            checksum_source = "local_import"
        else:
            expected_file = supplied_files[relative]
            if info.st_size != expected_file.size_bytes:
                raise ChecksumMismatchError(
                    f"size mismatch for {relative}: manifest says "
                    f"{expected_file.size_bytes}, source has {info.st_size}",
                    path=relative,
                )
            if expected_file.sha256 is not None:
                if computed.lower() != expected_file.sha256.lower():
                    raise ChecksumMismatchError(
                        f"checksum mismatch for {relative}: expected "
                        f"{expected_file.sha256}, got {computed}",
                        path=relative,
                        expected=expected_file.sha256,
                        actual=computed,
                    )
                expected = computed
                verified = True
                checksum_source = "supplied_manifest"
            else:
                expected = None
                verified = False
                checksum_source = "none"
        prepared.append(
            PreparedFile(
                relative=relative,
                source=path,
                size_bytes=info.st_size,
                computed_sha256=computed,
                manifest_sha256=expected,
                verified=verified,
                checksum_source=checksum_source,
            )
        )
    return prepared


def _manifest_entries(prepared: list[PreparedFile]) -> list[ManifestFile]:
    return [
        ManifestFile(
            path=item.relative,
            size_bytes=item.size_bytes,
            sha256=item.manifest_sha256,
            verified=item.verified,
            checksum_source=item.checksum_source,  # type: ignore[arg-type]
        )
        for item in prepared
    ]


def _copy_with_hash(source: Path, destination: Path) -> str:
    ensure_directory(destination.parent)
    digest = hashlib.sha256()
    try:
        with source.open("rb") as reader, destination.open("wb") as writer:
            while True:
                chunk = reader.read(_COPY_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                writer.write(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        fsync_directory(destination.parent)
    except OSError as exc:
        raise ModelCacheError(f"cannot copy {source} to {destination}: {exc}") from exc
    try:
        destination.chmod(0o644)
    except OSError:
        pass
    return digest.hexdigest()


def _existing_duplicate(
    registry: Registry,
    target: Path,
    model_id: str,
    revision: str,
    prepared: list[PreparedFile],
) -> tuple[bool, Manifest | None, str]:
    if not target.exists():
        return False, None, "target does not exist"
    try:
        manifest = read_manifest(target / MANIFEST_FILENAME)
    except ManifestError as exc:
        return False, None, str(exc)
    if manifest.model_id != model_id or manifest.revision != revision:
        return False, None, "existing manifest belongs to a different model/revision"
    try:
        validate_manifest_paths(target, manifest)
        actual = walk_model_files(target)
    except (ManifestError, PathSafetyError, OSError) as exc:
        return False, None, str(exc)
    expected = {item.path: item for item in manifest.files}
    if set(expected) != {relative for relative, _ in actual}:
        return False, None, "existing file set differs from its manifest"
    source_entries = {item.relative: item for item in prepared}
    if set(source_entries) != set(expected):
        return False, None, "source file set differs from existing manifest"
    for relative, path in actual:
        existing = expected[relative]
        candidate = source_entries[relative]
        if (
            path.lstat().st_size != existing.size_bytes
            or existing.size_bytes != candidate.size_bytes
        ):
            return False, None, f"size differs for {relative}"
        if existing.sha256 is None or existing.sha256 != candidate.manifest_sha256:
            return False, None, f"checksum differs for {relative}"
    record = registry.get_model(model_id, revision)
    if record is None:
        return True, manifest, "existing content matches but was not registered"
    if Path(record.path).resolve() != target.resolve():
        return False, None, "registry points at a different path"
    if record.manifest_hash != manifest_hash(manifest):
        return False, None, "existing manifest hash differs from registry"
    return True, manifest, "already present"


def _register_existing(
    registry: Registry,
    settings: Settings,
    target: Path,
    manifest: Manifest,
    *,
    usage_action: str,
) -> None:
    now = utcnow_iso()
    record, files = record_from_manifest(
        manifest,
        target,
        accessed_at=now,
        verified_at=now if manifest.verified else None,
    )
    with registry_lock(settings.state_dir):
        registry.upsert_model(record, files)
        registry.touch_accessed(manifest.model_id, manifest.revision, now)
        registry.record_usage(
            manifest.model_id,
            manifest.revision,
            usage_action,
            at=now,
            detail={"path": str(target)},
        )


def import_model(
    registry: Registry,
    settings: Settings,
    source_path: Path,
    model_id: str,
    revision: str = "main",
    *,
    move: bool = False,
    replace: bool = False,
    dry_run: bool = False,
    manifest_path: Path | None = None,
    verify_checksums: bool = False,
    license: str | None = None,
) -> ImportResult:
    model_id = validate_model_id(model_id)
    revision = validate_revision(revision)
    if manifest_path is not None and not verify_checksums:
        raise ValidationError("--manifest requires --verify-checksums")
    if verify_checksums and manifest_path is None:
        raise ValidationError("--verify-checksums requires --manifest FILE")
    source = check_source_safety(source_path)
    target = safe_model_path(settings.cache_dir, model_id, revision)
    if target.is_symlink():
        raise PathSafetyError(f"refusing to use a symlinked import target: {target}")
    target_resolved = target.resolve()
    if source == target_resolved or target_resolved.is_relative_to(source):
        raise ValidationError("import target would be inside the source directory")
    if source.is_relative_to(target_resolved):
        raise ValidationError("source is inside the import target directory")
    if move and source.is_relative_to(settings.cache_dir.resolve()):
        raise ValidationError("refusing to move a source directory that is inside the cache")

    supplied: Manifest | None = None
    if manifest_path is not None:
        supplied = read_manifest(manifest_path.expanduser())
        if supplied.model_id != model_id or supplied.revision != revision:
            raise ManifestError(
                f"supplied manifest identity {supplied.model_id}@{supplied.revision} "
                f"does not match {model_id}@{revision}"
            )

    raw_files = walk_model_files(source)
    if supplied is not None:
        supplied_resolved = manifest_path.expanduser().resolve()  # type: ignore[union-attr]
        raw_files = [
            (relative, path)
            for relative, path in raw_files
            if path.resolve() != supplied_resolved
        ]
    if not raw_files:
        raise ValidationError("import source contains no model files")
    if not looks_like_model_dir(raw_files):
        raise ValidationError(
            "source does not look like a model directory (no config.json or weight files)"
        )

    with model_lock(settings.state_dir, model_id, revision):
        prepared = _prepared_from_source(raw_files, supplied)
        total_bytes = sum(item.size_bytes for item in prepared)
        warnings = unsafe_format_warnings([item.relative for item in prepared])
        unverified = sum(1 for item in prepared if not item.verified)
        if unverified:
            warnings.append(
                f"{unverified} file(s) have no checksum in the supplied manifest; "
                "only size integrity is recorded"
            )
        entries = _manifest_entries(prepared)
        imported_manifest = build_manifest(
            model_id=model_id,
            revision=revision,
            source="import",
            files=entries,
            license=license if license is not None else (supplied.license if supplied else None),
            warnings=warnings,
        )
        new_hash = manifest_hash(imported_manifest)
        duplicate, existing_manifest, duplicate_reason = _existing_duplicate(
            registry, target, model_id, revision, prepared
        )

        if duplicate and not replace:
            if existing_manifest is None:
                raise ConflictError(f"existing target is not usable: {duplicate_reason}")
            if not dry_run:
                _register_existing(
                    registry,
                    settings,
                    target,
                    existing_manifest,
                    usage_action="import_present",
                )
            return ImportResult(
                status="already_present",
                model_id=model_id,
                revision=revision,
                source_path=str(source),
                target_path=str(target),
                size_bytes=existing_manifest.size_bytes,
                file_count=len(existing_manifest.files),
                verified=existing_manifest.verified,
                unverified_files=sum(1 for item in existing_manifest.files if not item.verified),
                manifest_hash=manifest_hash(existing_manifest),
                warnings=list(existing_manifest.warnings),
                moved_requested=move,
            )

        if target.exists() and not replace:
            raise ConflictError(
                f"import target already exists: {target} ({duplicate_reason}); "
                "use --replace to back it up and replace it"
            )

        check_capacity(settings, total_bytes)

        old_manifest_hash: str | None = None
        if target.exists():
            try:
                old_manifest_hash = manifest_hash(read_manifest(target / MANIFEST_FILENAME))
            except ManifestError:
                old_manifest_hash = None

        if dry_run:
            return ImportResult(
                status="dry_run",
                model_id=model_id,
                revision=revision,
                source_path=str(source),
                target_path=str(target),
                size_bytes=total_bytes,
                file_count=len(prepared),
                verified=imported_manifest.verified,
                unverified_files=unverified,
                manifest_hash=new_hash,
                warnings=warnings,
                moved_requested=move,
                replaced_manifest_hash=old_manifest_hash,
            )

        ensure_directory(target.parent, mode=0o755)
        staging = target.parent / (
            f".{revision_component(revision)}.import-{uuid.uuid4().hex[:12]}"
        )
        try:
            for item in prepared:
                destination = staging / item.relative
                digest = _copy_with_hash(item.source, destination)
                if digest.lower() != item.computed_sha256.lower():
                    raise ChecksumMismatchError(
                        f"source changed while importing {item.relative}",
                        path=item.relative,
                        expected=item.computed_sha256,
                        actual=digest,
                    )
                if destination.stat().st_size != item.size_bytes:
                    raise ChecksumMismatchError(
                        f"copied size mismatch for {item.relative}",
                        path=item.relative,
                    )
            write_manifest(staging / MANIFEST_FILENAME, imported_manifest)
            fsync_directory(staging)
        except ModelCacheError:
            safe_rmtree(staging)
            raise
        except Exception as exc:
            safe_rmtree(staging)
            raise ModelCacheError(f"import failed: {exc}") from exc

        label = f"{model_id.replace('/', '__')}@{revision}"
        backup = promote_staging(staging, target, settings.cache_dir, label=label)
        try:
            now = utcnow_iso()
            record, files = record_from_manifest(
                imported_manifest,
                target,
                accessed_at=now,
                verified_at=now if imported_manifest.verified else None,
            )
            with registry_lock(settings.state_dir):
                registry.upsert_model(record, files)
                registry.record_usage(
                    model_id,
                    revision,
                    "imported",
                    at=now,
                    detail={
                        "bytes": imported_manifest.size_bytes,
                        "files": len(imported_manifest.files),
                        "verified": imported_manifest.verified,
                        "replaced_manifest_hash": old_manifest_hash,
                        "source": str(source),
                    },
                )
        except Exception:
            rollback_promotion(target, backup, staging)
            raise
        remove_backup(backup)

        source_removed = False
        move_error: str | None = None
        if move:
            try:
                safe_rmtree(source)
                source_removed = True
            except OSError as exc:
                move_error = f"model imported, but source could not be removed: {exc}"

        return ImportResult(
            status="imported",
            model_id=model_id,
            revision=revision,
            source_path=str(source),
            target_path=str(target),
            size_bytes=imported_manifest.size_bytes,
            file_count=len(imported_manifest.files),
            verified=imported_manifest.verified,
            unverified_files=unverified,
            manifest_hash=new_hash,
            warnings=warnings,
            moved_requested=move,
            source_removed=source_removed,
            move_error=move_error,
            replaced_manifest_hash=old_manifest_hash,
        )
