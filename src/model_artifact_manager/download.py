"""Validated, resumable, quota-aware model downloads."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, cast

from .checksums import sha256_file
from .config import Settings
from .errors import (
    ChecksumMismatchError,
    ConflictError,
    ManifestError,
    ModelCacheError,
    PathSafetyError,
    SourceError,
)
from .fsops import promote_staging, remove_backup, rollback_promotion
from .locks import model_lock, registry_lock
from .manifest import (
    MANIFEST_FILENAME,
    ChecksumSource,
    Manifest,
    ManifestFile,
    build_manifest,
    manifest_hash,
    read_manifest,
    write_manifest,
)
from .paths import (
    safe_model_path,
    staging_path,
    unsafe_format_warnings,
    validate_model_id,
    validate_revision,
    walk_model_files,
)
from .records import record_from_manifest
from .redact import redact_text
from .registry import Registry
from .source import ModelSource, ProgressCallback, RemoteFile, RemoteModel, select_files
from .storage import CapacityGuard, check_capacity
from .utils import (
    atomic_write_text,
    directory_size,
    ensure_directory,
    format_bytes,
    fsync_directory,
    safe_rmtree,
    utcnow_iso,
)

INCOMPLETE_MARKER = ".incomplete"


@dataclass(frozen=True)
class DownloadPlan:
    model_id: str
    revision: str
    target_path: str
    staging_path: str
    total_files: int
    total_bytes: int
    remaining_bytes: int
    resumed: bool
    license: str | None
    resolved_revision: str | None
    files: list[RemoteFile] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "revision": self.revision,
            "target_path": self.target_path,
            "staging_path": self.staging_path,
            "total_files": self.total_files,
            "total_bytes": self.total_bytes,
            "total_human": format_bytes(self.total_bytes),
            "remaining_bytes": self.remaining_bytes,
            "resumed": self.resumed,
            "license": self.license,
            "resolved_revision": self.resolved_revision,
            "files": [
                {
                    "path": item.path,
                    "size_bytes": item.size_bytes,
                    "sha256": item.sha256,
                    "checksum_source": item.checksum_source,
                }
                for item in self.files
            ],
        }


@dataclass
class DownloadResult:
    status: Literal["downloaded", "already_present", "dry_run"]
    model_id: str
    revision: str
    path: str
    size_bytes: int
    file_count: int
    verified: bool
    unverified_files: int
    manifest_hash: str | None
    resumed: bool
    replaced_manifest_hash: str | None = None
    warnings: list[str] = field(default_factory=list)
    plan: DownloadPlan | None = None

    def as_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "file_count": self.file_count,
            "verified": self.verified,
            "unverified_files": self.unverified_files,
            "manifest_hash": self.manifest_hash,
            "resumed": self.resumed,
            "replaced_manifest_hash": self.replaced_manifest_hash,
            "warnings": self.warnings,
        }
        if self.plan is not None:
            payload["plan"] = self.plan.as_dict()
        return payload


@dataclass(frozen=True)
class DuplicateCheck:
    valid: bool
    manifest: Manifest | None = None
    reason: str = ""


def _marker_path(staging: Path) -> Path:
    return staging / INCOMPLETE_MARKER


def _read_marker(staging: Path) -> dict[str, object]:
    path = _marker_path(staging)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _write_marker(staging: Path, payload: dict[str, object]) -> None:
    ensure_directory(staging)
    try:
        atomic_write_text(
            _marker_path(staging),
            json.dumps(payload, indent=2, sort_keys=True) + "\n",
            mode=0o600,
        )
    except OSError as exc:
        raise SourceError(f"cannot write incomplete-download marker in {staging}: {exc}") from exc


def _is_duplicate(
    registry: Registry,
    target: Path,
    model_id: str,
    revision: str,
    *,
    allow_patterns: list[str] | None,
    ignore_patterns: list[str] | None,
) -> DuplicateCheck:
    record = registry.get_model(model_id, revision)
    if record is None:
        return DuplicateCheck(False, reason="not registered")
    if Path(record.path).resolve() != target.resolve():
        return DuplicateCheck(False, reason="registry points at a different path")
    if not target.is_dir():
        return DuplicateCheck(False, reason="registered path is missing")
    manifest_file = target / MANIFEST_FILENAME
    try:
        manifest = read_manifest(manifest_file)
    except ManifestError as exc:
        return DuplicateCheck(False, reason=f"manifest is invalid: {exc}")
    if manifest.model_id != model_id or manifest.revision != revision:
        return DuplicateCheck(False, reason="manifest identity does not match")
    requested_selection = (
        tuple(sorted(allow_patterns or [])),
        tuple(sorted(ignore_patterns or [])),
        not allow_patterns and not ignore_patterns,
    )
    stored_selection = (
        tuple(sorted(manifest.allow_patterns or [])),
        tuple(sorted(manifest.ignore_patterns or [])),
        manifest.complete,
    )
    if requested_selection != stored_selection:
        return DuplicateCheck(
            False,
            reason="downloaded file selection differs (allow/ignore patterns)",
        )
    try:
        current_hash = manifest_hash(manifest)
    except Exception as exc:
        return DuplicateCheck(False, reason=f"cannot hash manifest: {exc}")
    if current_hash != record.manifest_hash:
        return DuplicateCheck(False, reason="manifest hash differs from registry")
    try:
        actual_files = walk_model_files(target)
    except Exception as exc:
        return DuplicateCheck(False, reason=str(exc))
    expected = {item.path: item for item in manifest.files}
    if set(expected) != {relative for relative, _ in actual_files}:
        return DuplicateCheck(False, reason="on-disk file set differs from manifest")
    for relative, path in actual_files:
        expected_file = expected[relative]
        try:
            info = path.lstat()
        except OSError as exc:
            return DuplicateCheck(False, reason=f"cannot stat {relative}: {exc}")
        if info.st_size != expected_file.size_bytes:
            return DuplicateCheck(False, reason=f"size mismatch for {relative}")
    return DuplicateCheck(True, manifest=manifest)


def download_model(
    registry: Registry,
    settings: Settings,
    source: ModelSource,
    model_id: str,
    revision: str = "main",
    *,
    token: str | None = None,
    allow_patterns: list[str] | None = None,
    ignore_patterns: list[str] | None = None,
    max_workers: int | None = None,
    dry_run: bool = False,
    force: bool = False,
    replace: bool = False,
    progress: ProgressCallback | None = None,
) -> DownloadResult:
    model_id = validate_model_id(model_id)
    revision = validate_revision(revision)
    target = safe_model_path(settings.cache_dir, model_id, revision)
    staging = staging_path(settings.cache_dir, model_id, revision)
    workers = max_workers or settings.max_workers
    if workers < 1 or workers > 64:
        raise SourceError("max workers must be between 1 and 64")

    with model_lock(settings.state_dir, model_id, revision):
        if target.is_symlink():
            raise PathSafetyError(f"refusing to use a symlinked model path: {target}")
        if staging.is_symlink() or (staging.exists() and not staging.is_dir()):
            raise PathSafetyError(f"refusing to use unsafe download staging: {staging}")
        duplicate = _is_duplicate(
            registry,
            target,
            model_id,
            revision,
            allow_patterns=allow_patterns,
            ignore_patterns=ignore_patterns,
        )
        if duplicate.valid and not force:
            manifest = duplicate.manifest
            assert manifest is not None
            now = utcnow_iso()
            with registry_lock(settings.state_dir):
                registry.touch_accessed(model_id, revision, now)
                registry.record_usage(
                    model_id,
                    revision,
                    "download_present",
                    at=now,
                    detail={"path": str(target)},
                )
            try:
                (target / INCOMPLETE_MARKER).unlink(missing_ok=True)
            except OSError:
                pass
            result = DownloadResult(
                status="already_present",
                model_id=model_id,
                revision=revision,
                path=str(target),
                size_bytes=manifest.size_bytes,
                file_count=len(manifest.files),
                verified=manifest.verified,
                unverified_files=sum(1 for item in manifest.files if not item.verified),
                manifest_hash=manifest_hash(manifest),
                resumed=False,
                warnings=list(manifest.warnings),
            )
            if progress is not None:
                progress({"event": "download.skipped", **result.as_dict()})
            return result

        if target.exists() and not replace:
            detail = duplicate.reason or "an existing directory is not a valid registered model"
            raise ConflictError(
                f"refusing to overwrite existing model path {target} ({detail}); "
                "inspect it, then use --replace to back it up and replace it"
            )

        try:
            remote = source.metadata(model_id, revision, token=token)
        except ModelCacheError as exc:
            raise SourceError(redact_text(str(exc))) from exc
        except Exception as exc:
            raise SourceError(
                f"Hugging Face metadata request failed for {model_id}@{revision}: "
                f"{redact_text(str(exc))}"
            ) from exc
        selected = select_files(
            remote.files,
            allow_patterns=allow_patterns,
            ignore_patterns=ignore_patterns,
        )
        if not selected:
            raise SourceError(
                "no files matched the allow/ignore patterns for "
                f"{model_id}@{revision}"
            )
        total_bytes = sum(item.size_bytes for item in selected)
        staging_bytes = directory_size(staging) if staging.exists() else 0
        remaining = max(0, total_bytes - staging_bytes)
        resumed = staging.exists() and any(staging.iterdir())
        plan = DownloadPlan(
            model_id=model_id,
            revision=revision,
            target_path=str(target),
            staging_path=str(staging),
            total_files=len(selected),
            total_bytes=total_bytes,
            remaining_bytes=remaining,
            resumed=resumed,
            license=remote.license,
            resolved_revision=remote.resolved_revision,
            files=selected,
        )
        if dry_run:
            check_capacity(settings, remaining)
            if progress is not None:
                progress({"event": "download.dry_run", **plan.as_dict()})
            return DownloadResult(
                status="dry_run",
                model_id=model_id,
                revision=revision,
                path=str(target),
                size_bytes=total_bytes,
                file_count=len(selected),
                verified=False,
                unverified_files=sum(1 for item in selected if item.sha256 is None),
                manifest_hash=None,
                resumed=resumed,
                warnings=unsafe_format_warnings([item.path for item in selected]),
                plan=plan,
            )

        check_capacity(settings, remaining)
        ensure_directory(staging.parent, mode=0o755)
        previous_marker = _read_marker(staging)
        raw_attempts = previous_marker.get("attempts", 0)
        try:
            attempts = (
                int(raw_attempts)
                if isinstance(raw_attempts, (int, str))
                else 0
            ) + 1
        except ValueError:
            attempts = 1
        started_at = str(previous_marker.get("started_at") or utcnow_iso())
        marker: dict[str, object] = {
            "schema_version": "1",
            "model_id": model_id,
            "revision": revision,
            "started_at": started_at,
            "updated_at": utcnow_iso(),
            "attempts": attempts,
            "last_error": None,
            "target_path": str(target),
        }
        _write_marker(staging, marker)
        if progress is not None:
            progress({"event": "download.planned", **plan.as_dict()})
            progress({"event": "download.started", "model_id": model_id, "revision": revision})

        guard = CapacityGuard(settings)
        try:
            source.download(
                model_id,
                revision,
                staging,
                allow_patterns=allow_patterns,
                ignore_patterns=ignore_patterns,
                max_workers=workers,
                token=token,
                progress=progress,
                guard=guard,
            )
            if progress is not None:
                progress(
                    {
                        "event": "download.verifying",
                        "model_id": model_id,
                        "revision": revision,
                        "files": len(selected),
                    }
                )
            manifest = _verify_and_manifest(
                staging,
                remote,
                selected,
                model_id=model_id,
                revision=revision,
                allow_patterns=allow_patterns,
                ignore_patterns=ignore_patterns,
                progress=progress,
            )
            check_capacity(settings, 0)
        except ModelCacheError as exc:
            marker["updated_at"] = utcnow_iso()
            marker["last_error"] = redact_text(str(exc))
            try:
                _write_marker(staging, marker)
            except ModelCacheError:
                pass
            exc.args = (
                f"{redact_text(str(exc))} Resumable staging state is at {staging}.",
            )
            raise
        except Exception as exc:
            marker["updated_at"] = utcnow_iso()
            marker["last_error"] = redact_text(str(exc))
            try:
                _write_marker(staging, marker)
            except ModelCacheError:
                pass
            raise SourceError(
                f"download failed for {model_id}@{revision}: {redact_text(str(exc))}. "
                f"Resumable staging state is at {staging}"
            ) from exc

        try:
            write_manifest(staging / MANIFEST_FILENAME, manifest)
            safe_rmtree(staging / ".cache")
            fsync_directory(staging)
        except Exception as exc:
            marker["updated_at"] = utcnow_iso()
            marker["last_error"] = redact_text(str(exc))
            try:
                _write_marker(staging, marker)
            except ModelCacheError:
                pass
            if isinstance(exc, ModelCacheError):
                exc.args = (
                    f"{redact_text(str(exc))} Resumable staging state is at {staging}.",
                )
                raise
            raise SourceError(
                f"finalizing download for {model_id}@{revision} failed: "
                f"{redact_text(str(exc))}. Resumable staging state is at {staging}."
            ) from exc

        old_manifest_hash: str | None = None
        if target.exists():
            try:
                old_manifest = read_manifest(target / MANIFEST_FILENAME)
                old_manifest_hash = manifest_hash(old_manifest)
            except ManifestError:
                old_manifest_hash = None
        label = f"{model_id.replace('/', '__')}@{revision}"
        try:
            backup = promote_staging(
                staging,
                target,
                settings.cache_dir,
                label=label,
            )
        except Exception as exc:
            marker["updated_at"] = utcnow_iso()
            marker["last_error"] = redact_text(str(exc))
            if staging.is_dir():
                try:
                    _write_marker(staging, marker)
                except ModelCacheError:
                    pass
            raise SourceError(
                f"promoting download for {model_id}@{revision} failed: "
                f"{redact_text(str(exc))}. Staging was retained at {staging}."
            ) from exc
        try:
            now = utcnow_iso()
            record, files = record_from_manifest(
                manifest,
                target,
                accessed_at=now,
                verified_at=now if manifest.verified else None,
            )
            with registry_lock(settings.state_dir):
                registry.upsert_model(record, files)
                registry.record_usage(
                    model_id,
                    revision,
                    "downloaded",
                    at=now,
                    detail={
                        "bytes": manifest.size_bytes,
                        "files": len(manifest.files),
                        "verified": manifest.verified,
                        "resumed": resumed,
                        "replaced_manifest_hash": old_manifest_hash,
                    },
                )
        except Exception as exc:
            rollback_promotion(target, backup, staging)
            marker["updated_at"] = utcnow_iso()
            marker["last_error"] = redact_text(str(exc))
            if staging.is_dir():
                try:
                    _write_marker(staging, marker)
                except ModelCacheError:
                    pass
            raise
        try:
            _marker_path(target).unlink(missing_ok=True)
            fsync_directory(target)
        except OSError:
            pass
        remove_backup(backup)
        unverified = sum(1 for item in manifest.files if not item.verified)
        warnings = list(manifest.warnings)
        result = DownloadResult(
            status="downloaded",
            model_id=model_id,
            revision=revision,
            path=str(target),
            size_bytes=manifest.size_bytes,
            file_count=len(manifest.files),
            verified=manifest.verified,
            unverified_files=unverified,
            manifest_hash=manifest_hash(manifest),
            resumed=resumed,
            replaced_manifest_hash=old_manifest_hash,
            warnings=warnings,
            plan=plan,
        )
        if progress is not None:
            progress({"event": "download.completed", **result.as_dict()})
        return result


def _verify_and_manifest(
    staging: Path,
    remote: RemoteModel,
    selected: list[RemoteFile],
    *,
    model_id: str,
    revision: str,
    allow_patterns: list[str] | None,
    ignore_patterns: list[str] | None,
    progress: ProgressCallback | None,
) -> Manifest:
    try:
        actual_files = walk_model_files(staging)
    except Exception as exc:
        raise SourceError(f"download produced an unsafe or unreadable directory: {exc}") from exc
    expected = {item.path: item for item in selected}
    actual = dict(actual_files)
    missing = sorted(set(expected) - set(actual))
    if missing:
        raise SourceError(
            "download completed but expected files are missing: " + ", ".join(missing[:5])
        )
    unexpected = sorted(set(actual) - set(expected))
    for relative in unexpected:
        try:
            (staging / relative).unlink()
        except OSError as exc:
            raise SourceError(
                f"cannot remove unexpected staging file {relative!r}: {exc}"
            ) from exc
    entries: list[ManifestFile] = []
    actual_files = [
        (relative, path) for relative, path in actual_files if relative in expected
    ]
    n_files = len(actual_files)
    for index, (relative, path) in enumerate(actual_files, start=1):
        info = path.lstat()
        meta = expected[relative]
        if info.st_size != meta.size_bytes:
            try:
                path.unlink()
            except OSError:
                pass
            raise ChecksumMismatchError(
                f"size mismatch for {relative}: expected {meta.size_bytes}, got {info.st_size}",
                path=relative,
            )
        try:
            path.chmod(0o644)
        except OSError:
            pass
        if meta.sha256 is not None:
            try:
                digest = sha256_file(path)
            except OSError as exc:
                raise SourceError(f"cannot hash {relative}: {exc}") from exc
            if digest.lower() != meta.sha256.lower():
                try:
                    path.unlink()
                except OSError:
                    pass
                raise ChecksumMismatchError(
                    f"checksum mismatch for {relative}: expected {meta.sha256}, got {digest}",
                    path=relative,
                    expected=meta.sha256,
                    actual=digest,
                )
            entries.append(
                ManifestFile(
                    path=relative,
                    size_bytes=info.st_size,
                    sha256=digest,
                    verified=True,
                    checksum_source=cast(ChecksumSource, meta.checksum_source),
                )
            )
        else:
            entries.append(
                ManifestFile(
                    path=relative,
                    size_bytes=info.st_size,
                    sha256=None,
                    verified=False,
                    checksum_source="none",
                )
            )
        if progress is not None and (index == n_files or index % 25 == 0):
            progress(
                {
                    "event": "download.hashed",
                    "completed": index,
                    "total": n_files,
                }
            )
    unverified = sum(1 for item in entries if not item.verified)
    warnings = unsafe_format_warnings([item.path for item in entries])
    if unexpected:
        warnings.append(
            f"{len(unexpected)} unexpected file(s) were removed from download staging"
        )
    if unverified:
        warnings.append(
            f"{unverified} file(s) have no source SHA-256; only sizes can be verified "
            "(checksum recorded as null)"
        )
    if allow_patterns or ignore_patterns:
        warnings.append(
            "partial file selection: subsequent full downloads require --replace"
        )
    return build_manifest(
        model_id=model_id,
        revision=revision,
        source="huggingface",
        files=entries,
        license=remote.license,
        resolved_revision=remote.resolved_revision,
        warnings=warnings,
        allow_patterns=allow_patterns,
        ignore_patterns=ignore_patterns,
        complete=not allow_patterns and not ignore_patterns,
    )
