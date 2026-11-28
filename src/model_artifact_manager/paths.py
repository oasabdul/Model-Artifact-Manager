"""Identifier validation and path-traversal-safe cache layout.

The on-disk layout is deterministic::

    <cache>/<publisher>/<model>/<encoded-revision>/

Model IDs are restricted to exactly two slash-separated components.  Revisions
may contain slashes (branch names and PR refs), so they are percent-encoded
into a single path component.  ``..`` and absolute paths are always rejected.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
import urllib.parse
from pathlib import Path, PurePosixPath

from .errors import PathSafetyError, ValidationError
from .utils import assert_within

_PUBLISHER_MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
_REVISION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}$")
_DESTINATION_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

RESERVED_ROOT_ENTRIES = frozenset(
    {
        ".cache",  # huggingface_hub local_dir metadata
        ".incomplete",
        "pai-manifest.json",
    }
)

UNSAFE_FORMAT_SUFFIXES = frozenset(
    {".bin", ".pt", ".pth", ".ckpt", ".pickle", ".pkl", ".h5", ".joblib"}
)
WEIGHT_SUFFIXES = frozenset({".safetensors", ".bin", ".gguf", ".onnx", ".pt", ".pth"})


def validate_model_id(value: str) -> str:
    """Validate and return ``publisher/model``; reject traversal and separators."""

    if not isinstance(value, str):
        raise ValidationError("model ID must be text")
    if value != value.strip():
        raise ValidationError(f"model ID must not have leading/trailing whitespace: {value!r}")
    model_id = value
    if not model_id:
        raise ValidationError("model ID must not be empty")
    if "\\" in model_id or "\x00" in model_id or _CONTROL_RE.search(model_id):
        raise PathSafetyError(f"model ID contains forbidden characters: {value!r}")
    if model_id.startswith(("/", ".")) or model_id.endswith("/"):
        raise PathSafetyError(f"model ID must be a relative publisher/model identifier: {value!r}")
    parts = model_id.split("/")
    if len(parts) != 2 or any(not part for part in parts):
        raise ValidationError(
            f"model ID must have exactly two components (publisher/model): {value!r}"
        )
    if ".." in model_id:
        raise PathSafetyError(f"model ID must not contain '..': {value!r}")
    for part in parts:
        if not _PUBLISHER_MODEL_RE.fullmatch(part):
            raise ValidationError(
                "model ID components must match [A-Za-z0-9][A-Za-z0-9._-]{0,95}: "
                f"{value!r}"
            )
    return model_id


def validate_revision(value: str) -> str:
    if not isinstance(value, str):
        raise ValidationError("revision must be text")
    if value != value.strip():
        raise ValidationError(f"revision must not have leading/trailing whitespace: {value!r}")
    revision = value
    if not revision:
        raise ValidationError("revision must not be empty")
    if "\\" in revision or "\x00" in revision or _CONTROL_RE.search(revision):
        raise PathSafetyError(f"revision contains forbidden characters: {value!r}")
    if revision.startswith(("/", ".")) or revision.endswith("/"):
        raise PathSafetyError(f"revision must be a relative git ref or commit: {value!r}")
    if ".." in revision or "//" in revision:
        raise PathSafetyError(f"revision must not contain '..' or empty path segments: {value!r}")
    if not _REVISION_RE.fullmatch(revision):
        raise ValidationError(
            "revision must match [A-Za-z0-9][A-Za-z0-9._/@+-]{0,199}: "
            f"{value!r}"
        )
    return revision


def revision_component(revision: str) -> str:
    """Percent-encode a validated revision into one filesystem component."""

    revision = validate_revision(revision)
    encoded = urllib.parse.quote(revision, safe="")
    if len(encoded) <= 120:
        return encoded
    digest = hashlib.sha256(revision.encode("utf-8")).hexdigest()[:16]
    return f"{encoded[:96]}-{digest}"


def model_key(model_id: str, revision: str) -> str:
    return f"{validate_model_id(model_id)}@{validate_revision(revision)}"


def lock_name(model_id: str, revision: str) -> str:
    return hashlib.sha256(model_key(model_id, revision).encode("utf-8")).hexdigest() + ".lock"


def model_path(cache_root: Path, model_id: str, revision: str) -> Path:
    publisher, model = validate_model_id(model_id).split("/", 1)
    return cache_root / publisher / model / revision_component(revision)


def model_parent(cache_root: Path, model_id: str) -> Path:
    publisher, model = validate_model_id(model_id).split("/", 1)
    return cache_root / publisher / model


def staging_path(cache_root: Path, model_id: str, revision: str) -> Path:
    return model_parent(cache_root, model_id) / f".{revision_component(revision)}.staging"


def safe_model_path(cache_root: Path, model_id: str, revision: str) -> Path:
    """Return the model path after validating it stays under the cache root."""

    path = model_path(cache_root, model_id, revision)
    assert_within(cache_root, path, label="model path")
    return path


def validate_destination_name(value: str) -> str:
    name = value.strip()
    if not _DESTINATION_RE.fullmatch(name):
        raise ValidationError(
            "destination name must match [a-z0-9][a-z0-9._-]{0,63}: " f"{value!r}"
        )
    return name


def validate_relative_path(value: str, *, label: str = "file path") -> str:
    """Validate a manifest-relative POSIX path and reject traversal."""

    if not isinstance(value, str) or not value:
        raise PathSafetyError(f"{label} must be a non-empty relative path")
    if "\x00" in value or _CONTROL_RE.search(value):
        raise PathSafetyError(f"{label} contains control characters: {value!r}")
    if "\\" in value:
        raise PathSafetyError(f"{label} must use POSIX separators: {value!r}")
    if value.startswith("/") or value.startswith("./"):
        raise PathSafetyError(f"{label} must be relative: {value!r}")
    if value.endswith("/") or "//" in value:
        raise PathSafetyError(f"{label} contains an empty segment: {value!r}")
    if len(value) > 4096:
        raise PathSafetyError(f"{label} is too long")
    pure = PurePosixPath(value)
    if pure.is_absolute():
        raise PathSafetyError(f"{label} must be relative: {value!r}")
    for part in value.split("/"):
        if part in {"", ".", ".."}:
            raise PathSafetyError(f"{label} contains a forbidden segment: {value!r}")
        if ":" in part:
            raise PathSafetyError(f"{label} contains a Windows drive/alternate stream: {value!r}")
    return str(pure)


def resolve_manifest_path(base: Path, relative: str) -> Path:
    validated = validate_relative_path(relative)
    candidate = base / validated
    try:
        resolved_base = base.resolve()
        resolved = candidate.resolve()
    except OSError as exc:
        raise PathSafetyError(f"cannot resolve {relative!r}: {exc}") from exc
    if resolved != resolved_base and resolved_base not in resolved.parents:
        raise PathSafetyError(f"manifest path escapes model directory: {relative!r}")
    return candidate


def ensure_no_symlinks(root: Path, candidate: Path) -> None:
    """Reject symlinks between *root* (excluded) and *candidate* (included)."""

    try:
        relative = candidate.absolute().relative_to(root.absolute())
    except ValueError as exc:
        raise PathSafetyError(f"path is outside the model root: {candidate}") from exc
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            raise PathSafetyError(f"refusing to follow symlink: {current}")


def walk_model_files(
    root: Path,
    *,
    exclude_root_entries: frozenset[str] = RESERVED_ROOT_ENTRIES,
) -> list[tuple[str, Path]]:
    """Return sorted ``(relative_posix_path, absolute_path)`` regular files.

    Symlinks anywhere in the tree are rejected.  Reserved root-level entries
    (``.cache``, ``pai-manifest.json``, ``.incomplete``) are skipped.
    """

    if not root.exists():
        raise PathSafetyError(f"directory does not exist: {root}")
    if not root.is_dir():
        raise PathSafetyError(f"not a directory: {root}")
    files: list[tuple[str, Path]] = []
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        dir_path = Path(directory)
        kept_dirs: list[str] = []
        for dirname in dirnames:
            child = dir_path / dirname
            if dir_path == root and dirname in exclude_root_entries:
                continue
            if child.is_symlink():
                raise PathSafetyError(f"refusing to follow directory symlink: {child}")
            kept_dirs.append(dirname)
        dirnames[:] = sorted(kept_dirs)
        for filename in sorted(filenames):
            path = dir_path / filename
            if dir_path == root and filename in exclude_root_entries:
                continue
            if path.is_symlink():
                raise PathSafetyError(f"refusing to follow file symlink: {path}")
            try:
                info = path.lstat()
            except OSError as exc:
                raise PathSafetyError(f"cannot inspect {path}: {exc}") from exc
            if not stat.S_ISREG(info.st_mode):
                raise PathSafetyError(f"not a regular file: {path}")
            relative = path.relative_to(root).as_posix()
            files.append((validate_relative_path(relative), path))
    files.sort(key=lambda item: item[0])
    return files


def looks_like_model_dir(files: list[tuple[str, Path]]) -> bool:
    if not files:
        return False
    basenames = {PurePosixPath(relative).name for relative, _ in files}
    if "config.json" in basenames:
        return True
    return any(PurePosixPath(relative).suffix.lower() in WEIGHT_SUFFIXES for relative, _ in files)


def unsafe_format_warnings(files: list[tuple[str, Path]] | list[str]) -> list[str]:
    names = [item[0] if isinstance(item, tuple) else item for item in files]
    warnings: list[str] = []
    has_pickle = any(PurePosixPath(name).suffix.lower() in UNSAFE_FORMAT_SUFFIXES for name in names)
    if has_pickle:
        warnings.append(
            "pickle-based weights (.bin/.pt/.pth/.ckpt/.pickle) can execute code when loaded; "
            "prefer safetensors"
        )
    if any(PurePosixPath(name).suffix.lower() == ".py" for name in names):
        warnings.append(
            "repository contains Python files; inspect custom code before enabling "
            "trust_remote_code"
        )
    return warnings


def check_source_safety(source: Path) -> Path:
    expanded = source.expanduser()
    if expanded.is_symlink():
        raise PathSafetyError("import source must not be a symlink")
    resolved = expanded.resolve()
    if resolved == Path(resolved.anchor):
        raise PathSafetyError("refusing to import a filesystem root")
    if resolved == Path.home().resolve():
        raise PathSafetyError("refusing to import the home directory as a model")
    if not resolved.exists():
        raise ValidationError(f"import source does not exist: {source}")
    if not resolved.is_dir():
        raise ValidationError("import source must be a directory (archives are not extracted)")
    return resolved


def safe_destination_path(root: Path, model_id: str, revision: str) -> Path:
    publisher, model = validate_model_id(model_id).split("/", 1)
    target = root / publisher / model / revision_component(revision)
    assert_within(root, target, label="destination model path")
    return target
