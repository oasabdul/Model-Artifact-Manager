"""Test doubles: a local fake Hugging Face source and an in-memory S3 client."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from model_artifact_manager.errors import IncompleteDownloadError, SourceError
from model_artifact_manager.paths import walk_model_files
from model_artifact_manager.source import (
    GuardCallback,
    ProgressCallback,
    RemoteFile,
    RemoteModel,
    select_files,
)
from model_artifact_manager.utils import ensure_directory


def sha256_bytes(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class FakeHubSource:
    """A filesystem-backed ModelSource with failure and resume injection."""

    name = "fake-huggingface"

    def __init__(self, root: Path, *, license: str | None = "apache-2.0") -> None:
        self.root = root
        self.license = license
        self.metadata_calls = 0
        self.download_calls = 0
        self.token_seen: list[str | None] = []
        self.fail_after_bytes: int | None = None
        self.failed_once = False
        self.corrupt_once: str | None = None
        self.corrupt_once_done = False
        self.omit_checksums = False
        self.size_override: dict[str, int] = {}
        self.token_error = False
        self.progress_events: list[dict[str, object]] = []
        self.resumed_from_bytes = 0
        self.guard_calls = 0

    def _files(self) -> list[RemoteFile]:
        files: list[RemoteFile] = []
        for relative, path in walk_model_files(self.root):
            content = path.read_bytes()
            files.append(
                RemoteFile(
                    path=relative,
                    size_bytes=self.size_override.get(relative, len(content)),
                    sha256=None if self.omit_checksums else sha256_bytes(content),
                    checksum_source="none" if self.omit_checksums else "hf_metadata_sha256",
                )
            )
        return files

    def metadata(
        self, model_id: str, revision: str, *, token: str | None = None
    ) -> RemoteModel:
        self.metadata_calls += 1
        self.token_seen.append(token)
        if self.token_error:
            raise SourceError(f"authentication rejected for token {token}")
        return RemoteModel(
            model_id=model_id,
            revision=revision,
            resolved_revision="f" * 40,
            license=self.license,
            files=self._files(),
        )

    def download(
        self,
        model_id: str,
        revision: str,
        local_dir: Path,
        *,
        allow_patterns: list[str] | None = None,
        ignore_patterns: list[str] | None = None,
        max_workers: int = 8,
        token: str | None = None,
        progress: ProgressCallback | None = None,
        guard: GuardCallback | None = None,
    ) -> Path:
        del max_workers
        self.download_calls += 1
        self.token_seen.append(token)
        if self.token_error:
            raise SourceError(f"authentication rejected for token {token}")
        if guard is not None:
            guard()
            self.guard_calls += 1
        selected = select_files(
            self._files(),
            allow_patterns=allow_patterns,
            ignore_patterns=ignore_patterns,
        )
        ensure_directory(local_dir, mode=0o755)
        for index, item in enumerate(selected):
            source = self.root / item.path
            destination = local_dir / item.path
            ensure_directory(destination.parent, mode=0o755)
            content = source.read_bytes()
            existing = destination.read_bytes() if destination.exists() else b""
            if existing:
                if len(existing) > len(content) or content[: len(existing)] != existing:
                    destination.unlink()
                    existing = b""
                else:
                    self.resumed_from_bytes += len(existing)
            remaining = content[len(existing) :]
            if (
                self.fail_after_bytes is not None
                and not self.failed_once
                and len(existing) < self.fail_after_bytes
            ):
                prefix = remaining[: max(1, self.fail_after_bytes - len(existing))]
                with destination.open("ab") as handle:
                    handle.write(prefix)
                    handle.flush()
                self.failed_once = True
                raise IncompleteDownloadError(
                    "simulated partial transfer; resume state retained"
                )
            with destination.open("ab") as handle:
                handle.write(remaining)
            if self.corrupt_once == item.path and not self.corrupt_once_done:
                self.corrupt_once_done = True
                current = destination.read_bytes()
                if current:
                    destination.write_bytes(bytes([current[0] ^ 0xFF]) + current[1:])
            if progress is not None:
                event = {
                    "event": "download.file_progress",
                    "completed": index + 1,
                    "total": len(selected),
                }
                self.progress_events.append(event)
                progress(event)
        return local_dir


class FakeS3Client:
    """Small S3 protocol implementation sufficient for the distributor."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], dict[str, Any]] = {}
        self.upload_calls: list[tuple[str, str]] = []
        self.head_calls: list[tuple[str, str]] = []
        self.fail_on_key: str | None = None
        self.corrupt_on_key: str | None = None

    def put_object(
        self,
        *,
        bucket: str,
        key: str,
        body: bytes,
        metadata: Mapping[str, str] | None = None,
        content_type: str | None = None,
    ) -> None:
        self.objects[(bucket, key)] = {
            "Body": body,
            "ContentLength": len(body),
            "Metadata": {str(k).lower(): str(v) for k, v in (metadata or {}).items()},
            "ContentType": content_type,
        }

    def head_object(self, *, Bucket: str, Key: str) -> Mapping[str, Any]:
        self.head_calls.append((Bucket, Key))
        record = self.objects.get((Bucket, Key))
        if record is None:
            raise FileNotFoundError(f"s3://{Bucket}/{Key}")
        return {
            "ContentLength": record["ContentLength"],
            "Metadata": dict(record["Metadata"]),
            "ContentType": record.get("ContentType"),
        }

    def upload_file(
        self,
        Filename: str,
        Bucket: str,
        Key: str,
        ExtraArgs: Mapping[str, Any] | None = None,
    ) -> None:
        if self.fail_on_key is not None and self.fail_on_key in Key:
            raise OSError("simulated S3 upload failure")
        extra = dict(ExtraArgs or {})
        body = Path(Filename).read_bytes()
        if self.corrupt_on_key is not None and self.corrupt_on_key in Key and body:
            body = bytes([body[0] ^ 0xFF]) + body[1:]
        self.upload_calls.append((Bucket, Key))
        self.put_object(
            bucket=Bucket,
            key=Key,
            body=body,
            metadata=extra.get("Metadata") if isinstance(extra.get("Metadata"), Mapping) else None,
            content_type=str(extra["ContentType"]) if "ContentType" in extra else None,
        )

    def get(self, bucket: str, key: str) -> bytes | None:
        record = self.objects.get((bucket, key))
        return record["Body"] if record else None

    def metadata(self, bucket: str, key: str) -> dict[str, str]:
        record = self.objects.get((bucket, key))
        if record is None:
            raise FileNotFoundError(f"s3://{bucket}/{key}")
        return dict(record["Metadata"])

    def copy_tree_to(self, source: Path, bucket: str, prefix: str) -> None:
        for relative, path in walk_model_files(source):
            key = "/".join(part for part in (prefix, relative) if part)
            self.put_object(bucket=bucket, key=key, body=path.read_bytes())

    def seed(self, bucket: str, key: str, body: bytes, metadata: Mapping[str, str]) -> None:
        self.put_object(bucket=bucket, key=key, body=body, metadata=metadata)

    def reset(self) -> None:
        self.objects.clear()
        self.upload_calls.clear()
        self.head_calls.clear()


def make_model_fixture(root: Path, *, include_pickle: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    ensure_directory(root / "weights", mode=0o755)
    (root / "config.json").write_text(
        '{\n  "model_type": "llama",\n  "hidden_size": 8,\n  "num_hidden_layers": 1\n}\n',
        encoding="utf-8",
    )
    (root / "tokenizer.json").write_text(
        '{"version": "1.0", "model": {"type": "BPE", "vocab": {}}}\n',
        encoding="utf-8",
    )
    (root / "model.safetensors").write_bytes(b"SAFETENSORS\x00" + bytes(range(64)) * 8)
    (root / "weights" / "shard-0001.safetensors").write_bytes(
        b"SHARD-ONE-" + bytes(range(32)) * 64
    )
    (root / "README.md").write_text("# Tiny fixture model\n", encoding="utf-8")
    if include_pickle:
        (root / "pytorch_model.bin").write_bytes(b"\x80\x02pickle-demo")
    return root
