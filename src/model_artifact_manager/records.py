"""Conversion between manifest objects and registry records."""

from __future__ import annotations

from pathlib import Path

from .manifest import Manifest, manifest_hash
from .registry import FileRecord, ModelRecord
from .utils import isoformat_z


def record_from_manifest(
    manifest: Manifest,
    target: Path,
    *,
    accessed_at: str,
    verified_at: str | None,
) -> tuple[ModelRecord, list[FileRecord]]:
    record = ModelRecord(
        model_id=manifest.model_id,
        revision=manifest.revision,
        source=manifest.source,
        path=str(target),
        size_bytes=manifest.size_bytes,
        file_count=len(manifest.files),
        license=manifest.license,
        downloaded_at=isoformat_z(manifest.created_at),
        last_verified_at=verified_at,
        status="ready",
        manifest_hash=manifest_hash(manifest),
        last_accessed_at=accessed_at,
    )
    files = [
        FileRecord(
            relative_path=item.path,
            size_bytes=item.size_bytes,
            sha256=item.sha256,
            verified=item.verified,
        )
        for item in manifest.files
    ]
    return record, files
