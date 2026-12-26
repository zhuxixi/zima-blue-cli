"""Persistent SQLite WAL event ledger (`ZIMA_HOME/events.db`, #315)."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from zima.events.envelope import (
    MAX_PAYLOAD_BYTES,
    MAX_RAW_PAYLOAD_BYTES,
    EventEnvelope,
    _encode_json_bounded,
)
from zima.utils import get_zima_home

DEFAULT_LIST_LIMIT: int = 50
MAX_LIST_LIMIT: int = 1000
_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    thread_key TEXT NOT NULL,
    actor TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    occurred_at TEXT NOT NULL,
    received_at TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    raw_payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_events_source_received
    ON events(source, received_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_events_thread_received
    ON events(thread_key, received_at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS idx_events_received
    ON events(received_at DESC, seq DESC);
"""


def get_events_db_path(zima_home: Optional[Path] = None) -> Path:
    """Return the canonical path to the SQLite event ledger (``<ZIMA_HOME>/events.db``)."""
    base = get_zima_home() if zima_home is None else zima_home
    return base / "events.db"


@dataclass(frozen=True)
class RecordResult:
    """Outcome of recording an :class:`EventEnvelope` into :class:`EventLedger`."""

    status: str  # "recorded" | "duplicate"
    event_id: str
    existing_event_id: Optional[str] = None

    @property
    def is_duplicate(self) -> bool:
        return self.status == "duplicate"


class EventLedger:
    """Zero-external-dependency SQLite WAL event ledger with atomic idempotency.

    Uses short per-operation connections (closed via ``contextlib.closing``)
    paired with persistent WAL journaling, ``busy_timeout``, ``BEGIN IMMEDIATE``
    write transactions, and an in-process ``RLock`` so multi-threaded and
    multi-process callers never fail with ``database is locked`` and Windows
    cleanups never encounter lingering open file handles.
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
            raise RuntimeError("EventLedger was opened in read-only mode")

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
                    for stmt in _SCHEMA_SQL.strip().split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            conn.execute(cleaned)
                    conn.execute("PRAGMA user_version=1")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def journal_mode(self) -> str:
        """Return the active SQLite journal mode (lowercased, e.g. ``'wal'``)."""
        with closing(self._connect()) as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else ""

    @staticmethod
    def _row_to_envelope(row: sqlite3.Row) -> EventEnvelope:
        return EventEnvelope(
            event_id=row["event_id"],
            source=row["source"],
            event_type=row["event_type"],
            thread_key=row["thread_key"],
            actor=row["actor"],
            idempotency_key=row["idempotency_key"],
            occurred_at=row["occurred_at"],
            received_at=row["received_at"],
            payload=json.loads(row["payload_json"]),
            raw_payload=json.loads(row["raw_payload_json"]),
        )

    def record(self, envelope: EventEnvelope) -> RecordResult:
        """Persist ``envelope`` idempotently by ``idempotency_key``.

        Returns:
            ``RecordResult(status='recorded', ...)`` on first insertion, or
            ``RecordResult(status='duplicate', ..., existing_event_id=...)``
            when an entry with the same ``idempotency_key`` already exists.

        Raises:
            ValueError: if ``envelope`` fails validation or collides on
                ``event_id`` with a different ``idempotency_key``.
        """
        self._require_writable()
        errors = envelope.validate()
        if errors:
            raise ValueError("; ".join(errors))

        payload_json = _encode_json_bounded(
            envelope.payload, field_name="payload", max_bytes=MAX_PAYLOAD_BYTES
        )
        raw_payload_json = _encode_json_bounded(
            envelope.raw_payload, field_name="raw_payload", max_bytes=MAX_RAW_PAYLOAD_BYTES
        )

        with self._write_lock:
            with closing(self._connect()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO events (
                            event_id,
                            source,
                            event_type,
                            thread_key,
                            actor,
                            idempotency_key,
                            occurred_at,
                            received_at,
                            payload_json,
                            raw_payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            envelope.event_id,
                            envelope.source,
                            envelope.event_type,
                            envelope.thread_key,
                            envelope.actor,
                            envelope.idempotency_key,
                            envelope.occurred_at,
                            envelope.received_at,
                            payload_json,
                            raw_payload_json,
                        ),
                    )
                    if cur.rowcount == 1:
                        conn.execute("COMMIT")
                        return RecordResult(status="recorded", event_id=envelope.event_id)

                    existing = conn.execute(
                        "SELECT event_id FROM events WHERE idempotency_key = ?",
                        (envelope.idempotency_key,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

        if existing is not None:
            return RecordResult(
                status="duplicate",
                event_id=envelope.event_id,
                existing_event_id=str(existing["event_id"]),
            )
        raise ValueError(f"Duplicate event_id '{envelope.event_id}' with different idempotency_key")

    def get_by_id(self, event_id: str) -> Optional[EventEnvelope]:
        """Fetch one event by ``event_id``, or return ``None`` if not found."""
        cleaned = str(event_id or "").strip()
        if not cleaned:
            return None
        if self._read_only and not self._db_path.exists():
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM events WHERE event_id = ?",
                    (cleaned,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_envelope(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> Optional[EventEnvelope]:
        """Fetch one event by ``idempotency_key``, or return ``None`` if not found."""
        cleaned = str(idempotency_key or "").strip()
        if not cleaned:
            return None
        if self._read_only and not self._db_path.exists():
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM events WHERE idempotency_key = ?",
                    (cleaned,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_envelope(row) if row is not None else None

    def list_events(
        self,
        *,
        source: Optional[str] = None,
        thread_key: Optional[str] = None,
        event_type: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[EventEnvelope]:
        """Query recent events ordered newest-first with optional exact filters."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_LIST_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_LIST_LIMIT}")

        clauses: list[str] = []
        params: list[Any] = []
        if source is not None and source.strip():
            clauses.append("source = ?")
            params.append(source.strip().lower())
        if thread_key is not None and thread_key.strip():
            clauses.append("thread_key = ?")
            params.append(thread_key.strip())
        if event_type is not None and event_type.strip():
            clauses.append("event_type = ?")
            params.append(event_type.strip().lower())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM events {where_sql} ORDER BY received_at DESC, seq DESC LIMIT ?"
        params.append(limit)

        if self._read_only and not self._db_path.exists():
            return []
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_envelope(row) for row in rows]

    def count(
        self,
        *,
        source: Optional[str] = None,
        thread_key: Optional[str] = None,
    ) -> int:
        """Return total number of recorded events matching optional filters."""
        clauses: list[str] = []
        params: list[Any] = []
        if source is not None and source.strip():
            clauses.append("source = ?")
            params.append(source.strip().lower())
        if thread_key is not None and thread_key.strip():
            clauses.append("thread_key = ?")
            params.append(thread_key.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        if self._read_only and not self._db_path.exists():
            return 0
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(f"SELECT COUNT(*) FROM events {where_sql}", params).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return 0
            raise
        return int(row[0]) if row else 0
