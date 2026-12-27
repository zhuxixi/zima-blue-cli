"""Persistent SQLite WAL cursor & backoff store for Pull sources (`source_cursors`, #350)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from zima.events.envelope import normalize_utc_timestamp, now_utc_iso
from zima.events.ledger import get_events_db_path
from zima.sources.polling import validate_cursor

_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0
MAX_LAST_ERROR_CHARS: int = 1_024

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS source_cursors (
    source_name TEXT PRIMARY KEY,
    cursor TEXT,
    last_poll_at TEXT,
    last_success_at TEXT,
    consecutive_errors INTEGER NOT NULL DEFAULT 0,
    next_poll_at TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
"""

_MIGRATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_success_at", "TEXT"),
    ("consecutive_errors", "INTEGER NOT NULL DEFAULT 0"),
    ("next_poll_at", "TEXT"),
    ("last_error", "TEXT NOT NULL DEFAULT ''"),
    ("updated_at", "TEXT NOT NULL DEFAULT ''"),
)


@dataclass(frozen=True)
class SourceCursorRecord:
    """Persisted checkpoint and health/backoff state for one Pull source."""

    source_name: str
    cursor: Optional[str] = None
    last_poll_at: Optional[str] = None
    last_success_at: Optional[str] = None
    consecutive_errors: int = 0
    next_poll_at: Optional[str] = None
    last_error: str = ""
    updated_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "cursor": self.cursor,
            "last_poll_at": self.last_poll_at,
            "last_success_at": self.last_success_at,
            "consecutive_errors": self.consecutive_errors,
            "next_poll_at": self.next_poll_at,
            "last_error": self.last_error,
            "updated_at": self.updated_at,
        }


def _truncate_error(text: str, max_chars: int = MAX_LAST_ERROR_CHARS) -> str:
    cleaned = str(text or "").strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[: max(0, max_chars - 3)] + "..."


class SourceCursorStore:
    """SQLite WAL store backing the ``source_cursors`` table in ``ZIMA_HOME/events.db``.

    Follows the same short-lived connection + ``BEGIN IMMEDIATE`` + ``RLock`` +
    strict zero-create ``read_only=True`` pattern as :class:`EventLedger`.
    """

    def __init__(self, db_path: Optional[Path] = None, *, read_only: bool = False) -> None:
        self._db_path = get_events_db_path() if db_path is None else Path(db_path)
        self._read_only = read_only
        self._write_lock = threading.RLock()
        if not self._read_only:
            self._init_db()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _require_writable(self) -> None:
        if self._read_only:
            raise RuntimeError("SourceCursorStore was opened in read-only mode")

    def _connect_ro(self) -> sqlite3.Connection:
        uri_base = self._db_path.resolve().as_uri()
        conn: Optional[sqlite3.Connection] = None
        try:
            conn = sqlite3.connect(
                f"{uri_base}?mode=ro",
                uri=True,
                timeout=_CONNECT_TIMEOUT_SECONDS,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except sqlite3.OperationalError:
            if conn is not None:
                conn.close()
            conn = sqlite3.connect(
                f"{uri_base}?mode=ro&immutable=1",
                uri=True,
                timeout=_CONNECT_TIMEOUT_SECONDS,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            return conn

    def _connect_for_read(self) -> sqlite3.Connection:
        return self._connect_ro() if self._read_only else self._connect()

    def _connect(self) -> sqlite3.Connection:
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=_CONNECT_TIMEOUT_SECONDS,
            isolation_level=None,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _init_db(self) -> None:
        with self._write_lock:
            with closing(self._connect()) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(_SCHEMA_SQL)
                    cols = {
                        str(row["name"])
                        for row in conn.execute("PRAGMA table_info(source_cursors)").fetchall()
                    }
                    for col_name, col_def in _MIGRATION_COLUMNS:
                        if col_name not in cols:
                            conn.execute(
                                f"ALTER TABLE source_cursors ADD COLUMN {col_name} {col_def}"
                            )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> SourceCursorRecord:
        keys = set(row.keys())
        raw_errs = row["consecutive_errors"] if "consecutive_errors" in keys else 0
        try:
            err_count = int(raw_errs) if raw_errs is not None else 0
        except (TypeError, ValueError):
            err_count = 0
        return SourceCursorRecord(
            source_name=str(row["source_name"]),
            cursor=str(row["cursor"]) if "cursor" in keys and row["cursor"] is not None else None,
            last_poll_at=(
                str(row["last_poll_at"])
                if "last_poll_at" in keys and row["last_poll_at"] is not None
                else None
            ),
            last_success_at=(
                str(row["last_success_at"])
                if "last_success_at" in keys and row["last_success_at"] is not None
                else None
            ),
            consecutive_errors=max(0, err_count),
            next_poll_at=(
                str(row["next_poll_at"])
                if "next_poll_at" in keys and row["next_poll_at"] is not None
                else None
            ),
            last_error=str(row["last_error"] or "") if "last_error" in keys else "",
            updated_at=str(row["updated_at"] or "") if "updated_at" in keys else "",
        )

    def get(self, source_name: str) -> Optional[SourceCursorRecord]:
        """Return persisted cursor record for ``source_name``, or ``None`` if absent."""
        cleaned = str(source_name or "").strip().lower()
        if not cleaned:
            return None
        if self._read_only and not self._db_path.exists():
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM source_cursors WHERE source_name = ?",
                    (cleaned,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_record(row) if row is not None else None

    def list_all(self) -> list[SourceCursorRecord]:
        """Return all persisted cursor records ordered by ``source_name``."""
        if self._read_only and not self._db_path.exists():
            return []
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(
                    "SELECT * FROM source_cursors ORDER BY source_name ASC"
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_record(row) for row in rows]

    def record_success(
        self,
        source_name: str,
        *,
        cursor: Optional[str],
        cursor_provided: bool = True,
        polled_at: Optional[str] = None,
        next_poll_at: Optional[str] = None,
    ) -> SourceCursorRecord:
        """Atomically advance cursor (when provided) and reset error/backoff counters."""
        self._require_writable()
        cleaned = str(source_name or "").strip().lower()
        if not cleaned:
            raise ValueError("source_name cannot be empty")
        if cursor_provided:
            validate_cursor(cursor)

        now = (
            now_utc_iso()
            if polled_at is None
            else normalize_utc_timestamp(polled_at, field_name="polled_at")
        )
        norm_next = (
            normalize_utc_timestamp(next_poll_at, field_name="next_poll_at")
            if next_poll_at is not None
            else None
        )

        with self._write_lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    existing = conn.execute(
                        "SELECT cursor FROM source_cursors WHERE source_name = ?",
                        (cleaned,),
                    ).fetchone()
                    final_cursor = (
                        cursor
                        if cursor_provided
                        else (
                            str(existing["cursor"])
                            if existing is not None and existing["cursor"] is not None
                            else None
                        )
                    )
                    conn.execute(
                        """
                        INSERT INTO source_cursors (
                            source_name,
                            cursor,
                            last_poll_at,
                            last_success_at,
                            consecutive_errors,
                            next_poll_at,
                            last_error,
                            updated_at
                        ) VALUES (?, ?, ?, ?, 0, ?, '', ?)
                        ON CONFLICT(source_name) DO UPDATE SET
                            cursor = excluded.cursor,
                            last_poll_at = excluded.last_poll_at,
                            last_success_at = excluded.last_success_at,
                            consecutive_errors = 0,
                            next_poll_at = excluded.next_poll_at,
                            last_error = '',
                            updated_at = excluded.updated_at
                        """,
                        (cleaned, final_cursor, now, now, norm_next, now),
                    )
                    row = conn.execute(
                        "SELECT * FROM source_cursors WHERE source_name = ?",
                        (cleaned,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        return self._row_to_record(row)

    def record_error(
        self,
        source_name: str,
        *,
        error: str,
        polled_at: Optional[str] = None,
        next_poll_at: Optional[str] = None,
    ) -> SourceCursorRecord:
        """Record a failed poll without advancing ``cursor``, incrementing error count."""
        self._require_writable()
        cleaned = str(source_name or "").strip().lower()
        if not cleaned:
            raise ValueError("source_name cannot be empty")

        now = (
            now_utc_iso()
            if polled_at is None
            else normalize_utc_timestamp(polled_at, field_name="polled_at")
        )
        norm_next = (
            normalize_utc_timestamp(next_poll_at, field_name="next_poll_at")
            if next_poll_at is not None
            else None
        )
        err_text = _truncate_error(error)

        with self._write_lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO source_cursors (
                            source_name,
                            cursor,
                            last_poll_at,
                            last_success_at,
                            consecutive_errors,
                            next_poll_at,
                            last_error,
                            updated_at
                        ) VALUES (?, NULL, ?, NULL, 1, ?, ?, ?)
                        ON CONFLICT(source_name) DO UPDATE SET
                            last_poll_at = excluded.last_poll_at,
                            consecutive_errors = source_cursors.consecutive_errors + 1,
                            next_poll_at = excluded.next_poll_at,
                            last_error = excluded.last_error,
                            updated_at = excluded.updated_at
                        """,
                        (cleaned, now, norm_next, err_text, now),
                    )
                    row = conn.execute(
                        "SELECT * FROM source_cursors WHERE source_name = ?",
                        (cleaned,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        return self._row_to_record(row)

    def set_cursor(
        self,
        source_name: str,
        cursor: Optional[str],
    ) -> SourceCursorRecord:
        """Administratively set or reset a source cursor and clear error/backoff state."""
        self._require_writable()
        cleaned = str(source_name or "").strip().lower()
        if not cleaned:
            raise ValueError("source_name cannot be empty")
        validate_cursor(cursor)
        now = now_utc_iso()

        with self._write_lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO source_cursors (
                            source_name,
                            cursor,
                            last_poll_at,
                            last_success_at,
                            consecutive_errors,
                            next_poll_at,
                            last_error,
                            updated_at
                        ) VALUES (?, ?, NULL, NULL, 0, NULL, '', ?)
                        ON CONFLICT(source_name) DO UPDATE SET
                            cursor = excluded.cursor,
                            consecutive_errors = 0,
                            next_poll_at = NULL,
                            last_error = '',
                            updated_at = excluded.updated_at
                        """,
                        (cleaned, cursor, now),
                    )
                    row = conn.execute(
                        "SELECT * FROM source_cursors WHERE source_name = ?",
                        (cleaned,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        return self._row_to_record(row)
