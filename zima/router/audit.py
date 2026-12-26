"""SQLite WAL audit store for event routing & actor authorization decisions (#319)."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from zima.events.envelope import now_utc_iso
from zima.events.ledger import get_events_db_path

VALID_AUDIT_DECISIONS: frozenset[str] = frozenset(
    {"matched", "denied_actor", "no_match", "observed_only"}
)
DEFAULT_AUDIT_LIMIT: int = 50
MAX_AUDIT_LIMIT: int = 1000

_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0

_AUDIT_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS route_audits (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT NOT NULL,
    route_code TEXT,
    decision TEXT NOT NULL,
    reason TEXT NOT NULL,
    actor TEXT NOT NULL,
    target_pjob TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_route_audits_event_id
    ON route_audits(event_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_route_audits_decision_created
    ON route_audits(decision, created_at DESC);
"""


@dataclass(frozen=True)
class RouteAuditRecord:
    """Single audit entry written to ``route_audits`` inside ``ZIMA_HOME/events.db``."""

    id: int
    event_id: str
    route_code: Optional[str]
    decision: str
    reason: str
    actor: str
    target_pjob: Optional[str]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "event_id": self.event_id,
            "route_code": self.route_code,
            "decision": self.decision,
            "reason": self.reason,
            "actor": self.actor,
            "target_pjob": self.target_pjob,
            "created_at": self.created_at,
        }


class RouteAuditStore:
    """Persists route matching and fail-closed actor denial reasons in ``events.db``."""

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
            raise RuntimeError("RouteAuditStore was opened in read-only mode")

    def _connect_rw(self) -> sqlite3.Connection:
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
        return self._connect_ro() if self._read_only else self._connect_rw()

    def _init_db(self) -> None:
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute("BEGIN IMMEDIATE")
                try:
                    for stmt in _AUDIT_SCHEMA_SQL.strip().split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            conn.execute(cleaned)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> RouteAuditRecord:
        return RouteAuditRecord(
            id=int(row["id"]),
            event_id=str(row["event_id"]),
            route_code=str(row["route_code"]) if row["route_code"] is not None else None,
            decision=str(row["decision"]),
            reason=str(row["reason"]),
            actor=str(row["actor"]),
            target_pjob=str(row["target_pjob"]) if row["target_pjob"] is not None else None,
            created_at=str(row["created_at"]),
        )

    def record_decision(
        self,
        *,
        event_id: str,
        decision: str,
        reason: str,
        actor: str,
        route_code: Optional[str] = None,
        target_pjob: Optional[str] = None,
    ) -> RouteAuditRecord:
        """Record a single routing or authorization decision in ``route_audits``."""
        self._require_writable()
        if decision not in VALID_AUDIT_DECISIONS:
            raise ValueError(
                f"Invalid audit decision '{decision}': expected one of "
                f"{sorted(VALID_AUDIT_DECISIONS)}"
            )
        clean_event_id = str(event_id or "").strip()
        if not clean_event_id:
            raise ValueError("event_id cannot be empty")
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO route_audits (
                            event_id, route_code, decision, reason, actor, target_pjob, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_event_id,
                            route_code,
                            decision,
                            str(reason or "")[:1000],
                            str(actor or "unknown")[:128],
                            target_pjob,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM route_audits WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_record(row)

    def record_evaluation(
        self,
        evaluation: Any,
        *,
        event_id_override: Optional[str] = None,
    ) -> list[RouteAuditRecord]:
        """Persist all matched/denied decisions (or a ``no_match`` row) for an evaluation."""
        self._require_writable()
        target_event_id = event_id_override or evaluation.event_id
        written: list[RouteAuditRecord] = []
        for item in evaluation.matched:
            written.append(
                self.record_decision(
                    event_id=target_event_id,
                    route_code=item.route_code,
                    decision="matched",
                    reason=item.reason,
                    actor=evaluation.actor,
                    target_pjob=item.pjob_code,
                )
            )
        for denied in evaluation.denied:
            written.append(
                self.record_decision(
                    event_id=target_event_id,
                    route_code=denied.route_code,
                    decision="denied_actor",
                    reason=denied.reason,
                    actor=evaluation.actor,
                    target_pjob=denied.pjob_code,
                )
            )
        for obs in getattr(evaluation, "observed", ()):
            written.append(
                self.record_decision(
                    event_id=target_event_id,
                    route_code=obs.route_code,
                    decision="observed_only",
                    reason=obs.reason,
                    actor=evaluation.actor,
                    target_pjob=obs.pjob_code,
                )
            )
        if (
            not evaluation.matched
            and not evaluation.denied
            and not getattr(evaluation, "observed", ())
        ):
            written.append(
                self.record_decision(
                    event_id=target_event_id,
                    route_code=None,
                    decision="no_match",
                    reason=f"no enabled route matched event ({evaluation.source}/{evaluation.event_type})",
                    actor=evaluation.actor,
                    target_pjob=None,
                )
            )
        return written

    def list_audits(
        self,
        *,
        event_id: Optional[str] = None,
        decision: Optional[str] = None,
        limit: int = DEFAULT_AUDIT_LIMIT,
    ) -> list[RouteAuditRecord]:
        """List routing audit records ordered newest-first."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_AUDIT_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_AUDIT_LIMIT}")
        if decision is not None and decision.strip():
            norm_decision = decision.strip().lower()
            if norm_decision not in VALID_AUDIT_DECISIONS:
                raise ValueError(
                    f"Invalid decision '{decision}': expected one of "
                    f"{sorted(VALID_AUDIT_DECISIONS)}"
                )
        else:
            norm_decision = None

        if self._read_only and not self._db_path.exists():
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if event_id is not None and event_id.strip():
            clauses.append("event_id = ?")
            params.append(event_id.strip())
        if norm_decision is not None:
            clauses.append("decision = ?")
            params.append(norm_decision)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM route_audits {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)

        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_record(row) for row in rows]
