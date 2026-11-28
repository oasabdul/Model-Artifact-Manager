"""SQLite registry: models, files, leases, destinations, and usage events.

Every write happens in one SQLite transaction.  Filesystem mutations are
coordinated separately with :mod:`model_artifact_manager.locks`; callers that
change both the registry and files acquire the per-model lock before the
registry lock.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .errors import LeaseActiveError, RegistryError
from .locks import registry_lock
from .utils import ensure_directory

SCHEMA_VERSION = 1

_SCHEMA = """
CREATE TABLE IF NOT EXISTS models (
    model_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    source TEXT NOT NULL,
    path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    file_count INTEGER NOT NULL CHECK (file_count >= 0),
    license TEXT,
    downloaded_at TEXT NOT NULL,
    last_verified_at TEXT,
    status TEXT NOT NULL DEFAULT 'ready',
    manifest_hash TEXT NOT NULL,
    last_accessed_at TEXT NOT NULL,
    PRIMARY KEY (model_id, revision)
);

CREATE TABLE IF NOT EXISTS files (
    model_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    relative_path TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    sha256 TEXT,
    verified INTEGER NOT NULL CHECK (verified IN (0, 1)),
    PRIMARY KEY (model_id, revision, relative_path),
    FOREIGN KEY (model_id, revision) REFERENCES models(model_id, revision) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS leases (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    owner TEXT NOT NULL,
    acquired_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    UNIQUE (model_id, revision, owner),
    FOREIGN KEY (model_id, revision) REFERENCES models(model_id, revision) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS leases_model_idx ON leases(model_id, revision);

CREATE TABLE IF NOT EXISTS destinations (
    name TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    config_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    action TEXT NOT NULL,
    at TEXT NOT NULL,
    detail TEXT
);

CREATE INDEX IF NOT EXISTS usage_model_idx ON usage(model_id, revision, at);
"""


@dataclass(frozen=True)
class ModelRecord:
    model_id: str
    revision: str
    source: str
    path: str
    size_bytes: int
    file_count: int
    license: str | None
    downloaded_at: str
    last_verified_at: str | None
    status: str
    manifest_hash: str
    last_accessed_at: str


@dataclass(frozen=True)
class FileRecord:
    relative_path: str
    size_bytes: int
    sha256: str | None
    verified: bool


@dataclass(frozen=True)
class LeaseRecord:
    model_id: str
    revision: str
    owner: str
    acquired_at: str
    heartbeat_at: str


@dataclass(frozen=True)
class UsageRecord:
    model_id: str
    revision: str
    action: str
    at: str
    detail: dict[str, object]


@dataclass(frozen=True)
class DestinationRecord:
    name: str
    type: str
    config: dict[str, object]


class Registry:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.state_dir = path.parent

    def initialize(self) -> None:
        ensure_directory(self.state_dir, mode=0o700)
        with registry_lock(self.state_dir):
            try:
                with self._connect() as connection:
                    connection.execute("PRAGMA journal_mode=WAL")
                    version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                    if version > SCHEMA_VERSION:
                        raise RegistryError(
                            f"registry schema version {version} is newer than supported "
                            f"version {SCHEMA_VERSION}: {self.path}"
                        )
                    connection.executescript(_SCHEMA)
                    if version < SCHEMA_VERSION:
                        connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                    connection.commit()
            except sqlite3.Error as exc:
                raise RegistryError(f"cannot initialize registry {self.path}: {exc}") from exc

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        try:
            connection = sqlite3.connect(str(self.path), timeout=30)
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot open registry {self.path}: {exc}") from exc
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute("PRAGMA synchronous=FULL")
            yield connection
        finally:
            self._secure_files()
            connection.close()

    def _secure_files(self) -> None:
        if os.name != "posix":
            return
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.path) + suffix)
            try:
                os.chmod(candidate, 0o600)
            except OSError:
                pass

    # -- models ---------------------------------------------------------

    def upsert_model(self, model: ModelRecord, files: list[FileRecord]) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    """
                    INSERT INTO models (
                        model_id, revision, source, path, size_bytes, file_count, license,
                        downloaded_at, last_verified_at, status, manifest_hash, last_accessed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(model_id, revision) DO UPDATE SET
                        source=excluded.source,
                        path=excluded.path,
                        size_bytes=excluded.size_bytes,
                        file_count=excluded.file_count,
                        license=excluded.license,
                        downloaded_at=excluded.downloaded_at,
                        last_verified_at=excluded.last_verified_at,
                        status=excluded.status,
                        manifest_hash=excluded.manifest_hash,
                        last_accessed_at=excluded.last_accessed_at
                    """,
                    (
                        model.model_id,
                        model.revision,
                        model.source,
                        model.path,
                        model.size_bytes,
                        model.file_count,
                        model.license,
                        model.downloaded_at,
                        model.last_verified_at,
                        model.status,
                        model.manifest_hash,
                        model.last_accessed_at,
                    ),
                )
                connection.execute(
                    "DELETE FROM files WHERE model_id=? AND revision=?",
                    (model.model_id, model.revision),
                )
                connection.executemany(
                    """
                    INSERT INTO files (
                        model_id, revision, relative_path, size_bytes, sha256, verified
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            model.model_id,
                            model.revision,
                            item.relative_path,
                            item.size_bytes,
                            item.sha256,
                            1 if item.verified else 0,
                        )
                        for item in files
                    ],
                )
        except sqlite3.Error as exc:
            raise RegistryError(
                f"cannot register model {model.model_id}@{model.revision}: {exc}"
            ) from exc

    def get_model(self, model_id: str, revision: str) -> ModelRecord | None:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM models WHERE model_id=? AND revision=?",
                    (model_id, revision),
                ).fetchone()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot read registry: {exc}") from exc
        return _model_from_row(row) if row is not None else None

    def list_models(self) -> list[ModelRecord]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM models ORDER BY model_id, revision"
                ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot list registry: {exc}") from exc
        return [_model_from_row(row) for row in rows]

    def list_files(self, model_id: str, revision: str) -> list[FileRecord]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT relative_path, size_bytes, sha256, verified
                    FROM files WHERE model_id=? AND revision=? ORDER BY relative_path
                    """,
                    (model_id, revision),
                ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot read file registry: {exc}") from exc
        return [
            FileRecord(
                relative_path=str(row["relative_path"]),
                size_bytes=int(row["size_bytes"]),
                sha256=str(row["sha256"]) if row["sha256"] is not None else None,
                verified=bool(row["verified"]),
            )
            for row in rows
        ]

    def delete_model(self, model_id: str, revision: str) -> bool:
        try:
            with self._connect() as connection, connection:
                cursor = connection.execute(
                    "DELETE FROM models WHERE model_id=? AND revision=?",
                    (model_id, revision),
                )
                deleted = cursor.rowcount > 0
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot delete model registry entry: {exc}") from exc
        return deleted

    def touch_accessed(self, model_id: str, revision: str, at: str) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    "UPDATE models SET last_accessed_at=? WHERE model_id=? AND revision=?",
                    (at, model_id, revision),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot update access time: {exc}") from exc

    def set_verified(self, model_id: str, revision: str, at: str) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    "UPDATE models SET last_verified_at=? WHERE model_id=? AND revision=?",
                    (at, model_id, revision),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot update verification time: {exc}") from exc

    def set_status(self, model_id: str, revision: str, status: str) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    "UPDATE models SET status=? WHERE model_id=? AND revision=?",
                    (status, model_id, revision),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot update status: {exc}") from exc

    # -- leases ---------------------------------------------------------

    def acquire_lease(
        self, model_id: str, revision: str, owner: str, *, at: str
    ) -> LeaseRecord:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    """
                    INSERT INTO leases (model_id, revision, owner, acquired_at, heartbeat_at)
                    VALUES (?, ?, ?, ?, ?)
                    ON CONFLICT(model_id, revision, owner)
                    DO UPDATE SET heartbeat_at=excluded.heartbeat_at
                    """,
                    (model_id, revision, owner, at, at),
                )
                row = connection.execute(
                    """
                    SELECT * FROM leases WHERE model_id=? AND revision=? AND owner=?
                    """,
                    (model_id, revision, owner),
                ).fetchone()
        except sqlite3.IntegrityError as exc:
            raise RegistryError(
                f"cannot lease unregistered model {model_id}@{revision}"
            ) from exc
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot acquire lease: {exc}") from exc
        if row is None:
            raise RegistryError("lease insert did not return a row")
        return _lease_from_row(row)

    def list_leases(self, model_id: str, revision: str) -> list[LeaseRecord]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT * FROM leases WHERE model_id=? AND revision=? ORDER BY owner
                    """,
                    (model_id, revision),
                ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot list leases: {exc}") from exc
        return [_lease_from_row(row) for row in rows]

    def release_lease(self, model_id: str, revision: str, owner: str) -> int:
        try:
            with self._connect() as connection, connection:
                cursor = connection.execute(
                    "DELETE FROM leases WHERE model_id=? AND revision=? AND owner=?",
                    (model_id, revision, owner),
                )
                return int(cursor.rowcount)
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot release lease: {exc}") from exc

    def release_all_leases(self, model_id: str, revision: str) -> int:
        try:
            with self._connect() as connection, connection:
                cursor = connection.execute(
                    "DELETE FROM leases WHERE model_id=? AND revision=?",
                    (model_id, revision),
                )
                return int(cursor.rowcount)
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot release leases: {exc}") from exc

    def expire_stale_leases(
        self, model_id: str, revision: str, *, before: str
    ) -> list[LeaseRecord]:
        try:
            with self._connect() as connection, connection:
                rows = connection.execute(
                    """
                    SELECT * FROM leases
                    WHERE model_id=? AND revision=? AND heartbeat_at < ?
                    ORDER BY owner
                    """,
                    (model_id, revision, before),
                ).fetchall()
                connection.execute(
                    """
                    DELETE FROM leases
                    WHERE model_id=? AND revision=? AND heartbeat_at < ?
                    """,
                    (model_id, revision, before),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot expire stale leases: {exc}") from exc
        return [_lease_from_row(row) for row in rows]

    # -- usage and destinations ----------------------------------------

    def record_usage(
        self,
        model_id: str,
        revision: str,
        action: str,
        *,
        at: str,
        detail: dict[str, object] | None = None,
    ) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    "INSERT INTO usage (model_id, revision, action, at, detail) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (model_id, revision, action, at, json.dumps(detail or {}, sort_keys=True)),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot record usage event: {exc}") from exc

    def recent_usage(self, model_id: str, revision: str, *, limit: int = 10) -> list[UsageRecord]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    """
                    SELECT model_id, revision, action, at, detail FROM usage
                    WHERE model_id=? AND revision=? ORDER BY id DESC LIMIT ?
                    """,
                    (model_id, revision, limit),
                ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot read usage: {exc}") from exc
        records: list[UsageRecord] = []
        for row in rows:
            try:
                detail = json.loads(row["detail"] or "{}")
            except json.JSONDecodeError:
                detail = {}
            records.append(
                UsageRecord(
                    model_id=str(row["model_id"]),
                    revision=str(row["revision"]),
                    action=str(row["action"]),
                    at=str(row["at"]),
                    detail=detail if isinstance(detail, dict) else {},
                )
            )
        return records

    def upsert_destination(self, name: str, type_: str, config_json: str) -> None:
        try:
            with self._connect() as connection, connection:
                connection.execute(
                    """
                    INSERT INTO destinations (name, type, config_json)
                    VALUES (?, ?, ?)
                    ON CONFLICT(name)
                    DO UPDATE SET type=excluded.type, config_json=excluded.config_json
                    """,
                    (name, type_, config_json),
                )
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot store destination {name}: {exc}") from exc

    def list_destinations(self) -> list[DestinationRecord]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT name, type, config_json FROM destinations ORDER BY name"
                ).fetchall()
        except sqlite3.Error as exc:
            raise RegistryError(f"cannot list destinations: {exc}") from exc
        records: list[DestinationRecord] = []
        for row in rows:
            try:
                config = json.loads(row["config_json"])
            except json.JSONDecodeError:
                config = {}
            records.append(
                DestinationRecord(
                    name=str(row["name"]),
                    type=str(row["type"]),
                    config=config if isinstance(config, dict) else {},
                )
            )
        return records


def _model_from_row(row: sqlite3.Row) -> ModelRecord:
    return ModelRecord(
        model_id=str(row["model_id"]),
        revision=str(row["revision"]),
        source=str(row["source"]),
        path=str(row["path"]),
        size_bytes=int(row["size_bytes"]),
        file_count=int(row["file_count"]),
        license=str(row["license"]) if row["license"] is not None else None,
        downloaded_at=str(row["downloaded_at"]),
        last_verified_at=str(row["last_verified_at"]) if row["last_verified_at"] else None,
        status=str(row["status"]),
        manifest_hash=str(row["manifest_hash"]),
        last_accessed_at=str(row["last_accessed_at"]),
    )


def _lease_from_row(row: sqlite3.Row) -> LeaseRecord:
    return LeaseRecord(
        model_id=str(row["model_id"]),
        revision=str(row["revision"]),
        owner=str(row["owner"]),
        acquired_at=str(row["acquired_at"]),
        heartbeat_at=str(row["heartbeat_at"]),
    )


class LeaseProtection:
    """Convenience helpers for active-lease checks."""

    @staticmethod
    def active(leases: list[LeaseRecord], *, heartbeat_after: str) -> list[LeaseRecord]:
        return [lease for lease in leases if lease.heartbeat_at >= heartbeat_after]

    @staticmethod
    def stale(leases: list[LeaseRecord], *, heartbeat_after: str) -> list[LeaseRecord]:
        return [lease for lease in leases if lease.heartbeat_at < heartbeat_after]

    @staticmethod
    def ensure_removable(leases: list[LeaseRecord], *, force: bool) -> None:
        if leases and not force:
            owners = ", ".join(sorted(lease.owner for lease in leases))
            raise LeaseActiveError(
                f"model is leased by: {owners}; release the lease first or use --force"
            )
