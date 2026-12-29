"""SQLite-backed project memory with provenance and revision history.

A record is scoped to a canonical project path.  SQLite gives durable writes,
atomic updates, and safe access from separate agent sessions/processes without
needing a vector database.
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence


class MemoryErrorBase(Exception):
    """Base class for memory-specific failures."""


class MemoryNotFoundError(MemoryErrorBase):
    """The requested key does not exist in this project."""


class MemoryAlreadyExistsError(MemoryErrorBase):
    """write() only creates; use update() for an existing key."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_project(project: str | Path) -> str:
    """Return the stable identity used to scope records: canonical path."""

    raw = str(project).strip()
    if not raw:
        raise ValueError("project path must not be empty")
    return str(Path(raw).expanduser().resolve())


def _normalize_sources(sources: Mapping[str, Any] | Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    if isinstance(sources, Mapping):
        incoming: Sequence[Mapping[str, Any]] = [sources]
    else:
        incoming = sources
    if not incoming:
        raise ValueError("at least one source is required (file + locator/excerpt)")

    normalized: list[dict[str, str]] = []
    for index, source in enumerate(incoming):
        if not isinstance(source, Mapping):
            raise ValueError(f"source[{index}] must be an object")
        file = str(source.get("file", "")).strip()
        if not file:
            raise ValueError(f"source[{index}].file is required")
        item = {"file": file}
        for field in ("locator", "excerpt", "sha256", "observed_at"):
            value = source.get(field)
            if value is not None and str(value).strip():
                item[field] = str(value).strip()
        if "locator" not in item and "excerpt" not in item:
            raise ValueError(f"source[{index}] needs a locator or excerpt")
        normalized.append(item)
    return normalized


def _normalize_value(value: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("value must be a JSON object")
    # Round-trip through JSON now so non-serializable values fail before writing.
    return json.loads(json.dumps(dict(value), ensure_ascii=False))


@dataclass(frozen=True)
class MemoryRecord:
    id: int
    project: str
    kind: str
    key: str
    value: dict[str, Any]
    sources: list[dict[str, str]]
    revision: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "project": self.project,
            "kind": self.kind,
            "key": self.key,
            "value": self.value,
            "sources": self.sources,
            "revision": self.revision,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "MemoryRecord":
        return cls(
            id=int(row["id"]),
            project=row["project"],
            kind=row["kind"],
            key=row["key"],
            value=json.loads(row["value"]),
            sources=json.loads(row["sources"]),
            revision=int(row["revision"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )


class ProjectMemoryStore:
    """Long-term memory provider with write/find+read/update/delete actions."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connection(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.db_path), timeout=15, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 15000")
        try:
            if write:
                connection.execute("BEGIN IMMEDIATE")
            yield connection
            if write and connection.in_transaction:
                connection.execute("COMMIT")
        except BaseException:
            if write and connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def _init_schema(self) -> None:
        with self._connection() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    sources TEXT NOT NULL,
                    revision INTEGER NOT NULL CHECK (revision >= 1),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE (project, key)
                );
                CREATE INDEX IF NOT EXISTS idx_memories_project
                    ON memories (project);
                CREATE INDEX IF NOT EXISTS idx_memories_project_kind
                    ON memories (project, kind);
                CREATE TABLE IF NOT EXISTS memory_revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    memory_id INTEGER NOT NULL,
                    project TEXT NOT NULL,
                    key TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    action TEXT NOT NULL,
                    snapshot TEXT NOT NULL,
                    reason TEXT,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_revisions_project_key
                    ON memory_revisions (project, key, revision);
                """
            )

    @staticmethod
    def _snapshot(record: MemoryRecord) -> str:
        return json.dumps(
            {"value": record.value, "sources": record.sources, "kind": record.kind},
            ensure_ascii=False,
            sort_keys=True,
        )

    @staticmethod
    def _escape_like(term: str) -> str:
        return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def write(
        self,
        project: str | Path,
        key: str,
        value: Mapping[str, Any],
        sources: Mapping[str, Any] | Sequence[Mapping[str, Any]],
        *,
        kind: str = "fact",
    ) -> MemoryRecord:
        """Create a new memory.  Existing keys must be changed with update()."""

        project_id = normalize_project(project)
        key = str(key).strip()
        kind = str(kind).strip()
        if not key or not kind:
            raise ValueError("key and kind must not be empty")
        clean_value = _normalize_value(value)
        clean_sources = _normalize_sources(sources)
        now = _utc_now()

        with self._connection(write=True) as connection:
            existing = connection.execute(
                "SELECT id FROM memories WHERE project = ? AND key = ?",
                (project_id, key),
            ).fetchone()
            if existing:
                raise MemoryAlreadyExistsError(
                    f"memory already exists for project={project_id!r}, key={key!r}; "
                    "use update()"
                )
            cursor = connection.execute(
                """
                INSERT INTO memories
                    (project, kind, key, value, sources, revision, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    project_id,
                    kind,
                    key,
                    json.dumps(clean_value, ensure_ascii=False, sort_keys=True),
                    json.dumps(clean_sources, ensure_ascii=False),
                    now,
                    now,
                ),
            )
            row = connection.execute(
                "SELECT * FROM memories WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            record = MemoryRecord.from_row(row)
            connection.execute(
                """
                INSERT INTO memory_revisions
                    (memory_id, project, key, revision, action, snapshot, reason, recorded_at)
                VALUES (?, ?, ?, ?, 'write', ?, ?, ?)
                """,
                (
                    record.id,
                    project_id,
                    key,
                    record.revision,
                    self._snapshot(record),
                    "initial write",
                    now,
                ),
            )
            return record

    def read(self, project: str | Path, key: str) -> MemoryRecord:
        """Read one record by project and key."""

        project_id = normalize_project(project)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM memories WHERE project = ? AND key = ?",
                (project_id, str(key).strip()),
            ).fetchone()
        if row is None:
            raise MemoryNotFoundError(
                f"memory not found for project={project_id!r}, key={str(key).strip()!r}"
            )
        return MemoryRecord.from_row(row)

    def find(
        self,
        project: str | Path,
        query: str | None = None,
        *,
        kind: str | None = None,
        key: str | None = None,
        limit: int = 20,
    ) -> list[MemoryRecord]:
        """Find records for one project.

        query is whitespace-separated AND search over key/kind/value/sources.
        Retrieval never crosses project boundaries.
        """

        if limit < 1 or limit > 500:
            raise ValueError("limit must be between 1 and 500")
        project_id = normalize_project(project)
        clauses = ["project = ?"]
        params: list[Any] = [project_id]
        if key is not None:
            clauses.append("key = ?")
            params.append(str(key).strip())
        if kind is not None:
            clauses.append("kind = ?")
            params.append(str(kind).strip())
        if query:
            terms = [term for term in re.split(r"\s+", query.strip()) if term]
            for term in terms:
                pattern = f"%{self._escape_like(term)}%"
                clauses.append(
                    "("
                    "key LIKE ? ESCAPE '\\' OR kind LIKE ? ESCAPE '\\' "
                    "OR value LIKE ? ESCAPE '\\' OR sources LIKE ? ESCAPE '\\'"
                    ")"
                )
                params.extend([pattern, pattern, pattern, pattern])
        params.append(limit)
        sql = (
            "SELECT * FROM memories WHERE "
            + " AND ".join(clauses)
            + " ORDER BY updated_at DESC, id DESC LIMIT ?"
        )
        with self._connection() as connection:
            rows = connection.execute(sql, params).fetchall()
        return [MemoryRecord.from_row(row) for row in rows]

    def update(
        self,
        project: str | Path,
        key: str,
        *,
        value: Mapping[str, Any] | None = None,
        sources: Mapping[str, Any] | Sequence[Mapping[str, Any]] | None = None,
        kind: str | None = None,
        reason: str = "updated",
    ) -> MemoryRecord:
        """Replace value/sources/kind, increment revision, and retain a snapshot."""

        if value is None and sources is None and kind is None:
            raise ValueError("update needs at least one of value, sources, kind")
        project_id = normalize_project(project)
        key = str(key).strip()
        now = _utc_now()
        clean_value = _normalize_value(value) if value is not None else None
        clean_sources = _normalize_sources(sources) if sources is not None else None
        clean_kind = str(kind).strip() if kind is not None else None
        if clean_kind == "":
            raise ValueError("kind must not be empty")

        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM memories WHERE project = ? AND key = ?",
                (project_id, key),
            ).fetchone()
            if row is None:
                raise MemoryNotFoundError(
                    f"memory not found for project={project_id!r}, key={key!r}"
                )
            old = MemoryRecord.from_row(row)
            new_value = clean_value if clean_value is not None else old.value
            new_sources = clean_sources if clean_sources is not None else old.sources
            new_kind = clean_kind if clean_kind is not None else old.kind
            connection.execute(
                """
                UPDATE memories
                   SET kind = ?, value = ?, sources = ?, revision = ?, updated_at = ?
                 WHERE id = ?
                """,
                (
                    new_kind,
                    json.dumps(new_value, ensure_ascii=False, sort_keys=True),
                    json.dumps(new_sources, ensure_ascii=False),
                    old.revision + 1,
                    now,
                    old.id,
                ),
            )
            updated_row = connection.execute(
                "SELECT * FROM memories WHERE id = ?", (old.id,)
            ).fetchone()
            updated = MemoryRecord.from_row(updated_row)
            connection.execute(
                """
                INSERT INTO memory_revisions
                    (memory_id, project, key, revision, action, snapshot, reason, recorded_at)
                VALUES (?, ?, ?, ?, 'update', ?, ?, ?)
                """,
                (
                    updated.id,
                    project_id,
                    key,
                    updated.revision,
                    self._snapshot(updated),
                    reason,
                    now,
                ),
            )
            return updated

    def delete(self, project: str | Path, key: str) -> MemoryRecord:
        """Delete a record while retaining its final snapshot in revision history."""

        project_id = normalize_project(project)
        key = str(key).strip()
        now = _utc_now()
        with self._connection(write=True) as connection:
            row = connection.execute(
                "SELECT * FROM memories WHERE project = ? AND key = ?",
                (project_id, key),
            ).fetchone()
            if row is None:
                raise MemoryNotFoundError(
                    f"memory not found for project={project_id!r}, key={key!r}"
                )
            record = MemoryRecord.from_row(row)
            connection.execute("DELETE FROM memories WHERE id = ?", (record.id,))
            connection.execute(
                """
                INSERT INTO memory_revisions
                    (memory_id, project, key, revision, action, snapshot, reason, recorded_at)
                VALUES (?, ?, ?, ?, 'delete', ?, ?, ?)
                """,
                (
                    record.id,
                    project_id,
                    key,
                    record.revision,
                    self._snapshot(record),
                    "deleted",
                    now,
                ),
            )
            return record

    def history(self, project: str | Path, key: str) -> list[dict[str, Any]]:
        """Return append-only snapshots for audit/debugging."""

        project_id = normalize_project(project)
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT revision, action, snapshot, reason, recorded_at
                  FROM memory_revisions
                 WHERE project = ? AND key = ?
                 ORDER BY id ASC
                """,
                (project_id, str(key).strip()),
            ).fetchall()
        result = []
        for row in rows:
            result.append(
                {
                    "revision": int(row["revision"]),
                    "action": row["action"],
                    "snapshot": json.loads(row["snapshot"]),
                    "reason": row["reason"],
                    "recorded_at": row["recorded_at"],
                }
            )
        return result

    def count(self, project: str | Path) -> int:
        project_id = normalize_project(project)
        with self._connection() as connection:
            row = connection.execute(
                "SELECT COUNT(*) AS n FROM memories WHERE project = ?",
                (project_id,),
            ).fetchone()
        return int(row["n"])
