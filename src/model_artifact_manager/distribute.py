"""Local and S3 distribution adapters.

Local copies are hashed while writing and verified against the source
manifest.  S3 uploads use ``boto3`` (optional extra) with HEAD-based
skip/resume and metadata checksums.  Neither path stores or logs credentials.
"""

from __future__ import annotations

import hashlib
import mimetypes
import os
import shutil
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from .checksums import sha256_file
from .config import (
    LocalDestination,
    S3Destination,
    Settings,
    destination_config_json,
    render_destination,
)
from .errors import (
    ChecksumMismatchError,
    ConflictError,
    DistributionError,
    FreeSpaceError,
    ManifestError,
    ModelNotFoundError,
    PathSafetyError,
)
from .fsops import move_to_trash, purge_trash
from .locks import FileLock, model_lock, registry_lock
from .manifest import (
    MANIFEST_FILENAME,
    Manifest,
    manifest_hash,
    read_manifest,
    validate_manifest_paths,
)
from .paths import (
    assert_within,
    revision_component,
    safe_destination_path,
    validate_model_id,
    validate_revision,
    walk_model_files,
)
from .redact import redact_text, register_secret
from .registry import Registry
from .utils import (
    atomic_write_bytes,
    ensure_directory,
    format_bytes,
    fsync_directory,
    nearest_existing,
    safe_rmtree,
    utcnow_iso,
)

_COPY_CHUNK = 1024 * 1024


class S3Client(Protocol):
    def head_object(self, *, Bucket: str, Key: str) -> Mapping[str, Any]: ...

    def upload_file(
        self,
        Filename: str,
        Bucket: str,
        Key: str,
        ExtraArgs: Mapping[str, Any] | None = None,
    ) -> Any: ...


@dataclass(frozen=True)
class DistributionItem:
    path: str
    action: Literal["copy", "skip", "upload"]
    size_bytes: int
    sha256: str | None
    verified: bool
    reason: str = ""

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "action": self.action,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "verified": self.verified,
            "reason": self.reason,
        }


@dataclass
class DistributionResult:
    destination: str
    destination_type: str
    model_id: str
    revision: str
    target: str
    status: Literal["distributed", "dry_run"]
    files_transferred: int
    files_skipped: int
    bytes_transferred: int
    verified: bool
    unverified_files: int
    manifest_written: bool
    replaced: bool
    warnings: list[str] = field(default_factory=list)
    items: list[DistributionItem] = field(default_factory=list)
    destination_config: dict[str, object] = field(default_factory=dict)

    @property
    def bytes_transferred_human(self) -> str:
        return format_bytes(self.bytes_transferred)

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "destination": self.destination,
            "destination_type": self.destination_type,
            "destination_config": self.destination_config,
            "model_id": self.model_id,
            "revision": self.revision,
            "target": self.target,
            "files_transferred": self.files_transferred,
            "files_skipped": self.files_skipped,
            "bytes_transferred": self.bytes_transferred,
            "bytes_transferred_human": format_bytes(self.bytes_transferred),
            "verified": self.verified,
            "unverified_files": self.unverified_files,
            "manifest_written": self.manifest_written,
            "replaced": self.replaced,
            "warnings": self.warnings,
            "items": [item.as_dict() for item in self.items],
        }


@dataclass(frozen=True)
class LocalLayout:
    items: list[DistributionItem]
    replace_target: bool
    write_manifest: bool
    bytes_to_copy: int
    existing_manifest_hash: str | None


def _source_context(
    registry: Registry, settings: Settings, model_id: str, revision: str
) -> tuple[Path, Manifest]:
    record = registry.get_model(model_id, revision)
    if record is None:
        raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")
    source = Path(record.path)
    assert_within(settings.cache_dir, source, label="registered model path")
    if source.is_symlink():
        raise ManifestError("registered model path is a symlink")
    if not source.is_dir():
        raise ModelNotFoundError(f"registered model directory is missing: {source}")
    manifest = read_manifest(source / MANIFEST_FILENAME)
    if manifest.model_id != model_id or manifest.revision != revision:
        raise ManifestError("manifest identity does not match registry")
    validate_manifest_paths(source, manifest)
    current_hash = manifest_hash(manifest)
    if current_hash != record.manifest_hash:
        raise ManifestError(
            "manifest hash does not match registry; run verify or replace the model"
        )
    walk_model_files(source)
    return source, manifest


def _is_part_file(path: Path) -> bool:
    return path.name.startswith(".pai-part-")


def _clean_part_files(target: Path, keep: set[str]) -> None:
    if not target.is_dir():
        return
    for root, _dirnames, filenames in os.walk(target, followlinks=False):
        for name in filenames:
            if not name.startswith(".pai-part-"):
                continue
            path = Path(root) / name
            relative = path.relative_to(target).as_posix()
            if relative in keep:
                continue
            try:
                path.unlink()
            except OSError:
                pass


def _analyze_local_target(
    target: Path,
    manifest: Manifest,
    *,
    replace: bool,
) -> LocalLayout:
    expected = {item.path: item for item in manifest.files}
    if target.is_symlink():
        raise PathSafetyError(f"destination target is a symlink: {target}")
    if not target.exists():
        new_items = [
            DistributionItem(
                item.path, "copy", item.size_bytes, item.sha256, item.verified, "new"
            )
            for item in manifest.files
        ]
        return LocalLayout(new_items, False, True, manifest.size_bytes, None)
    if not target.is_dir():
        raise ConflictError(f"destination target is not a directory: {target}")
    target_files = walk_model_files(target)
    actual = {
        relative: path
        for relative, path in target_files
        if not (_is_part_file(path) and relative not in expected)
    }
    unexpected = sorted(set(actual) - set(expected))
    existing_manifest: Manifest | None = None
    existing_hash: str | None = None
    manifest_path = target / MANIFEST_FILENAME
    if manifest_path.exists():
        try:
            existing_manifest = read_manifest(manifest_path)
            validate_manifest_paths(target, existing_manifest)
            existing_hash = manifest_hash(existing_manifest)
        except (ManifestError, PathSafetyError) as exc:
            if not replace:
                raise ConflictError(
                    f"destination manifest is invalid ({exc}); use --replace"
                ) from exc
    if replace:
        replace_items = [
            DistributionItem(
                item.path, "copy", item.size_bytes, item.sha256, item.verified, "replace"
            )
            for item in manifest.files
        ]
        return LocalLayout(replace_items, True, True, manifest.size_bytes, existing_hash)
    if existing_manifest is not None and existing_hash != manifest_hash(manifest):
        raise ConflictError(
            "destination already contains a different manifest for this "
            "model/revision; use --replace"
        )
    if unexpected:
        raise ConflictError(
            "destination contains files not present in the source manifest: "
            + ", ".join(unexpected[:5])
            + "; use --replace"
        )
    items: list[DistributionItem] = []
    bytes_to_copy = 0
    for item in manifest.files:
        destination = target / item.path
        source_sha = item.sha256
        if item.path in actual and destination.is_file():
            info = destination.lstat()
            if info.st_size == item.size_bytes:
                if source_sha is None:
                    items.append(
                        DistributionItem(
                            item.path,
                            "skip",
                            item.size_bytes,
                            None,
                            False,
                            "size-only match",
                        )
                    )
                    continue
                digest = sha256_file(destination)
                if digest.lower() == source_sha.lower():
                    items.append(
                        DistributionItem(
                            item.path,
                            "skip",
                            item.size_bytes,
                            source_sha,
                            True,
                            "checksum match",
                        )
                    )
                    continue
        items.append(
            DistributionItem(
                item.path,
                "copy",
                item.size_bytes,
                source_sha,
                source_sha is not None,
                "missing or incomplete",
            )
        )
        bytes_to_copy += item.size_bytes
    return LocalLayout(
        items,
        replace_target=False,
        write_manifest=existing_manifest is None,
        bytes_to_copy=bytes_to_copy,
        existing_manifest_hash=existing_hash,
    )


def _check_destination_space(root: Path, additional: int, reserve: int) -> None:
    existing = nearest_existing(root)
    try:
        free = int(shutil.disk_usage(existing).free)
    except OSError as exc:
        raise FreeSpaceError(f"cannot determine free space for {root}: {exc}") from exc
    if free - additional < reserve:
        raise FreeSpaceError(
            f"destination has {format_bytes(free)} free, {format_bytes(additional)} "
            f"required, reserve is {format_bytes(reserve)}"
        )


def _copy_verified(
    source: Path,
    destination: Path,
    *,
    expected_size: int,
    expected_sha: str | None,
) -> str:
    ensure_directory(destination.parent, mode=0o755)
    temp = destination.parent / f".pai-part-{uuid.uuid4().hex}"
    digest = hashlib.sha256()
    written = 0
    try:
        with source.open("rb") as reader, temp.open("wb") as writer:
            while True:
                chunk = reader.read(_COPY_CHUNK)
                if not chunk:
                    break
                digest.update(chunk)
                writer.write(chunk)
                written += len(chunk)
            writer.flush()
            os.fsync(writer.fileno())
        if written != expected_size:
            raise ChecksumMismatchError(
                f"source size changed while distributing {source.name}: "
                f"expected {expected_size}, read {written}",
                path=source.name,
            )
        actual = digest.hexdigest()
        if expected_sha is not None and actual.lower() != expected_sha.lower():
            raise ChecksumMismatchError(
                f"source checksum mismatch while distributing {source.name}: "
                f"expected {expected_sha}, got {actual}",
                path=source.name,
                expected=expected_sha,
                actual=actual,
            )
        temp.chmod(0o644)
        os.replace(temp, destination)
        fsync_directory(destination.parent)
        return actual
    finally:
        temp.unlink(missing_ok=True)


def _local_distribute(
    registry: Registry,
    settings: Settings,
    destination: LocalDestination,
    model_id: str,
    revision: str,
    source: Path,
    manifest: Manifest,
    *,
    dry_run: bool,
    replace: bool,
) -> DistributionResult:
    root = destination.path.expanduser().resolve()
    cache_root = settings.cache_dir.resolve()
    if root == cache_root or root.is_relative_to(cache_root):
        raise DistributionError(
            "local destination must not be inside the cache directory; "
            "use an external peer path"
        )
    target = safe_destination_path(root, model_id, revision)
    if target == source or target.is_relative_to(source) or source.is_relative_to(target):
        raise DistributionError("source and destination model paths overlap")
    if not dry_run:
        ensure_directory(root, mode=0o755)
    lock_path = root / ".pai-locks" / f"{uuid.uuid5(uuid.NAMESPACE_URL, str(target))}.lock"
    lock: FileLock | None = None
    try:
        if not dry_run:
            ensure_directory(lock_path.parent, mode=0o700)
            lock = FileLock(lock_path)
            lock.acquire()
        layout = _analyze_local_target(target, manifest, replace=replace)
        _check_destination_space(
            root,
            layout.bytes_to_copy,
            settings.free_space_reserve_bytes,
        )
        warnings = list(manifest.warnings)
        unverified = sum(1 for item in manifest.files if not item.verified)
        if unverified:
            warnings.append(
                f"{unverified} file(s) have no SHA-256 and will be compared by size only"
            )
        if dry_run:
            return DistributionResult(
                destination=destination.name,
                destination_type="local",
                model_id=model_id,
                revision=revision,
                target=str(target),
                status="dry_run",
                files_transferred=sum(1 for item in layout.items if item.action == "copy"),
                files_skipped=sum(1 for item in layout.items if item.action == "skip"),
                bytes_transferred=layout.bytes_to_copy,
                verified=all(item.verified for item in layout.items),
                unverified_files=unverified,
                manifest_written=layout.write_manifest,
                replaced=replace and target.exists(),
                warnings=warnings,
                items=layout.items,
                destination_config=render_destination(destination),
            )
        old_trash: Path | None = None
        if layout.replace_target and target.exists():
            old_trash = move_to_trash(target, root, label=f"{model_id}@{revision}")
        copied = 0
        skipped = 0
        bytes_transferred = 0
        verified_items: list[DistributionItem] = []
        try:
            ensure_directory(target, mode=0o755)
            _clean_part_files(target, {item.path for item in manifest.files})
            for item in layout.items:
                source_file = source / item.path
                destination_file = target / item.path
                if item.action == "skip":
                    skipped += 1
                    verified_items.append(item)
                    continue
                actual = _copy_verified(
                    source_file,
                    destination_file,
                    expected_size=item.size_bytes,
                    expected_sha=item.sha256,
                )
                copied += 1
                bytes_transferred += item.size_bytes
                verified_items.append(
                    DistributionItem(
                        item.path,
                        "copy",
                        item.size_bytes,
                        actual if item.sha256 else None,
                        item.sha256 is not None,
                        "copied and hashed" if item.sha256 else "copied; size only",
                    )
                )
            if layout.write_manifest or not (target / MANIFEST_FILENAME).exists():
                manifest_bytes = (source / MANIFEST_FILENAME).read_bytes()
                atomic_write_bytes(target / MANIFEST_FILENAME, manifest_bytes, mode=0o600)
            final_files = walk_model_files(target)
            expected_paths = {item.path for item in manifest.files}
            if {relative for relative, _ in final_files} != expected_paths:
                raise DistributionError(
                    "destination file set does not match the source manifest after copy"
                )
        except Exception:
            if layout.replace_target and old_trash is not None:
                safe_rmtree(target)
                try:
                    os.rename(old_trash, target)
                except OSError:
                    pass
            raise
        purge_trash(old_trash)
        now = utcnow_iso()
        with registry_lock(settings.state_dir):
            registry.touch_accessed(model_id, revision, now)
            registry.upsert_destination(
                destination.name,
                "local",
                destination_config_json(destination),
            )
            registry.record_usage(
                model_id,
                revision,
                "distributed",
                at=now,
                detail={
                    "destination": destination.name,
                    "type": "local",
                    "bytes": bytes_transferred,
                    "files": copied,
                },
            )
        return DistributionResult(
            destination=destination.name,
            destination_type="local",
            model_id=model_id,
            revision=revision,
            target=str(target),
            status="distributed",
            files_transferred=copied,
            files_skipped=skipped,
            bytes_transferred=bytes_transferred,
            verified=all(item.verified for item in verified_items),
            unverified_files=unverified,
            manifest_written=layout.write_manifest,
            replaced=layout.replace_target,
            warnings=warnings,
            items=verified_items,
            destination_config=render_destination(destination),
        )
    except (ConflictError, PathSafetyError, FreeSpaceError, DistributionError) as exc:
        raise type(exc)(redact_text(str(exc))) from exc
    finally:
        if lock is not None:
            lock.release()


def _metadata(headers: Mapping[str, Any]) -> dict[str, str]:
    raw = headers.get("Metadata") or {}
    if not isinstance(raw, Mapping):
        return {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


def _head_or_none(client: S3Client, bucket: str, key: str) -> Mapping[str, Any] | None:
    try:
        return client.head_object(Bucket=bucket, Key=key)
    except FileNotFoundError:
        return None
    except Exception as exc:
        response = getattr(exc, "response", None)
        if isinstance(response, Mapping):
            code = str(response.get("Error", {}).get("Code", ""))
            if code in {"404", "NoSuchKey", "NotFound"}:
                return None
        raise DistributionError(
            f"S3 HEAD failed for s3://{bucket}/{key}: {redact_text(str(exc))}"
        ) from exc


def _object_key(prefix: str, model_id: str, revision: str, relative: str) -> str:
    parts = [part for part in (prefix, model_id, revision, relative) if part]
    return "/".join(parts)


def _expected_hash_from_head(headers: Mapping[str, Any]) -> str | None:
    value = _metadata(headers).get("pai-sha256")
    if value and len(value) == 64:
        return value.lower()
    return None


def _s3_verify_uploaded(
    client: S3Client,
    bucket: str,
    key: str,
    *,
    size: int,
    sha256: str | None,
) -> None:
    headers = _head_or_none(client, bucket, key)
    if headers is None:
        raise DistributionError(f"uploaded object vanished: s3://{bucket}/{key}")
    if int(headers.get("ContentLength", -1)) != size:
        raise DistributionError(f"uploaded size mismatch for s3://{bucket}/{key}")
    if sha256 is not None and _expected_hash_from_head(headers) != sha256:
        raise DistributionError(f"uploaded checksum metadata mismatch for s3://{bucket}/{key}")


def _s3_uri(bucket: str, prefix: str, model_id: str, revision_key: str) -> str:
    key = _object_key(prefix, model_id, revision_key, "")
    return f"s3://{bucket}/{key}".rstrip("/")


def _make_s3_client(destination: S3Destination) -> S3Client:
    try:
        import boto3
    except ImportError as exc:
        raise DistributionError(
            "S3 distribution requires boto3; install with: "
            "uv pip install 'model-artifact-manager[s3]'"
        ) from exc
    endpoint = destination.endpoint or os.environ.get("S3_ENDPOINT")
    region = (
        destination.region
        or os.environ.get("AWS_REGION")
        or os.environ.get("AWS_DEFAULT_REGION")
    )
    access_key = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    secret_key = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get(
        "AWS_SECRET_ACCESS_KEY"
    )
    session_token = os.environ.get("S3_SESSION_TOKEN") or os.environ.get("AWS_SESSION_TOKEN")
    register_secret(access_key)
    register_secret(secret_key)
    register_secret(session_token)
    session_kwargs: dict[str, str | None] = {"profile_name": destination.profile}
    if access_key and secret_key:
        session_kwargs.update(
            {
                "aws_access_key_id": access_key,
                "aws_secret_access_key": secret_key,
                "aws_session_token": session_token,
            }
        )
    session = boto3.session.Session(**session_kwargs)
    return session.client("s3", endpoint_url=endpoint, region_name=region)


def _s3_distribute(
    registry: Registry,
    settings: Settings,
    destination: S3Destination,
    model_id: str,
    revision: str,
    source: Path,
    manifest: Manifest,
    *,
    dry_run: bool,
    replace: bool,
    client: S3Client,
) -> DistributionResult:
    bucket = destination.bucket
    revision_key = revision_component(revision)
    manifest_key = _object_key(
        destination.prefix, model_id, revision_key, MANIFEST_FILENAME
    )
    manifest_file = source / MANIFEST_FILENAME
    manifest_digest = sha256_file(manifest_file)
    manifest_expected = manifest_hash(manifest)
    manifest_head = _head_or_none(client, bucket, manifest_key)
    manifest_metadata: dict[str, str] = {}
    manifest_same = False
    if manifest_head is not None:
        manifest_metadata = _metadata(manifest_head)
        if (
            manifest_metadata.get("pai-manifest-hash") == manifest_expected
            and int(manifest_head.get("ContentLength", -1)) == manifest_file.stat().st_size
        ):
            manifest_same = True
        elif not replace:
            raise ConflictError(
                f"destination already has a different manifest at "
                f"s3://{bucket}/{manifest_key}; use --replace"
            )

    items: list[DistributionItem] = []
    warnings = list(manifest.warnings)
    unverified = sum(1 for item in manifest.files if not item.verified)
    if unverified:
        warnings.append(
            f"{unverified} file(s) have no SHA-256 and will be compared by size only"
        )
    for item in manifest.files:
        key = _object_key(destination.prefix, model_id, revision_key, item.path)
        head = _head_or_none(client, bucket, key)
        if head is not None:
            size = int(head.get("ContentLength", -1))
            remote_sha = _expected_hash_from_head(head)
            if size == item.size_bytes and item.sha256 is not None and remote_sha == item.sha256:
                items.append(
                    DistributionItem(
                        item.path, "skip", item.size_bytes, item.sha256, True, "HEAD checksum match"
                    )
                )
                continue
            if size == item.size_bytes and item.sha256 is None:
                items.append(
                    DistributionItem(
                        item.path,
                        "skip",
                        item.size_bytes,
                        None,
                        False,
                        "HEAD size-only match",
                    )
                )
                continue
            if not replace and not manifest_same:
                raise ConflictError(
                    f"destination object differs and no matching manifest anchors it: "
                    f"s3://{bucket}/{key}; use --replace"
                )
        items.append(
            DistributionItem(
                item.path,
                "upload",
                item.size_bytes,
                item.sha256,
                item.sha256 is not None,
                "upload" if head is None else "repair/replace",
            )
        )

    manifest_action: Literal["skip", "upload"] = "skip" if manifest_same else "upload"
    if dry_run:
        return DistributionResult(
            destination=destination.name,
            destination_type="s3",
            model_id=model_id,
            revision=revision,
            target=_s3_uri(bucket, destination.prefix, model_id, revision_key),
            status="dry_run",
            files_transferred=sum(1 for item in items if item.action == "upload"),
            files_skipped=sum(1 for item in items if item.action == "skip"),
            bytes_transferred=sum(item.size_bytes for item in items if item.action == "upload"),
            verified=all(item.verified for item in items) and manifest_action == "skip",
            unverified_files=unverified,
            manifest_written=manifest_action == "upload",
            replaced=manifest_head is not None and not manifest_same,
            warnings=warnings,
            items=items,
            destination_config=render_destination(destination),
        )

    uploaded = 0
    skipped = 0
    bytes_transferred = 0
    verified_items: list[DistributionItem] = []
    for plan_item in items:
        source_file = source / plan_item.path
        key = _object_key(destination.prefix, model_id, revision_key, plan_item.path)
        if plan_item.action == "skip":
            skipped += 1
            verified_items.append(plan_item)
            continue
        metadata = {
            "pai-model-id": model_id,
            "pai-revision": revision,
            "pai-size": str(plan_item.size_bytes),
            "pai-verified": "true" if plan_item.sha256 else "false",
        }
        if plan_item.sha256 is not None:
            metadata["pai-sha256"] = plan_item.sha256
        extra: dict[str, Any] = {"Metadata": metadata}
        content_type, _ = mimetypes.guess_type(plan_item.path)
        if content_type:
            extra["ContentType"] = content_type
        try:
            client.upload_file(
                Filename=str(source_file),
                Bucket=bucket,
                Key=key,
                ExtraArgs=extra,
            )
        except Exception as exc:
            raise DistributionError(
                f"S3 upload failed for s3://{bucket}/{key}: {redact_text(str(exc))}"
            ) from exc
        _s3_verify_uploaded(
            client,
            bucket,
            key,
            size=plan_item.size_bytes,
            sha256=plan_item.sha256,
        )
        uploaded += 1
        bytes_transferred += plan_item.size_bytes
        verified_items.append(
            DistributionItem(
                plan_item.path,
                "upload",
                plan_item.size_bytes,
                plan_item.sha256,
                plan_item.sha256 is not None,
                "uploaded and HEAD-verified",
            )
        )

    if manifest_action == "upload":
        extra = {
            "Metadata": {
                "pai-manifest-hash": manifest_expected,
                "pai-sha256": manifest_digest,
                "pai-model-id": model_id,
                "pai-revision": revision,
                "pai-size": str(manifest_file.stat().st_size),
                "pai-verified": "true",
            },
            "ContentType": "application/json",
        }
        try:
            client.upload_file(
                Filename=str(manifest_file),
                Bucket=bucket,
                Key=manifest_key,
                ExtraArgs=extra,
            )
        except Exception as exc:
            raise DistributionError(
                f"S3 manifest upload failed for s3://{bucket}/{manifest_key}: "
                f"{redact_text(str(exc))}"
            ) from exc
        headers = _head_or_none(client, bucket, manifest_key)
        if headers is None or _metadata(headers).get("pai-manifest-hash") != manifest_expected:
            raise DistributionError(
                f"S3 manifest verification failed for s3://{bucket}/{manifest_key}"
            )
    now = utcnow_iso()
    with registry_lock(settings.state_dir):
        registry.touch_accessed(model_id, revision, now)
        registry.upsert_destination(
            destination.name,
            "s3",
            destination_config_json(destination),
        )
        registry.record_usage(
            model_id,
            revision,
            "distributed",
            at=now,
            detail={
                "destination": destination.name,
                "type": "s3",
                "bytes": bytes_transferred,
                "files": uploaded,
            },
        )
    if not manifest_same:
        warnings.append(
            "S3 distribution is additive for an existing prefix; stale objects are not "
            "deleted. Remove the prefix or use versioned buckets when content changes."
        )
    return DistributionResult(
        destination=destination.name,
        destination_type="s3",
        model_id=model_id,
        revision=revision,
        target=_s3_uri(bucket, destination.prefix, model_id, revision_key),
        status="distributed",
        files_transferred=uploaded,
        files_skipped=skipped,
        bytes_transferred=bytes_transferred,
        verified=all(item.verified for item in verified_items)
        and (manifest_same or manifest_action == "upload"),
        unverified_files=unverified,
        manifest_written=manifest_action == "upload",
        replaced=manifest_head is not None and not manifest_same,
        warnings=warnings,
        items=verified_items,
        destination_config=render_destination(destination),
    )


def distribute_model(
    registry: Registry,
    settings: Settings,
    model_id: str,
    revision: str,
    destination_name: str,
    *,
    dry_run: bool = False,
    replace: bool = False,
    s3_client: S3Client | None = None,
) -> DistributionResult:
    model_id = validate_model_id(model_id)
    revision = validate_revision(revision)
    destination = settings.destination(destination_name)
    with model_lock(settings.state_dir, model_id, revision):
        source, manifest = _source_context(registry, settings, model_id, revision)
        if isinstance(destination, LocalDestination):
            return _local_distribute(
                registry,
                settings,
                destination,
                model_id,
                revision,
                source,
                manifest,
                dry_run=dry_run,
                replace=replace,
            )
        try:
            client = s3_client or _make_s3_client(destination)
        except DistributionError:
            raise
        except Exception as exc:
            raise DistributionError(
                f"cannot create S3 client for destination {destination.name}: "
                f"{redact_text(str(exc))}"
            ) from exc
        return _s3_distribute(
            registry,
            settings,
            destination,
            model_id,
            revision,
            source,
            manifest,
            dry_run=dry_run,
            replace=replace,
            client=client,
        )
