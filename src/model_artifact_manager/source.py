"""Hugging Face Hub source adapter.

All network transfers are delegated to the official ``huggingface_hub``
library.  Resume after an interrupted HTTP transfer is implemented by
``snapshot_download``/``hf_hub_download``; this package owns the deterministic
staging directory, the ``.incomplete`` marker, and the atomic promotion of a
finished download.
"""

from __future__ import annotations

import inspect
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from huggingface_hub import HfApi, snapshot_download
from huggingface_hub.utils import filter_repo_objects
from huggingface_hub.utils import tqdm as hf_tqdm

from .errors import SourceError
from .paths import validate_relative_path
from .redact import redact_text, register_secret

ProgressCallback = Callable[[dict[str, object]], None]
GuardCallback = Callable[[], None]


@dataclass(frozen=True)
class RemoteFile:
    path: str
    size_bytes: int
    sha256: str | None
    checksum_source: str


@dataclass(frozen=True)
class RemoteModel:
    model_id: str
    revision: str
    resolved_revision: str | None
    license: str | None
    files: list[RemoteFile] = field(default_factory=list)


@runtime_checkable
class ModelSource(Protocol):
    name: str

    def metadata(self, model_id: str, revision: str, *, token: str | None = None) -> RemoteModel:
        """Return file metadata without downloading file content."""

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
        """Download into *local_dir* and return it."""


def select_files(
    files: Iterable[RemoteFile],
    *,
    allow_patterns: list[str] | None = None,
    ignore_patterns: list[str] | None = None,
) -> list[RemoteFile]:
    """Apply hub-compatible allow/ignore glob semantics."""

    items = list(files)
    selected_paths = set(
        filter_repo_objects(
            [item.path for item in items],
            allow_patterns=allow_patterns or None,
            ignore_patterns=ignore_patterns or None,
        )
    )
    return [item for item in items if item.path in selected_paths]


def _license_from_info(info: Any) -> str | None:
    card = getattr(info, "card_data", None)
    if card is not None:
        value = _field(card, "license")
        if isinstance(value, list) and value:
            first = value[0]
            if isinstance(first, str) and first.strip():
                return first.strip()
        if isinstance(value, str) and value.strip():
            return value.strip()
        name = _field(card, "license_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    tags = getattr(info, "tags", None) or []
    for tag in tags:
        if isinstance(tag, str) and tag.startswith("license:"):
            return tag.split(":", 1)[1].strip() or None
    return None


def _field(value: Any, name: str) -> Any:
    """Read a field from a dataclass-like object or a mapping."""

    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _snapshot_parameter(name: str) -> bool:
    try:
        return name in inspect.signature(snapshot_download).parameters
    except (TypeError, ValueError):
        return False


def _supports_tqdm_class() -> bool:
    return _snapshot_parameter("tqdm_class")


class HuggingFaceSource:
    name = "huggingface"

    def __init__(self, api: HfApi | None = None) -> None:
        # HfApi is cheap; no network call happens until a method is invoked.
        self._api = api

    @property
    def api(self) -> HfApi:
        if self._api is None:
            self._api = HfApi()
        return self._api

    def metadata(self, model_id: str, revision: str, *, token: str | None = None) -> RemoteModel:
        register_secret(token)
        try:
            info = self.api.model_info(
                model_id,
                revision=revision,
                files_metadata=True,
                token=token,
            )
        except Exception as exc:
            raise SourceError(
                "Hugging Face metadata request failed for "
                f"{model_id}@{revision}: {redact_text(str(exc))}"
            ) from exc

        siblings = getattr(info, "siblings", None)
        if not siblings:
            raise SourceError(
                f"Hugging Face returned no files for {model_id}@{revision}; "
                "check that the repository and revision exist"
            )
        files: list[RemoteFile] = []
        for sibling in siblings:
            relative = getattr(sibling, "rfilename", None)
            if not relative:
                raise SourceError("Hugging Face returned a file without a filename")
            relative = validate_relative_path(str(relative))
            lfs = getattr(sibling, "lfs", None)
            size: int | None = None
            sha256: str | None = None
            checksum_source = "none"
            if lfs is not None:
                size = _field(lfs, "size")
                candidate = _field(lfs, "sha256")
                if isinstance(candidate, str) and len(candidate) == 64:
                    sha256 = candidate.lower()
                    checksum_source = "hf_lfs_sha256"
            if size is None:
                size = getattr(sibling, "size", None)
            if size is None:
                raise SourceError(
                    f"Hugging Face did not provide a size for {relative!r}; refusing to "
                    "plan a download with unknown storage requirements"
                )
            if sha256 is None:
                candidate = getattr(sibling, "sha256", None)
                if isinstance(candidate, str) and len(candidate) == 64:
                    sha256 = candidate.lower()
                    checksum_source = "hf_metadata_sha256"
            files.append(
                RemoteFile(
                    path=relative,
                    size_bytes=int(size),
                    sha256=sha256,
                    checksum_source=checksum_source,
                )
            )
        return RemoteModel(
            model_id=model_id,
            revision=revision,
            resolved_revision=getattr(info, "sha", None),
            license=_license_from_info(info),
            files=sorted(files, key=lambda item: item.path),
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
        register_secret(token)
        progress_class: type[hf_tqdm] | None = None
        if progress is not None or guard is not None:

            class _GuardedProgress(hf_tqdm):
                def update(self, n: int | float | None = 1) -> None:
                    if guard is not None:
                        guard()
                    super().update(n)
                    if (
                        progress is not None
                        and self.unit != "B"
                        and self.total is not None
                        and (self.desc or "").startswith("Fetching")
                    ):
                        try:
                            progress(
                                {
                                    "event": "download.file_progress",
                                    "completed": int(self.n),
                                    "total": int(self.total),
                                }
                            )
                        except Exception:
                            # Progress display must never break a download.
                            pass

            progress_class = _GuardedProgress

        local_dir.parent.mkdir(parents=True, exist_ok=True)
        kwargs: dict[str, Any] = {
            "revision": revision,
            "local_dir": str(local_dir),
            "allow_patterns": allow_patterns or None,
            "ignore_patterns": ignore_patterns or None,
            "max_workers": max_workers,
            "token": token,
        }
        if progress_class is not None and _supports_tqdm_class():
            kwargs["tqdm_class"] = progress_class
        if _snapshot_parameter("local_dir_use_symlinks"):
            # Older huggingface_hub versions can symlink local_dir into the shared
            # cache. Materialize files so the staging directory is self-contained.
            kwargs["local_dir_use_symlinks"] = False
        try:
            result = snapshot_download(model_id, **kwargs)
        except Exception as exc:
            raise SourceError(
                "Hugging Face download failed for "
                f"{model_id}@{revision}: {redact_text(str(exc))}. "
                "Partial files and resume state were kept in the staging directory."
            ) from exc
        return Path(result)
