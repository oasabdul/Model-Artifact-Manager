"""High-level service facade used by the CLI, demo, and tests."""

from __future__ import annotations

import getpass
import os
import socket
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .config import Settings
from .distribute import DistributionResult, S3Client, distribute_model
from .download import DownloadResult, download_model
from .errors import (
    LeaseActiveError,
    ManifestError,
    ModelNotFoundError,
    PathSafetyError,
    RegistryError,
    ValidationError,
)
from .exporter import ExportResult
from .exporter import export_manifest as export_model_manifest
from .fsops import move_to_trash, purge_trash
from .importer import ImportResult, import_model
from .locks import model_lock, registry_lock
from .manifest import MANIFEST_FILENAME, Manifest, manifest_hash, read_manifest
from .paths import (
    assert_within,
    validate_model_id,
    validate_revision,
)
from .registry import LeaseRecord, ModelRecord, Registry
from .source import HuggingFaceSource, ModelSource, ProgressCallback
from .storage import StorageReport, disk_free, storage_report
from .utils import (
    format_bytes,
    isoformat_z,
    parse_datetime,
    utcnow,
    utcnow_iso,
)
from .verify import VerifyResult, verify_model


def default_owner() -> str:
    configured = os.environ.get("MODEL_CACHE_LEASE_OWNER")
    if configured and configured.strip():
        return validated_owner(configured)
    try:
        user = getpass.getuser()
    except (KeyError, OSError):
        user = "unknown"
    return validated_owner(f"{user}@{socket.gethostname()}")


def validated_owner(owner: str) -> str:
    text = owner.strip()
    if not text:
        raise ValidationError("lease owner must not be empty")
    if len(text) > 200:
        raise ValidationError("lease owner must be at most 200 characters")
    if any(ord(character) < 32 for character in text):
        raise ValidationError("lease owner must not contain control characters")
    return text


@dataclass(frozen=True)
class PruneModel:
    model_id: str
    revision: str
    path: str
    size_bytes: int
    file_count: int
    last_accessed_at: str
    reason: str
    lease_owners: list[str] = field(default_factory=list)

    @property
    def size_human(self) -> str:
        return format_bytes(self.size_bytes)

    def as_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "file_count": self.file_count,
            "last_accessed_at": self.last_accessed_at,
            "reason": self.reason,
            "lease_owners": self.lease_owners,
        }


@dataclass
class PruneResult:
    dry_run: bool
    max_age_days: int
    candidates: list[PruneModel] = field(default_factory=list)
    blocked: list[dict[str, object]] = field(default_factory=list)
    expired_leases: list[dict[str, object]] = field(default_factory=list)
    deleted: list[dict[str, object]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": "dry_run" if self.dry_run else "completed",
            "dry_run": self.dry_run,
            "max_age_days": self.max_age_days,
            "candidates": [candidate.as_dict() for candidate in self.candidates],
            "blocked": self.blocked,
            "expired_leases": self.expired_leases,
            "deleted": self.deleted,
            "errors": self.errors,
        }


@dataclass
class RemoveResult:
    status: Literal["dry_run", "removed"]
    model_id: str
    revision: str
    path: str
    size_bytes: int
    file_count: int
    path_existed: bool
    leases: list[dict[str, object]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    forced: bool = False

    @property
    def size_human(self) -> str:
        return format_bytes(self.size_bytes)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "file_count": self.file_count,
            "path_existed": self.path_existed,
            "leases": self.leases,
            "warnings": self.warnings,
            "forced": self.forced,
        }


class ModelCache:
    def __init__(
        self,
        settings: Settings,
        *,
        source: ModelSource | None = None,
        registry: Registry | None = None,
    ) -> None:
        self.settings = settings
        self.registry = registry or Registry(settings.registry_path)
        self.registry.initialize()
        self.source: ModelSource = source or HuggingFaceSource()

    def download(
        self,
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
        return download_model(
            self.registry,
            self.settings,
            self.source,
            model_id,
            revision,
            token=token,
            allow_patterns=allow_patterns,
            ignore_patterns=ignore_patterns,
            max_workers=max_workers,
            dry_run=dry_run,
            force=force,
            replace=replace,
            progress=progress,
        )

    def list_models(self) -> dict[str, Any]:
        now = utcnow()
        heartbeat_cutoff = isoformat_z(
            now - timedelta(seconds=self.settings.lease_ttl_seconds)
        )
        models: list[dict[str, object]] = []
        total_bytes = 0
        unused: list[str] = []
        unused_cutoff = now - timedelta(days=30)
        for record in self.registry.list_models():
            path = Path(record.path)
            path_exists = path.is_dir()
            leases = self.registry.list_leases(record.model_id, record.revision)
            active = [lease for lease in leases if lease.heartbeat_at >= heartbeat_cutoff]
            stale = [lease for lease in leases if lease.heartbeat_at < heartbeat_cutoff]
            manifest_info = self._manifest_info(record, path, path_exists)
            try:
                last_accessed = parse_datetime(record.last_accessed_at)
            except ValueError:
                last_accessed = datetime.min.replace(tzinfo=UTC)
            is_unused = not leases and last_accessed < unused_cutoff
            if is_unused:
                unused.append(f"{record.model_id}@{record.revision}")
            total_bytes += record.size_bytes
            models.append(
                {
                    "model_id": record.model_id,
                    "revision": record.revision,
                    "source": record.source,
                    "path": record.path,
                    "path_exists": path_exists,
                    "size_bytes": record.size_bytes,
                    "size_human": format_bytes(record.size_bytes),
                    "file_count": record.file_count,
                    "license": record.license,
                    "status": record.status,
                    "verified": manifest_info.get("verified"),
                    "manifest_hash_match": manifest_info.get("manifest_hash_match"),
                    "manifest_error": manifest_info.get("manifest_error"),
                    "last_verified_at": record.last_verified_at,
                    "last_accessed_at": record.last_accessed_at,
                    "active_leases": len(active),
                    "stale_leases": len(stale),
                    "lease_owners": sorted(lease.owner for lease in leases),
                    "unused": is_unused,
                }
            )
        free = disk_free(self.settings.cache_dir)
        return {
            "cache_dir": str(self.settings.cache_dir),
            "state_dir": str(self.settings.state_dir),
            "quota_bytes": self.settings.quota_bytes,
            "free_space_bytes": free,
            "free_space_human": format_bytes(free),
            "lease_ttl_seconds": self.settings.lease_ttl_seconds,
            "total_models": len(models),
            "total_bytes": total_bytes,
            "total_size_human": format_bytes(total_bytes),
            "unused_models": unused,
            "models": models,
        }

    def _manifest_info(
        self, record: ModelRecord, path: Path, path_exists: bool
    ) -> dict[str, object]:
        info: dict[str, object] = {
            "verified": None,
            "manifest_hash_match": None,
            "manifest_error": None,
        }
        if not path_exists:
            return info
        try:
            assert_within(self.settings.cache_dir, path, label="registered model path")
            manifest = read_manifest(path / MANIFEST_FILENAME)
            if not find_manifest_identity(manifest, record):
                raise ManifestError("manifest identity does not match registry")
            current_hash = manifest_hash(manifest)
            info["verified"] = manifest.verified
            info["unverified_files"] = sum(1 for item in manifest.files if not item.verified)
            info["manifest_hash_match"] = current_hash == record.manifest_hash
            info["warnings"] = list(manifest.warnings)
            info["complete"] = manifest.complete
            info["allow_patterns"] = manifest.allow_patterns
            info["ignore_patterns"] = manifest.ignore_patterns
        except (ManifestError, PathSafetyError, OSError) as exc:
            info["manifest_error"] = str(exc)
        return info

    def inspect(self, model_id: str, revision: str = "main") -> dict[str, Any]:
        model_id = validate_model_id(model_id)
        revision = validate_revision(revision)
        record = self.registry.get_model(model_id, revision)
        if record is None:
            raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
        now = utcnow()
        heartbeat_cutoff = isoformat_z(
            now - timedelta(seconds=self.settings.lease_ttl_seconds)
        )
        path = Path(record.path)
        path_exists = path.is_dir()
        manifest_info = self._manifest_info(record, path, path_exists)
        leases = self.registry.list_leases(model_id, revision)
        lease_views = [
            {
                "owner": lease.owner,
                "acquired_at": lease.acquired_at,
                "heartbeat_at": lease.heartbeat_at,
                "active": lease.heartbeat_at >= heartbeat_cutoff,
                "stale": lease.heartbeat_at < heartbeat_cutoff,
            }
            for lease in leases
        ]
        usage = [
            {
                "action": item.action,
                "at": item.at,
                "detail": item.detail,
            }
            for item in self.registry.recent_usage(model_id, revision, limit=10)
        ]
        return {
            "model_id": record.model_id,
            "revision": record.revision,
            "source": record.source,
            "path": record.path,
            "path_exists": path_exists,
            "size_bytes": record.size_bytes,
            "size_human": format_bytes(record.size_bytes),
            "file_count": record.file_count,
            "license": record.license,
            "status": record.status,
            "downloaded_at": record.downloaded_at,
            "last_verified_at": record.last_verified_at,
            "last_accessed_at": record.last_accessed_at,
            "manifest_hash": record.manifest_hash,
            "manifest_hash_match": manifest_info.get("manifest_hash_match"),
            "manifest_error": manifest_info.get("manifest_error"),
            "verified": manifest_info.get("verified"),
            "unverified_files": manifest_info.get("unverified_files"),
            "complete": manifest_info.get("complete"),
            "allow_patterns": manifest_info.get("allow_patterns"),
            "ignore_patterns": manifest_info.get("ignore_patterns"),
            "warnings": manifest_info.get("warnings", []),
            "leases": lease_views,
            "recent_usage": usage,
        }

    def export_manifest(
        self,
        model_id: str,
        revision: str = "main",
        *,
        output: Path | None = None,
    ) -> ExportResult:
        return export_model_manifest(
            self.registry,
            self.settings,
            model_id,
            revision,
            output=output,
        )

    def verify(
        self,
        model_id: str,
        revision: str = "main",
        *,
        sample: int | None = None,
    ) -> VerifyResult:
        return verify_model(
            self.registry,
            self.settings,
            model_id,
            revision,
            sample=sample,
        )

    def storage(self, *, max_age_days: int = 30) -> StorageReport:
        return storage_report(
            self.registry,
            self.settings,
            max_age_days=max_age_days,
        )

    def distribute(
        self,
        model_id: str,
        revision: str,
        destination: str,
        *,
        dry_run: bool = False,
        replace: bool = False,
        s3_client: S3Client | None = None,
    ) -> DistributionResult:
        return distribute_model(
            self.registry,
            self.settings,
            model_id,
            revision,
            destination,
            dry_run=dry_run,
            replace=replace,
            s3_client=s3_client,
        )

    def import_model(
        self,
        source: Path,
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
        return import_model(
            self.registry,
            self.settings,
            source,
            model_id,
            revision,
            move=move,
            replace=replace,
            dry_run=dry_run,
            manifest_path=manifest_path,
            verify_checksums=verify_checksums,
            license=license,
        )

    def mark_in_use(
        self,
        model_id: str,
        revision: str = "main",
        *,
        owner: str | None = None,
    ) -> dict[str, Any]:
        model_id = validate_model_id(model_id)
        revision = validate_revision(revision)
        record = self.registry.get_model(model_id, revision)
        if record is None:
            raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
        lease_owner = validated_owner(owner) if owner else default_owner()
        now = utcnow_iso()
        with registry_lock(self.settings.state_dir):
            lease = self.registry.acquire_lease(
                model_id, revision, lease_owner, at=now
            )
            self.registry.touch_accessed(model_id, revision, now)
            self.registry.record_usage(
                model_id,
                revision,
                "lease_acquired",
                at=now,
                detail={"owner": lease_owner},
            )
        return {
            "status": "leased",
            "model_id": model_id,
            "revision": revision,
            "owner": lease.owner,
            "acquired_at": lease.acquired_at,
            "heartbeat_at": lease.heartbeat_at,
            "lease_ttl_seconds": self.settings.lease_ttl_seconds,
        }

    def release(
        self,
        model_id: str,
        revision: str = "main",
        *,
        owner: str | None = None,
    ) -> dict[str, Any]:
        model_id = validate_model_id(model_id)
        revision = validate_revision(revision)
        record = self.registry.get_model(model_id, revision)
        if record is None:
            raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
        lease_owner = validated_owner(owner) if owner else default_owner()
        now = utcnow_iso()
        with registry_lock(self.settings.state_dir):
            removed = self.registry.release_lease(model_id, revision, lease_owner)
            remaining = self.registry.list_leases(model_id, revision)
            self.registry.record_usage(
                model_id,
                revision,
                "lease_released",
                at=now,
                detail={"owner": lease_owner, "removed": removed},
            )
        return {
            "status": "released" if removed else "no_lease",
            "model_id": model_id,
            "revision": revision,
            "owner": lease_owner,
            "removed": removed,
            "remaining_leases": [lease.owner for lease in remaining],
        }

    def remove(
        self,
        model_id: str,
        revision: str = "main",
        *,
        dry_run: bool = False,
        yes: bool = False,
        force: bool = False,
    ) -> RemoveResult:
        model_id = validate_model_id(model_id)
        revision = validate_revision(revision)
        if not dry_run and not yes:
            raise ValidationError("removal requires --yes")
        with model_lock(self.settings.state_dir, model_id, revision):
            record = self.registry.get_model(model_id, revision)
            if record is None:
                raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
            path = Path(record.path)
            path_exists = path.exists() or path.is_symlink()
            if path_exists:
                assert_within(self.settings.cache_dir, path, label="registered model path")
                if path.is_symlink():
                    raise PathSafetyError(f"refusing to delete a symlinked model path: {path}")
            leases = self.registry.list_leases(model_id, revision)
            lease_views: list[dict[str, object]] = [
                {"owner": lease.owner, "heartbeat_at": lease.heartbeat_at}
                for lease in leases
            ]
            warnings: list[str] = []
            forced = False
            if leases:
                if not force:
                    if dry_run:
                        warnings.append(
                            "removal will be refused unless the lease is released "
                            "or --force is used"
                        )
                    else:
                        owners = ", ".join(sorted(lease.owner for lease in leases))
                        raise LeaseActiveError(
                            f"model is leased by: {owners}; release the lease first or use --force"
                        )
                else:
                    forced = True
                    warnings.append(
                        "WARNING: --force overrides active leases for this model"
                    )
            if dry_run:
                return RemoveResult(
                    status="dry_run",
                    model_id=model_id,
                    revision=revision,
                    path=str(path),
                    size_bytes=record.size_bytes,
                    file_count=record.file_count,
                    path_existed=path_exists,
                    leases=lease_views,
                    warnings=warnings,
                    forced=forced,
                )
            detail: dict[str, object] = {
                "path": str(path),
                "bytes": record.size_bytes,
                "files": record.file_count,
                "leases": [lease.owner for lease in leases],
                "forced": forced,
            }
            trash = self._delete_locked(
                record.model_id,
                record.revision,
                path,
                path_exists,
                action="removed",
                detail=detail,
                force=force,
            )
            purge_trash(trash)
        return RemoveResult(
            status="removed",
            model_id=model_id,
            revision=revision,
            path=str(path),
            size_bytes=record.size_bytes,
            file_count=record.file_count,
            path_existed=path_exists,
            leases=lease_views,
            warnings=warnings,
            forced=forced,
        )

    def _delete_locked(
        self,
        model_id: str,
        revision: str,
        path: Path,
        path_exists: bool,
        *,
        action: str,
        detail: dict[str, object],
        force: bool,
    ) -> Path | None:
        """Delete path+registry row. Caller holds the model lock."""

        with registry_lock(self.settings.state_dir):
            record = self.registry.get_model(model_id, revision)
            if record is None:
                raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
            leases = self.registry.list_leases(model_id, revision)
            if leases and not force:
                owners = ", ".join(sorted(lease.owner for lease in leases))
                raise LeaseActiveError(
                    f"model is leased by: {owners}; release the lease first or use --force"
                )
            trash: Path | None = None
            if path_exists:
                trash = move_to_trash(path, self.settings.cache_dir, label=f"{model_id}@{revision}")
            try:
                deleted = self.registry.delete_model(model_id, revision)
                if not deleted:
                    raise RegistryError("registry row disappeared during deletion")
                self.registry.record_usage(
                    model_id,
                    revision,
                    action,
                    at=utcnow_iso(),
                    detail=detail,
                )
            except Exception:
                if trash is not None and trash.exists() and not path.exists():
                    try:
                        path.parent.mkdir(parents=True, exist_ok=True)
                        os.rename(trash, path)
                    except OSError:
                        pass
                raise
        return trash

    def prune(
        self,
        *,
        max_age_days: int = 30,
        dry_run: bool = False,
        yes: bool = False,
        expire_leases: bool = False,
    ) -> PruneResult:
        if max_age_days < 0:
            raise ValidationError("--max-age-days must be non-negative")
        if not dry_run and not yes:
            raise ValidationError("pruning requires --yes")
        now = utcnow()
        cutoff = now - timedelta(days=max_age_days)
        heartbeat_cutoff = isoformat_z(
            now - timedelta(seconds=self.settings.lease_ttl_seconds)
        )
        result = PruneResult(dry_run=dry_run, max_age_days=max_age_days)
        candidates: list[tuple[ModelRecord, list[LeaseRecord], list[LeaseRecord]]] = []
        for record in self.registry.list_models():
            try:
                last_accessed = parse_datetime(record.last_accessed_at)
            except ValueError:
                last_accessed = datetime.min.replace(tzinfo=UTC)
            leases = self.registry.list_leases(record.model_id, record.revision)
            active = [lease for lease in leases if lease.heartbeat_at >= heartbeat_cutoff]
            stale = [lease for lease in leases if lease.heartbeat_at < heartbeat_cutoff]
            owners = sorted(lease.owner for lease in leases)
            if active:
                result.blocked.append(
                    {
                        "model_id": record.model_id,
                        "revision": record.revision,
                        "reason": "active lease: " + ", ".join(lease.owner for lease in active),
                        "lease_owners": owners,
                    }
                )
                continue
            if stale and not expire_leases:
                result.blocked.append(
                    {
                        "model_id": record.model_id,
                        "revision": record.revision,
                        "reason": "stale lease: " + ", ".join(lease.owner for lease in stale)
                        + " (use --expire-leases)",
                        "lease_owners": owners,
                    }
                )
                continue
            if last_accessed >= cutoff:
                result.blocked.append(
                    {
                        "model_id": record.model_id,
                        "revision": record.revision,
                        "reason": f"last accessed {record.last_accessed_at}; newer than cutoff",
                        "lease_owners": owners,
                    }
                )
                continue
            reason = f"not accessed since {record.last_accessed_at} (>{max_age_days} days)"
            if stale:
                reason += "; expires stale lease"
            model = PruneModel(
                model_id=record.model_id,
                revision=record.revision,
                path=record.path,
                size_bytes=record.size_bytes,
                file_count=record.file_count,
                last_accessed_at=record.last_accessed_at,
                reason=reason,
                lease_owners=owners,
            )
            result.candidates.append(model)
            candidates.append((record, stale, active))
            if dry_run and stale:
                for lease in stale:
                    result.expired_leases.append(
                        {
                            "model_id": record.model_id,
                            "revision": record.revision,
                            "owner": lease.owner,
                            "heartbeat_at": lease.heartbeat_at,
                        }
                    )

        if dry_run:
            return result

        for record, stale_candidates, _ in candidates:
            model_id = record.model_id
            revision = record.revision
            try:
                with model_lock(self.settings.state_dir, model_id, revision):
                    with registry_lock(self.settings.state_dir):
                        fresh = self.registry.get_model(model_id, revision)
                        if fresh is None:
                            continue
                        leases = self.registry.list_leases(model_id, revision)
                        active_now = [
                            lease
                            for lease in leases
                            if lease.heartbeat_at >= heartbeat_cutoff
                        ]
                        if active_now:
                            result.blocked.append(
                                {
                                    "model_id": model_id,
                                    "revision": revision,
                                    "reason": "active lease appeared during prune: "
                                    + ", ".join(lease.owner for lease in active_now),
                                }
                            )
                            continue
                        if expire_leases:
                            expired = self.registry.expire_stale_leases(
                                model_id,
                                revision,
                                before=heartbeat_cutoff,
                            )
                            for lease in expired:
                                result.expired_leases.append(
                                    {
                                        "model_id": model_id,
                                        "revision": revision,
                                        "owner": lease.owner,
                                        "heartbeat_at": lease.heartbeat_at,
                                    }
                                )
                                self.registry.record_usage(
                                    model_id,
                                    revision,
                                    "lease_expired",
                                    at=utcnow_iso(),
                                    detail={"owner": lease.owner},
                                )
                        leases = self.registry.list_leases(model_id, revision)
                        if leases:
                            result.blocked.append(
                                {
                                    "model_id": model_id,
                                    "revision": revision,
                                    "reason": "lease appeared during prune: "
                                    + ", ".join(lease.owner for lease in leases),
                                }
                            )
                            continue
                        try:
                            last_accessed = parse_datetime(fresh.last_accessed_at)
                        except ValueError:
                            last_accessed = datetime.min.replace(tzinfo=UTC)
                        if last_accessed >= cutoff:
                            result.blocked.append(
                                {
                                    "model_id": model_id,
                                    "revision": revision,
                                    "reason": "model was accessed during prune; skipped",
                                }
                            )
                            continue
                        path = Path(fresh.path)
                        path_exists = path.exists() or path.is_symlink()
                        if path_exists:
                            assert_within(
                                self.settings.cache_dir,
                                path,
                                label="registered model path",
                            )
                            if path.is_symlink():
                                raise PathSafetyError(
                                    f"refusing to delete symlinked model path: {path}"
                                )
                        trash = move_to_trash(
                            path,
                            self.settings.cache_dir,
                            label=f"{model_id}@{revision}",
                        ) if path_exists else None
                        try:
                            deleted = self.registry.delete_model(model_id, revision)
                            if not deleted:
                                raise RegistryError("registry row disappeared during prune")
                            self.registry.record_usage(
                                model_id,
                                revision,
                                "pruned",
                                at=utcnow_iso(),
                                detail={
                                    "bytes": fresh.size_bytes,
                                    "files": fresh.file_count,
                                    "expired_leases": [
                                        lease.owner for lease in stale_candidates
                                    ],
                                },
                            )
                        except Exception:
                            if trash is not None and trash.exists() and not path.exists():
                                try:
                                    os.rename(trash, path)
                                except OSError:
                                    pass
                            raise
                    purge_trash(trash)
                    result.deleted.append(
                        {
                            "model_id": model_id,
                            "revision": revision,
                            "path": fresh.path,
                            "size_bytes": fresh.size_bytes,
                            "size_human": format_bytes(fresh.size_bytes),
                            "file_count": fresh.file_count,
                        }
                    )
            except Exception as exc:
                result.errors.append(
                    f"{model_id}@{revision}: {exc}"
                )
        return result


def find_manifest_identity(manifest: Manifest, record: ModelRecord) -> bool:
    return manifest.model_id == record.model_id and manifest.revision == record.revision
