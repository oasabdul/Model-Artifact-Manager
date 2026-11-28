"""Honest checksum verification for registered model directories."""

from __future__ import annotations

import random
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from .checksums import sha256_file
from .config import Settings
from .errors import ManifestError, ModelNotFoundError
from .locks import model_lock, registry_lock
from .manifest import (
    MANIFEST_FILENAME,
    Manifest,
    manifest_hash,
    read_manifest,
    validate_manifest_paths,
)
from .paths import (
    assert_within,
    validate_model_id,
    validate_revision,
    walk_model_files,
)
from .registry import Registry
from .utils import format_bytes, utcnow_iso


@dataclass(frozen=True)
class VerifyProblem:
    path: str
    kind: str
    message: str
    expected: str | int | None = None
    actual: str | int | None = None

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "kind": self.kind,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass
class VerifyResult:
    model_id: str
    revision: str
    path: str
    status: Literal["ok", "partial", "failed"]
    scope: Literal["full", "sample"]
    manifest_verified: bool
    manifest_hash: str | None
    manifest_hash_match: bool
    complete: bool
    file_count: int
    checked_files: int
    verified_files: int
    size_only_files: int
    missing_files: int
    sample_size: int | None
    problems: list[VerifyProblem] = field(default_factory=list)
    size_bytes: int = 0

    @property
    def ok(self) -> bool:
        return self.status != "failed"

    def as_dict(self) -> dict[str, object]:
        return {
            "model_id": self.model_id,
            "revision": self.revision,
            "path": self.path,
            "status": self.status,
            "scope": self.scope,
            "manifest_verified": self.manifest_verified,
            "manifest_hash": self.manifest_hash,
            "manifest_hash_match": self.manifest_hash_match,
            "complete": self.complete,
            "file_count": self.file_count,
            "checked_files": self.checked_files,
            "verified_files": self.verified_files,
            "size_only_files": self.size_only_files,
            "missing_files": self.missing_files,
            "sample_size": self.sample_size,
            "size_bytes": self.size_bytes,
            "size_human": format_bytes(self.size_bytes),
            "problems": [problem.as_dict() for problem in self.problems],
        }


def verify_model(
    registry: Registry,
    settings: Settings,
    model_id: str,
    revision: str = "main",
    *,
    sample: int | None = None,
    update_registry: bool = True,
) -> VerifyResult:
    model_id = validate_model_id(model_id)
    revision = validate_revision(revision)
    if sample is not None and sample < 1:
        raise ValueError("sample must be at least 1")
    record = registry.get_model(model_id, revision)
    if record is None:
        raise ModelNotFoundError(f"model is not registered: {model_id}@{revision}")

    with model_lock(settings.state_dir, model_id, revision):
        path = Path(record.path)
        result = VerifyResult(
            model_id=model_id,
            revision=revision,
            path=str(path),
            status="failed",
            scope="sample" if sample is not None else "full",
            manifest_verified=False,
            manifest_hash=None,
            manifest_hash_match=False,
            complete=True,
            file_count=record.file_count,
            checked_files=0,
            verified_files=0,
            size_only_files=0,
            missing_files=0,
            sample_size=sample,
            size_bytes=record.size_bytes,
        )
        manifest: Manifest | None = None
        path_ok = True
        try:
            assert_within(settings.cache_dir, path, label="registered model path")
            if path.is_symlink():
                raise ManifestError("registered model path is a symlink")
        except Exception as exc:
            path_ok = False
            result.problems.append(
                VerifyProblem(str(path), "unsafe_path", str(exc))
            )
        if path_ok and not path.is_dir():
            result.problems.append(
                VerifyProblem(str(path), "missing_model", "registered model directory is missing")
            )
        elif path_ok:
            try:
                manifest = read_manifest(path / MANIFEST_FILENAME)
                validate_manifest_paths(path, manifest)
                if manifest.model_id != model_id or manifest.revision != revision:
                    raise ManifestError("manifest identity does not match registry")
                result.manifest_verified = manifest.verified
                result.manifest_hash = manifest_hash(manifest)
                result.manifest_hash_match = result.manifest_hash == record.manifest_hash
                result.complete = manifest.complete
                result.file_count = len(manifest.files)
                result.size_bytes = manifest.size_bytes
                if not result.manifest_hash_match:
                    result.problems.append(
                        VerifyProblem(
                            MANIFEST_FILENAME,
                            "manifest_hash",
                            "manifest hash does not match the registry",
                            expected=record.manifest_hash,
                            actual=result.manifest_hash,
                        )
                    )
            except (ManifestError, OSError) as exc:
                manifest = None
                result.problems.append(
                    VerifyProblem(MANIFEST_FILENAME, "manifest", str(exc))
                )

            if manifest is not None:
                try:
                    actual_files = walk_model_files(path)
                except Exception as exc:
                    result.problems.append(
                        VerifyProblem(str(path), "unsafe_tree", str(exc))
                    )
                    actual_files = []
                actual = dict(actual_files)
                expected = {item.path: item for item in manifest.files}
                for missing in sorted(set(expected) - set(actual)):
                    result.missing_files += 1
                    result.problems.append(
                        VerifyProblem(
                            missing,
                            "missing",
                            "file is listed in the manifest but absent",
                        )
                    )
                for extra in sorted(set(actual) - set(expected)):
                    result.problems.append(
                        VerifyProblem(
                            extra,
                            "unexpected",
                            "file exists on disk but is not listed in the manifest",
                        )
                    )

                hashed_candidates = [
                    item
                    for item in manifest.files
                    if item.sha256 is not None and item.path in actual
                ]
                selected_hashes: set[str] | None = None
                if sample is not None and sample < len(hashed_candidates):
                    chosen = random.Random(0).sample(hashed_candidates, sample)
                    selected_hashes = {item.path for item in chosen}

                for item in manifest.files:
                    file_path = actual.get(item.path)
                    if file_path is None:
                        continue
                    try:
                        info = file_path.lstat()
                    except OSError as exc:
                        result.problems.append(
                            VerifyProblem(item.path, "unreadable", str(exc))
                        )
                        continue
                    if info.st_size != item.size_bytes:
                        result.problems.append(
                            VerifyProblem(
                                item.path,
                                "size",
                                "file size differs from manifest",
                                expected=item.size_bytes,
                                actual=info.st_size,
                            )
                        )
                        continue
                    if item.sha256 is None:
                        result.size_only_files += 1
                        continue
                    if selected_hashes is not None and item.path not in selected_hashes:
                        continue
                    result.checked_files += 1
                    try:
                        digest = sha256_file(file_path)
                    except OSError as exc:
                        result.problems.append(
                            VerifyProblem(item.path, "unreadable", str(exc))
                        )
                        continue
                    if digest.lower() != item.sha256.lower():
                        result.problems.append(
                            VerifyProblem(
                                item.path,
                                "checksum",
                                "SHA-256 differs from manifest",
                                expected=item.sha256,
                                actual=digest,
                            )
                        )
                    else:
                        result.verified_files += 1

        if result.problems:
            result.status = "failed"
        elif manifest is not None and result.size_only_files == 0 and result.checked_files == len(
            [item for item in manifest.files if item.sha256 is not None]
        ):
            result.status = "ok"
        else:
            result.status = "partial"

        if update_registry:
            now = utcnow_iso()
            with registry_lock(settings.state_dir):
                registry.touch_accessed(model_id, revision, now)
                if result.status == "ok":
                    registry.set_verified(model_id, revision, now)
                    registry.set_status(model_id, revision, "ready")
                elif any(problem.kind == "missing_model" for problem in result.problems):
                    registry.set_status(model_id, revision, "missing")
                registry.record_usage(
                    model_id,
                    revision,
                    "verified",
                    at=now,
                    detail={
                        "status": result.status,
                        "scope": result.scope,
                        "checked": result.checked_files,
                        "problems": len(result.problems),
                    },
                )
        return result
