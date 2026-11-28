"""Exception hierarchy for model-artifact-manager."""

from __future__ import annotations


class ModelCacheError(Exception):
    """Base class for expected, user-facing failures."""

    exit_code = 1
    error_type = "model_cache_error"


class ConfigError(ModelCacheError):
    error_type = "config_error"


class ValidationError(ModelCacheError):
    error_type = "validation_error"


class PathSafetyError(ValidationError):
    error_type = "path_traversal"


class ManifestError(ModelCacheError):
    error_type = "manifest_error"


class RegistryError(ModelCacheError):
    error_type = "registry_error"


class LockError(ModelCacheError):
    error_type = "lock_error"


class ModelNotFoundError(ModelCacheError):
    error_type = "model_not_found"


class ConflictError(ModelCacheError):
    error_type = "conflict"


class LeaseActiveError(ConflictError):
    error_type = "lease_active"


class QuotaExceededError(ModelCacheError):
    error_type = "quota_exceeded"


class FreeSpaceError(ModelCacheError):
    error_type = "insufficient_space"


class SourceError(ModelCacheError):
    error_type = "source_error"


class IncompleteDownloadError(SourceError):
    error_type = "incomplete_download"


class ChecksumMismatchError(ModelCacheError):
    error_type = "checksum_mismatch"

    def __init__(self, message: str, *, path: str | None = None,
                 expected: str | None = None, actual: str | None = None) -> None:
        super().__init__(message)
        self.path = path
        self.expected = expected
        self.actual = actual


class DistributionError(ModelCacheError):
    error_type = "distribution_error"


class ImportErrorDetail(ModelCacheError):
    error_type = "import_error"
