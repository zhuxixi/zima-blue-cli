"""SQLite WAL Ticket, immutable Mandate, and multi-thread subscription store (#321)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional, Sequence

from zima.events.envelope import now_utc_iso
from zima.events.ledger import get_events_db_path
from zima.events.semantic import normalize_correlation_key

VALID_TICKET_STATUSES: frozenset[str] = frozenset({"open", "in_progress", "blocked", "closed"})
VALID_SUBSCRIPTION_MODES: frozenset[str] = frozenset({"observe", "authorize"})
DEFAULT_TICKET_LIMIT: int = 50
MAX_TICKET_LIMIT: int = 500
AUTO_CORRELATE_LINKED_BY_PREFIX: str = "auto-correlate:"
DEFAULT_MAX_AUTO_CREATED_TICKETS_PER_SOURCE: int = 100

_SOURCE_NAMESPACE_ALIASES: dict[str, frozenset[str]] = {
    "generic-webhook": frozenset({"generic-webhook", "webhook"}),
}


def is_auto_correlated_link(linked_by: str) -> bool:
    """Return True iff ``linked_by`` marks an automatic observe-correlation link."""
    cleaned = str(linked_by or "").strip().lower()
    return cleaned == "auto-correlate" or cleaned.startswith(AUTO_CORRELATE_LINKED_BY_PREFIX)


def source_owns_key_namespace(key: str, source: str) -> bool:
    """Return True iff ``key`` (``<namespace>:<rest>``) belongs to ``source``'s namespace."""
    clean_source = str(source or "").strip().lower()
    clean_key = str(key or "").strip()
    if not clean_source or ":" not in clean_key:
        return False
    prefix = clean_key.split(":", 1)[0].strip().lower()
    if not prefix:
        return False
    allowed = _SOURCE_NAMESPACE_ALIASES.get(clean_source, frozenset({clean_source}))
    return prefix in allowed


_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0

_TICKETS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'blocked', 'closed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_tickets_status_updated
    ON tickets(status, updated_at DESC);

CREATE TABLE IF NOT EXISTS ticket_threads (
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
    thread_key TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('observe', 'authorize')),
    linked_at TEXT NOT NULL,
    linked_by TEXT NOT NULL DEFAULT 'system',
    PRIMARY KEY (ticket_id, thread_key)
);
CREATE INDEX IF NOT EXISTS idx_ticket_threads_thread_mode
    ON ticket_threads(thread_key, mode);

CREATE TABLE IF NOT EXISTS mandates (
    mandate_id TEXT PRIMARY KEY,
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
    granted_by TEXT NOT NULL,
    trigger_event_id TEXT NOT NULL,
    thread_key TEXT NOT NULL,
    route_code TEXT,
    target_pjob TEXT,
    scope_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mandates_ticket_created
    ON mandates(ticket_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_mandates_trigger_event
    ON mandates(trigger_event_id);

CREATE TRIGGER IF NOT EXISTS trg_mandates_no_update
BEFORE UPDATE ON mandates
BEGIN
    SELECT RAISE(ABORT, 'mandates are immutable');
END;

CREATE TRIGGER IF NOT EXISTS trg_mandates_no_delete
BEFORE DELETE ON mandates
BEGIN
    SELECT RAISE(ABORT, 'mandates are immutable');
END;

CREATE TABLE IF NOT EXISTS mandate_executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    mandate_id TEXT NOT NULL REFERENCES mandates(mandate_id),
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id),
    pjob_code TEXT NOT NULL,
    execution_id TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mandate_executions_execution_id
    ON mandate_executions(execution_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_mandate_executions_mandate_id
    ON mandate_executions(mandate_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_mandate_executions_ticket_id
    ON mandate_executions(ticket_id, id DESC);

CREATE TABLE IF NOT EXISTS ticket_correlations (
    correlation_key TEXT NOT NULL,
    ticket_id TEXT NOT NULL REFERENCES tickets(ticket_id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL DEFAULT 'system',
    PRIMARY KEY (correlation_key, ticket_id)
);
CREATE INDEX IF NOT EXISTS idx_ticket_correlations_ticket
    ON ticket_correlations(ticket_id);
CREATE INDEX IF NOT EXISTS idx_ticket_correlations_key
    ON ticket_correlations(correlation_key);
"""


def _validate_id(value: str, label: str) -> str:
    cleaned = str(value or "").strip()
    if not cleaned or not _ID_RE.match(cleaned):
        raise ValueError(
            f"Invalid {label} '{value}': must start with alphanumeric and contain only "
            "alphanumerics, '.', '_', ':', '-' (max 128 chars)"
        )
    return cleaned


@dataclass(frozen=True)
class Ticket:
    """Upper-level trackable work item spanning one or more Threads."""

    ticket_id: str
    title: str
    status: str
    created_at: str
    updated_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "title": self.title,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "metadata": dict(self.metadata),
        }


@dataclass(frozen=True)
class TicketThread:
    """Many-to-many link between a Ticket and a Thread with an explicit permission mode."""

    ticket_id: str
    thread_key: str
    mode: str  # "observe" | "authorize"
    linked_at: str
    linked_by: str = "system"

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "thread_key": self.thread_key,
            "mode": self.mode,
            "linked_at": self.linked_at,
            "linked_by": self.linked_by,
        }


@dataclass(frozen=True)
class Mandate:
    """Immutable authorization grant issued when an authorized event triggers execution."""

    mandate_id: str
    ticket_id: str
    granted_by: str
    trigger_event_id: str
    thread_key: str
    route_code: Optional[str]
    target_pjob: Optional[str]
    scope: dict[str, Any]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "mandate_id": self.mandate_id,
            "ticket_id": self.ticket_id,
            "granted_by": self.granted_by,
            "trigger_event_id": self.trigger_event_id,
            "thread_key": self.thread_key,
            "route_code": self.route_code,
            "target_pjob": self.target_pjob,
            "scope": dict(self.scope),
            "created_at": self.created_at,
        }

    def render_summary_markdown(self) -> str:
        """Render a deterministic Markdown summary of this immutable Mandate for Agent context."""
        scope_json = json.dumps(
            self.scope, indent=2, ensure_ascii=False, sort_keys=True, default=str
        )
        lines = [
            f"# Execution Mandate: `{self.mandate_id}`",
            "",
            f"- **Ticket**: `{self.ticket_id}`",
            f"- **Granted By**: `{self.granted_by}`",
            f"- **Trigger Event**: `{self.trigger_event_id}`",
            f"- **Origin Thread**: `{self.thread_key}`",
            f"- **Route**: `{self.route_code or 'direct'}`",
            f"- **Target PJob**: `{self.target_pjob or 'unspecified'}`",
            f"- **Issued At**: `{self.created_at}`",
            "- **Authorized Scope**:",
            "```json",
            scope_json,
            "```",
            "",
            "> This Mandate is immutable. Operate strictly within the authorized scope above.",
            "",
        ]
        return "\n".join(lines)


@dataclass(frozen=True)
class MandateExecutionAudit:
    """Execution audit record joined with immutable Mandate provenance."""

    id: int
    mandate_id: str
    ticket_id: str
    pjob_code: str
    execution_id: str
    status: str
    created_at: str
    granted_by: str
    trigger_event_id: str
    thread_key: str
    scope: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "mandate_id": self.mandate_id,
            "ticket_id": self.ticket_id,
            "pjob_code": self.pjob_code,
            "execution_id": self.execution_id,
            "status": self.status,
            "created_at": self.created_at,
            "granted_by": self.granted_by,
            "trigger_event_id": self.trigger_event_id,
            "thread_key": self.thread_key,
            "scope": dict(self.scope),
        }


@dataclass(frozen=True)
class CorrelationResult:
    """Result of cross-channel Ticket correlation via ``correlation_keys`` (#351)."""

    ticket_ids: tuple[str, ...] = ()
    created_ticket_id: Optional[str] = None
    linked_mode: str = "observe"
    correlation_keys: tuple[str, ...] = ()


def _normalize_unique_correlation_keys(keys: Optional[Sequence[str]]) -> list[str]:
    if not keys:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in keys:
        norm = normalize_correlation_key(raw)
        if norm not in seen:
            seen.add(norm)
            result.append(norm)
    return result


class TicketStore:
    """SQLite WAL store for Tickets, Ticket-Thread links, immutable Mandates, and audits."""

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
            raise RuntimeError("TicketStore was opened in read-only mode")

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
                conn.executescript(_TICKETS_SCHEMA_SQL)

    @staticmethod
    def _row_to_ticket(row: sqlite3.Row) -> Ticket:
        return Ticket(
            ticket_id=str(row["ticket_id"]),
            title=str(row["title"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            metadata=json.loads(row["metadata_json"] or "{}"),
        )

    @staticmethod
    def _row_to_thread_link(row: sqlite3.Row) -> TicketThread:
        return TicketThread(
            ticket_id=str(row["ticket_id"]),
            thread_key=str(row["thread_key"]),
            mode=str(row["mode"]),
            linked_at=str(row["linked_at"]),
            linked_by=str(row["linked_by"]),
        )

    @staticmethod
    def _row_to_mandate(row: sqlite3.Row) -> Mandate:
        return Mandate(
            mandate_id=str(row["mandate_id"]),
            ticket_id=str(row["ticket_id"]),
            granted_by=str(row["granted_by"]),
            trigger_event_id=str(row["trigger_event_id"]),
            thread_key=str(row["thread_key"]),
            route_code=str(row["route_code"]) if row["route_code"] is not None else None,
            target_pjob=str(row["target_pjob"]) if row["target_pjob"] is not None else None,
            scope=json.loads(row["scope_json"] or "{}"),
            created_at=str(row["created_at"]),
        )

    @staticmethod
    def _row_to_exec_audit(row: sqlite3.Row) -> MandateExecutionAudit:
        return MandateExecutionAudit(
            id=int(row["id"]),
            mandate_id=str(row["mandate_id"]),
            ticket_id=str(row["ticket_id"]),
            pjob_code=str(row["pjob_code"]),
            execution_id=str(row["execution_id"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            granted_by=str(row["granted_by"]),
            trigger_event_id=str(row["trigger_event_id"]),
            thread_key=str(row["thread_key"]),
            scope=json.loads(row["scope_json"] or "{}"),
        )

    def create_ticket(
        self,
        title: str,
        *,
        ticket_id: Optional[str] = None,
        status: str = "open",
        metadata: Optional[dict[str, Any]] = None,
    ) -> Ticket:
        """Create a new Ticket work item."""
        self._require_writable()
        clean_title = str(title or "").strip()
        if not clean_title:
            raise ValueError("title cannot be empty")
        norm_status = str(status or "").strip().lower()
        if norm_status not in VALID_TICKET_STATUSES:
            raise ValueError(
                f"Invalid ticket status '{status}': expected one of {sorted(VALID_TICKET_STATUSES)}"
            )
        clean_id = (
            _validate_id(ticket_id, "ticket_id")
            if ticket_id is not None
            else f"tkt_{uuid.uuid4().hex[:12]}"
        )
        meta_dict = dict(metadata) if metadata is not None else {}
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    conn.execute(
                        """
                        INSERT INTO tickets (
                            ticket_id, title, status, created_at, updated_at, metadata_json
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_id,
                            clean_title[:512],
                            norm_status,
                            now,
                            now,
                            json.dumps(meta_dict, ensure_ascii=False, sort_keys=True),
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM tickets WHERE ticket_id = ?", (clean_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except sqlite3.IntegrityError as exc:
                    conn.execute("ROLLBACK")
                    raise ValueError(f"Ticket '{clean_id}' already exists") from exc
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_ticket(row)

    def get_ticket(self, ticket_id: str) -> Optional[Ticket]:
        """Fetch a Ticket by ``ticket_id`` (read-only safe)."""
        clean_id = str(ticket_id or "").strip()
        if not clean_id or (self._read_only and not self._db_path.exists()):
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM tickets WHERE ticket_id = ?", (clean_id,)
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_ticket(row) if row is not None else None

    def list_tickets(
        self,
        *,
        status: Optional[str] = None,
        limit: int = DEFAULT_TICKET_LIMIT,
    ) -> list[Ticket]:
        """List tickets ordered newest-updated first."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_TICKET_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_TICKET_LIMIT}")
        norm_status: Optional[str] = None
        if status is not None and status.strip():
            norm_status = status.strip().lower()
            if norm_status not in VALID_TICKET_STATUSES:
                raise ValueError(
                    f"Invalid ticket status '{status}': expected one of "
                    f"{sorted(VALID_TICKET_STATUSES)}"
                )
        if self._read_only and not self._db_path.exists():
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if norm_status is not None:
            clauses.append("status = ?")
            params.append(norm_status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM tickets {where_sql} ORDER BY updated_at DESC, ticket_id ASC LIMIT ?"
        params.append(limit)
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_ticket(row) for row in rows]

    def update_ticket_status(self, ticket_id: str, status: str) -> Ticket:
        """Update status of an existing Ticket."""
        self._require_writable()
        clean_id = _validate_id(ticket_id, "ticket_id")
        norm_status = str(status or "").strip().lower()
        if norm_status not in VALID_TICKET_STATUSES:
            raise ValueError(
                f"Invalid ticket status '{status}': expected one of {sorted(VALID_TICKET_STATUSES)}"
            )
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        "UPDATE tickets SET status = ?, updated_at = ? WHERE ticket_id = ?",
                        (norm_status, now, clean_id),
                    )
                    if cur.rowcount == 0:
                        conn.execute("ROLLBACK")
                        raise ValueError(f"Ticket '{clean_id}' not found")
                    row = conn.execute(
                        "SELECT * FROM tickets WHERE ticket_id = ?", (clean_id,)
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_ticket(row)

    def link_thread(
        self,
        ticket_id: str,
        thread_key: str,
        *,
        mode: str = "observe",
        linked_by: str = "system",
    ) -> TicketThread:
        """Link a ``thread_key`` to ``ticket_id`` with subscription mode ``observe`` or ``authorize``."""
        self._require_writable()
        clean_id = _validate_id(ticket_id, "ticket_id")
        clean_thread = str(thread_key or "").strip()
        if not clean_thread:
            raise ValueError("thread_key cannot be empty")
        norm_mode = str(mode or "").strip().lower()
        if norm_mode not in VALID_SUBSCRIPTION_MODES:
            raise ValueError(
                f"Invalid subscription mode '{mode}': expected one of "
                f"{sorted(VALID_SUBSCRIPTION_MODES)}"
            )
        clean_actor = str(linked_by or "system").strip() or "system"
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    exists = conn.execute(
                        "SELECT 1 FROM tickets WHERE ticket_id = ?", (clean_id,)
                    ).fetchone()
                    if exists is None:
                        conn.execute("ROLLBACK")
                        raise ValueError(f"Ticket '{clean_id}' not found")
                    conn.execute(
                        """
                        INSERT INTO ticket_threads (
                            ticket_id, thread_key, mode, linked_at, linked_by
                        ) VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(ticket_id, thread_key) DO UPDATE SET
                            mode = excluded.mode,
                            linked_at = excluded.linked_at,
                            linked_by = excluded.linked_by
                        """,
                        (clean_id, clean_thread, norm_mode, now, clean_actor[:128]),
                    )
                    conn.execute(
                        "UPDATE tickets SET updated_at = ? WHERE ticket_id = ?",
                        (now, clean_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM ticket_threads WHERE ticket_id = ? AND thread_key = ?",
                        (clean_id, clean_thread),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_thread_link(row)

    def list_ticket_threads(self, ticket_id: str) -> list[TicketThread]:
        """Return all Thread subscriptions attached to ``ticket_id``."""
        clean_id = str(ticket_id or "").strip()
        if not clean_id or (self._read_only and not self._db_path.exists()):
            return []
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(
                    """
                    SELECT * FROM ticket_threads
                    WHERE ticket_id = ?
                    ORDER BY linked_at ASC, thread_key ASC
                    """,
                    (clean_id,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_thread_link(row) for row in rows]

    def get_tickets_for_thread(
        self,
        thread_key: str,
        *,
        mode: Optional[str] = None,
        include_closed: bool = False,
    ) -> list[tuple[Ticket, TicketThread]]:
        """Find Tickets subscribed to ``thread_key`` (optionally filtered by mode)."""
        clean_thread = str(thread_key or "").strip()
        if not clean_thread or (self._read_only and not self._db_path.exists()):
            return []
        norm_mode: Optional[str] = None
        if mode is not None and mode.strip():
            norm_mode = mode.strip().lower()
            if norm_mode not in VALID_SUBSCRIPTION_MODES:
                raise ValueError(
                    f"Invalid subscription mode '{mode}': expected one of "
                    f"{sorted(VALID_SUBSCRIPTION_MODES)}"
                )

        clauses = ["tt.thread_key = ?"]
        params: list[Any] = [clean_thread]
        if norm_mode is not None:
            clauses.append("tt.mode = ?")
            params.append(norm_mode)
        if not include_closed:
            clauses.append("t.status != 'closed'")

        sql = f"""
            SELECT
                t.ticket_id AS t_ticket_id,
                t.title AS t_title,
                t.status AS t_status,
                t.created_at AS t_created_at,
                t.updated_at AS t_updated_at,
                t.metadata_json AS t_metadata_json,
                tt.ticket_id AS tt_ticket_id,
                tt.thread_key AS tt_thread_key,
                tt.mode AS tt_mode,
                tt.linked_at AS tt_linked_at,
                tt.linked_by AS tt_linked_by
            FROM ticket_threads tt
            JOIN tickets t ON t.ticket_id = tt.ticket_id
            WHERE {' AND '.join(clauses)}
            ORDER BY t.created_at ASC, t.ticket_id ASC
        """
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise

        results: list[tuple[Ticket, TicketThread]] = []
        for row in rows:
            ticket = Ticket(
                ticket_id=str(row["t_ticket_id"]),
                title=str(row["t_title"]),
                status=str(row["t_status"]),
                created_at=str(row["t_created_at"]),
                updated_at=str(row["t_updated_at"]),
                metadata=json.loads(row["t_metadata_json"] or "{}"),
            )
            link = TicketThread(
                ticket_id=str(row["tt_ticket_id"]),
                thread_key=str(row["tt_thread_key"]),
                mode=str(row["tt_mode"]),
                linked_at=str(row["tt_linked_at"]),
                linked_by=str(row["tt_linked_by"]),
            )
            results.append((ticket, link))
        return results

    def classify_thread_subscription(
        self,
        thread_key: str,
        *,
        include_auto_observe: bool = False,
    ) -> tuple[list[str], list[str]]:
        """Return ``(authorize_ticket_ids, observe_ticket_ids)`` for non-closed Tickets.

        By default (``include_auto_observe=False``), automatic correlation links
        (``linked_by`` starting with ``auto-correlate:``) are excluded from
        ``observe_ticket_ids`` so they never trigger the #321 pre-route observe-only
        lockout gate reserved for explicit operator-granted observe pins.
        """
        pairs = self.get_tickets_for_thread(thread_key, include_closed=False)
        authorize_ids: list[str] = []
        observe_ids: list[str] = []
        for ticket, link in pairs:
            if link.mode == "authorize":
                authorize_ids.append(ticket.ticket_id)
            elif include_auto_observe or not is_auto_correlated_link(link.linked_by):
                observe_ids.append(ticket.ticket_id)
        return authorize_ids, observe_ids

    def issue_mandate(
        self,
        *,
        ticket_id: str,
        granted_by: str,
        trigger_event_id: str,
        thread_key: str,
        scope: Optional[dict[str, Any]] = None,
        route_code: Optional[str] = None,
        target_pjob: Optional[str] = None,
        mandate_id: Optional[str] = None,
    ) -> Mandate:
        """Issue an immutable Mandate bound to a Ticket and triggering Event."""
        self._require_writable()
        clean_ticket_id = _validate_id(ticket_id, "ticket_id")
        clean_granted_by = str(granted_by or "").strip()
        if not clean_granted_by:
            raise ValueError("granted_by cannot be empty")
        clean_event_id = str(trigger_event_id or "").strip()
        if not clean_event_id:
            raise ValueError("trigger_event_id cannot be empty")
        clean_thread = str(thread_key or "").strip()
        if not clean_thread:
            raise ValueError("thread_key cannot be empty")
        clean_mandate_id = (
            _validate_id(mandate_id, "mandate_id")
            if mandate_id is not None
            else f"mnd_{uuid.uuid4().hex[:12]}"
        )
        scope_dict = dict(scope) if scope is not None else {}
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    exists = conn.execute(
                        "SELECT 1 FROM tickets WHERE ticket_id = ?", (clean_ticket_id,)
                    ).fetchone()
                    if exists is None:
                        conn.execute("ROLLBACK")
                        raise ValueError(f"Ticket '{clean_ticket_id}' not found")
                    conn.execute(
                        """
                        INSERT INTO mandates (
                            mandate_id, ticket_id, granted_by, trigger_event_id,
                            thread_key, route_code, target_pjob, scope_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_mandate_id,
                            clean_ticket_id,
                            clean_granted_by[:128],
                            clean_event_id,
                            clean_thread,
                            route_code,
                            target_pjob,
                            json.dumps(scope_dict, ensure_ascii=False, sort_keys=True),
                            now,
                        ),
                    )
                    conn.execute(
                        "UPDATE tickets SET updated_at = ? WHERE ticket_id = ?",
                        (now, clean_ticket_id),
                    )
                    row = conn.execute(
                        "SELECT * FROM mandates WHERE mandate_id = ?",
                        (clean_mandate_id,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except sqlite3.IntegrityError as exc:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise ValueError(f"Mandate '{clean_mandate_id}' already exists") from exc
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_mandate(row)

    def get_mandate(self, mandate_id: str) -> Optional[Mandate]:
        """Fetch an immutable Mandate by ``mandate_id`` (read-only safe)."""
        clean_id = str(mandate_id or "").strip()
        if not clean_id or (self._read_only and not self._db_path.exists()):
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM mandates WHERE mandate_id = ?", (clean_id,)
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_mandate(row) if row is not None else None

    def list_mandates(
        self,
        *,
        ticket_id: Optional[str] = None,
        trigger_event_id: Optional[str] = None,
        granted_by: Optional[str] = None,
        limit: int = DEFAULT_TICKET_LIMIT,
    ) -> list[Mandate]:
        """List immutable Mandates ordered newest-first."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_TICKET_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_TICKET_LIMIT}")
        if self._read_only and not self._db_path.exists():
            return []
        clauses: list[str] = []
        params: list[Any] = []
        if ticket_id is not None and ticket_id.strip():
            clauses.append("ticket_id = ?")
            params.append(ticket_id.strip())
        if trigger_event_id is not None and trigger_event_id.strip():
            clauses.append("trigger_event_id = ?")
            params.append(trigger_event_id.strip())
        if granted_by is not None and granted_by.strip():
            clauses.append("granted_by = ?")
            params.append(granted_by.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = (
            f"SELECT * FROM mandates {where_sql} ORDER BY created_at DESC, mandate_id DESC LIMIT ?"
        )
        params.append(limit)
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_mandate(row) for row in rows]

    def add_correlation_keys(
        self,
        ticket_id: str,
        keys: Sequence[str],
        *,
        created_by: str = "system",
    ) -> list[str]:
        """Attach normalized cross-channel ``correlation_keys`` to an existing Ticket."""
        self._require_writable()
        clean_id = _validate_id(ticket_id, "ticket_id")
        norm_keys = _normalize_unique_correlation_keys(keys)
        if not norm_keys:
            return []
        clean_actor = str(created_by or "system").strip() or "system"
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    exists = conn.execute(
                        "SELECT 1 FROM tickets WHERE ticket_id = ?", (clean_id,)
                    ).fetchone()
                    if exists is None:
                        conn.execute("ROLLBACK")
                        raise ValueError(f"Ticket '{clean_id}' not found")
                    for key in norm_keys:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO ticket_correlations (
                                correlation_key, ticket_id, created_at, created_by
                            ) VALUES (?, ?, ?, ?)
                            """,
                            (key, clean_id, now, clean_actor[:128]),
                        )
                    conn.execute(
                        "UPDATE tickets SET updated_at = ? WHERE ticket_id = ?",
                        (now, clean_id),
                    )
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        return norm_keys

    def list_ticket_correlations(self, ticket_id: str) -> list[str]:
        """Return sorted ``correlation_keys`` registered on ``ticket_id`` (read-only safe)."""
        clean_id = str(ticket_id or "").strip()
        if not clean_id or (self._read_only and not self._db_path.exists()):
            return []
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(
                    """
                    SELECT correlation_key FROM ticket_correlations
                    WHERE ticket_id = ?
                    ORDER BY correlation_key ASC
                    """,
                    (clean_id,),
                ).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [str(row["correlation_key"]) for row in rows]

    def find_tickets_by_correlation_keys(
        self,
        keys: Sequence[str],
        *,
        include_closed: bool = False,
        exclude_untrusted: bool = False,
    ) -> list[Ticket]:
        """Find Tickets indexed by any of ``keys`` in deterministic creation order."""
        norm_keys: list[str] = []
        seen: set[str] = set()
        for raw in keys:
            try:
                norm = normalize_correlation_key(raw)
            except ValueError:
                continue
            if norm not in seen:
                seen.add(norm)
                norm_keys.append(norm)
        if not norm_keys or (self._read_only and not self._db_path.exists()):
            return []

        placeholders = ", ".join("?" for _ in norm_keys)
        status_clause = "" if include_closed else "AND t.status != 'closed'"
        sql = f"""
            SELECT DISTINCT t.*
            FROM ticket_correlations tc
            JOIN tickets t ON t.ticket_id = tc.ticket_id
            WHERE tc.correlation_key IN ({placeholders}) {status_clause}
            ORDER BY t.created_at ASC, t.ticket_id ASC
        """
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, tuple(norm_keys)).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        tickets = [self._row_to_ticket(row) for row in rows]
        if exclude_untrusted:
            tickets = [t for t in tickets if not bool(t.metadata.get("untrusted_origin"))]
        return tickets

    def correlate_thread_by_keys(
        self,
        thread_key: str,
        correlation_keys: Sequence[str],
        *,
        actor: str = "system",
        title: Optional[str] = None,
        allow_create: bool = True,
        mode: str = "observe",
        source: Optional[str] = None,
        trusted_create: bool = True,
        max_auto_tickets_per_source: Optional[int] = DEFAULT_MAX_AUTO_CREATED_TICKETS_PER_SOURCE,
    ) -> CorrelationResult:
        """Link ``thread_key`` to Tickets matching ``correlation_keys`` (default ``observe``).

        Security invariants (#351):
        - Defaults to ``mode='observe'`` so unauthenticated/external channels can never
          gain ``authorize`` execution rights merely by supplying a known correlation key.
        - Auto-created ``observe`` links are tagged with ``linked_by='auto-correlate:<actor>'``
          so they are distinguishable from explicit operator-pinned observe links and never
          lock out subsequent authorized routes on the same thread.
        - Never downgrades an existing ``authorize`` link to ``observe`` and never overwrites
          an explicit operator ``observe`` link.
        - When ``source`` is supplied on an ``observe`` path:
          1. Refuses to auto-link a ``thread_key`` whose namespace does not belong to ``source``.
          2. When creating a new Ticket, registers only ``correlation_keys`` whose namespace
             belongs to ``source`` (prevents cross-namespace key squatting) and enforces a
             per-source cap on open auto-created Tickets.
        - When ``trusted_create=False``, auto-created Tickets are marked ``untrusted_origin=True``
          and excluded from ``allow_correlated_authorize`` lookups.
        - When matching existing Tickets, does NOT write extra unverified correlation keys
          from the incoming event onto those existing Tickets (prevents cross-ticket
          pollution by spoofed multi-key payloads).
        """
        self._require_writable()
        clean_thread = str(thread_key or "").strip()
        if not clean_thread:
            raise ValueError("thread_key cannot be empty")
        norm_mode = str(mode or "").strip().lower()
        if norm_mode not in VALID_SUBSCRIPTION_MODES:
            raise ValueError(
                f"Invalid subscription mode '{mode}': expected one of "
                f"{sorted(VALID_SUBSCRIPTION_MODES)}"
            )
        norm_keys = _normalize_unique_correlation_keys(correlation_keys)
        if not norm_keys:
            return CorrelationResult(linked_mode=norm_mode)

        clean_source = str(source or "").strip().lower() or None
        if clean_source is not None and norm_mode == "observe":
            if not source_owns_key_namespace(clean_thread, clean_source):
                return CorrelationResult(linked_mode=norm_mode)

        clean_actor = str(actor or "system").strip() or "system"
        if norm_mode == "observe":
            link_actor = (
                clean_actor
                if is_auto_correlated_link(clean_actor)
                else f"{AUTO_CORRELATE_LINKED_BY_PREFIX}{clean_actor}"
            )[:128]
        else:
            link_actor = clean_actor[:128]

        now = now_utc_iso()
        placeholders = ", ".join("?" for _ in norm_keys)
        recorded_keys: list[str] = list(norm_keys)

        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    matched_rows = conn.execute(
                        f"""
                        SELECT DISTINCT t.ticket_id
                        FROM ticket_correlations tc
                        JOIN tickets t ON t.ticket_id = tc.ticket_id
                        WHERE tc.correlation_key IN ({placeholders})
                          AND t.status != 'closed'
                        ORDER BY t.created_at ASC, t.ticket_id ASC
                        """,
                        tuple(norm_keys),
                    ).fetchall()
                    matched_ids = [str(r["ticket_id"]) for r in matched_rows]
                    created_id: Optional[str] = None

                    if matched_ids:
                        for tid in matched_ids:
                            existing = conn.execute(
                                """
                                SELECT mode FROM ticket_threads
                                WHERE ticket_id = ? AND thread_key = ?
                                """,
                                (tid, clean_thread),
                            ).fetchone()
                            if existing is None:
                                conn.execute(
                                    """
                                    INSERT INTO ticket_threads (
                                        ticket_id, thread_key, mode, linked_at, linked_by
                                    ) VALUES (?, ?, ?, ?, ?)
                                    """,
                                    (tid, clean_thread, norm_mode, now, link_actor),
                                )
                                conn.execute(
                                    "UPDATE tickets SET updated_at = ? WHERE ticket_id = ?",
                                    (now, tid),
                                )
                            elif existing["mode"] == "observe" and norm_mode == "authorize":
                                conn.execute(
                                    """
                                    UPDATE ticket_threads
                                    SET mode = 'authorize', linked_at = ?, linked_by = ?
                                    WHERE ticket_id = ? AND thread_key = ?
                                    """,
                                    (now, link_actor, tid, clean_thread),
                                )
                                conn.execute(
                                    "UPDATE tickets SET updated_at = ? WHERE ticket_id = ?",
                                    (now, tid),
                                )
                    elif allow_create:
                        creatable_keys = (
                            [k for k in norm_keys if source_owns_key_namespace(k, clean_source)]
                            if clean_source is not None and norm_mode == "observe"
                            else list(norm_keys)
                        )
                        cap_exceeded = False
                        if (
                            creatable_keys
                            and clean_source is not None
                            and max_auto_tickets_per_source is not None
                        ):
                            encoded_source = json.dumps(clean_source, ensure_ascii=False)
                            open_rows = conn.execute(
                                """
                                SELECT metadata_json FROM tickets
                                WHERE status != 'closed'
                                  AND metadata_json LIKE ?
                                """,
                                (f'%"auto_created_source": {encoded_source}%',),
                            ).fetchall()
                            source_count = 0
                            for o_row in open_rows:
                                try:
                                    o_meta = json.loads(o_row["metadata_json"] or "{}")
                                except (TypeError, ValueError):
                                    continue
                                if (
                                    isinstance(o_meta, dict)
                                    and o_meta.get("auto_created_source") == clean_source
                                ):
                                    source_count += 1
                            if source_count >= max_auto_tickets_per_source:
                                cap_exceeded = True

                        if creatable_keys and not cap_exceeded:
                            created_id = f"tkt_{uuid.uuid4().hex[:12]}"
                            clean_title = (str(title or "").strip() or creatable_keys[0])[:512]
                            meta: dict[str, Any] = {
                                "origin_thread_key": clean_thread,
                                "auto_correlated": True,
                            }
                            if clean_source is not None:
                                meta["auto_created_source"] = clean_source
                            if not trusted_create:
                                meta["untrusted_origin"] = True
                            conn.execute(
                                """
                                INSERT INTO tickets (
                                    ticket_id, title, status, created_at, updated_at, metadata_json
                                ) VALUES (?, ?, 'open', ?, ?, ?)
                                """,
                                (
                                    created_id,
                                    clean_title,
                                    now,
                                    now,
                                    json.dumps(meta, ensure_ascii=False, sort_keys=True),
                                ),
                            )
                            for key in creatable_keys:
                                conn.execute(
                                    """
                                    INSERT OR IGNORE INTO ticket_correlations (
                                        correlation_key, ticket_id, created_at, created_by
                                    ) VALUES (?, ?, ?, ?)
                                    """,
                                    (key, created_id, now, link_actor),
                                )
                            conn.execute(
                                """
                                INSERT INTO ticket_threads (
                                    ticket_id, thread_key, mode, linked_at, linked_by
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (created_id, clean_thread, norm_mode, now, link_actor),
                            )
                            matched_ids = [created_id]
                            recorded_keys = creatable_keys
                        else:
                            recorded_keys = []

                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise

        return CorrelationResult(
            ticket_ids=tuple(matched_ids),
            created_ticket_id=created_id,
            linked_mode=norm_mode,
            correlation_keys=tuple(recorded_keys),
        )

    def ensure_authorized_ticket_and_mandate(
        self,
        *,
        thread_key: str,
        granted_by: str,
        trigger_event_id: str,
        route_code: Optional[str] = None,
        target_pjob: Optional[str] = None,
        scope: Optional[dict[str, Any]] = None,
        default_title: Optional[str] = None,
        correlation_keys: Optional[Sequence[str]] = None,
        allow_correlated_authorize: bool = False,
    ) -> tuple[Ticket, Mandate]:
        """Find or create an ``authorize``-linked Ticket for ``thread_key`` and issue a Mandate."""
        self._require_writable()
        norm_keys = _normalize_unique_correlation_keys(correlation_keys)
        authorize_pairs = self.get_tickets_for_thread(
            thread_key, mode="authorize", include_closed=False
        )
        if authorize_pairs:
            ticket = authorize_pairs[0][0]
            if norm_keys:
                self.add_correlation_keys(ticket.ticket_id, norm_keys, created_by=granted_by)
        else:
            correlated_tickets = (
                self.find_tickets_by_correlation_keys(
                    norm_keys,
                    include_closed=False,
                    exclude_untrusted=True,
                )
                if allow_correlated_authorize and norm_keys
                else []
            )
            if correlated_tickets:
                ticket = correlated_tickets[0]
                self.link_thread(
                    ticket.ticket_id,
                    thread_key,
                    mode="authorize",
                    linked_by=granted_by,
                )
            else:
                title = (default_title or f"Thread {thread_key}").strip()
                ticket = self.create_ticket(
                    title=title,
                    status="open",
                    metadata={"origin_thread_key": thread_key},
                )
                self.link_thread(
                    ticket.ticket_id,
                    thread_key,
                    mode="authorize",
                    linked_by=granted_by,
                )
                if norm_keys:
                    self.add_correlation_keys(ticket.ticket_id, norm_keys, created_by=granted_by)
        mandate = self.issue_mandate(
            ticket_id=ticket.ticket_id,
            granted_by=granted_by,
            trigger_event_id=trigger_event_id,
            thread_key=thread_key,
            scope=scope,
            route_code=route_code,
            target_pjob=target_pjob,
        )
        return ticket, mandate

    def record_execution(
        self,
        *,
        mandate_id: str,
        pjob_code: str,
        execution_id: str,
        status: str = "dispatched",
    ) -> MandateExecutionAudit:
        """Record a PJob execution linked to an immutable Mandate for reverse-lookup auditing."""
        self._require_writable()
        clean_mandate_id = _validate_id(mandate_id, "mandate_id")
        clean_pjob = str(pjob_code or "").strip()
        clean_exec_id = str(execution_id or "").strip()
        if not clean_pjob:
            raise ValueError("pjob_code cannot be empty")
        if not clean_exec_id:
            raise ValueError("execution_id cannot be empty")
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    m_row = conn.execute(
                        "SELECT * FROM mandates WHERE mandate_id = ?", (clean_mandate_id,)
                    ).fetchone()
                    if m_row is None:
                        conn.execute("ROLLBACK")
                        raise ValueError(f"Mandate '{clean_mandate_id}' not found")
                    cur = conn.execute(
                        """
                        INSERT INTO mandate_executions (
                            mandate_id, ticket_id, pjob_code, execution_id, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_mandate_id,
                            str(m_row["ticket_id"]),
                            clean_pjob,
                            clean_exec_id,
                            str(status or "dispatched").strip()[:64],
                            now,
                        ),
                    )
                    row = conn.execute(
                        """
                        SELECT
                            me.id, me.mandate_id, me.ticket_id, me.pjob_code,
                            me.execution_id, me.status, me.created_at,
                            m.granted_by, m.trigger_event_id, m.thread_key, m.scope_json
                        FROM mandate_executions me
                        JOIN mandates m ON m.mandate_id = me.mandate_id
                        WHERE me.id = ?
                        """,
                        (cur.lastrowid,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_exec_audit(row)

    def list_execution_audits(
        self,
        *,
        ticket_id: Optional[str] = None,
        mandate_id: Optional[str] = None,
        execution_id: Optional[str] = None,
        latest_only: bool = False,
        limit: int = DEFAULT_TICKET_LIMIT,
    ) -> list[MandateExecutionAudit]:
        """Query mandate-backed execution audit rows joined with Mandate provenance.

        When ``latest_only=True``, collapses multiple lifecycle rows for the same
        ``(mandate_id, execution_id)`` pair (for example ``running`` followed by
        ``success``) to the newest audit row.
        """
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_TICKET_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_TICKET_LIMIT}")
        if self._read_only and not self._db_path.exists():
            return []
        clauses: list[str] = []
        inner_clauses: list[str] = []
        params: list[Any] = []
        if ticket_id is not None and ticket_id.strip():
            val = ticket_id.strip()
            clauses.append("me.ticket_id = ?")
            inner_clauses.append("me2.ticket_id = ?")
            params.append(val)
        if mandate_id is not None and mandate_id.strip():
            val = mandate_id.strip()
            clauses.append("me.mandate_id = ?")
            inner_clauses.append("me2.mandate_id = ?")
            params.append(val)
        if execution_id is not None and execution_id.strip():
            val = execution_id.strip()
            clauses.append("me.execution_id = ?")
            inner_clauses.append("me2.execution_id = ?")
            params.append(val)

        if latest_only:
            inner_where = f"WHERE {' AND '.join(inner_clauses)}" if inner_clauses else ""
            # Match only the latest row per (mandate_id, execution_id)
            sql = f"""
                SELECT
                    me.id, me.mandate_id, me.ticket_id, me.pjob_code,
                    me.execution_id, me.status, me.created_at,
                    m.granted_by, m.trigger_event_id, m.thread_key, m.scope_json
                FROM mandate_executions me
                JOIN mandates m ON m.mandate_id = me.mandate_id
                WHERE me.id IN (
                    SELECT MAX(me2.id)
                    FROM mandate_executions me2
                    {inner_where}
                    GROUP BY me2.mandate_id, me2.execution_id
                )
                ORDER BY me.id DESC
                LIMIT ?
            """
            query_params = [*params, limit]
        else:
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            sql = f"""
                SELECT
                    me.id, me.mandate_id, me.ticket_id, me.pjob_code,
                    me.execution_id, me.status, me.created_at,
                    m.granted_by, m.trigger_event_id, m.thread_key, m.scope_json
                FROM mandate_executions me
                JOIN mandates m ON m.mandate_id = me.mandate_id
                {where_sql}
                ORDER BY me.id DESC
                LIMIT ?
            """
            query_params = [*params, limit]
        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, query_params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_exec_audit(row) for row in rows]

    def get_execution_audit(self, execution_id: str) -> Optional[MandateExecutionAudit]:
        """Reverse-lookup the latest Mandate provenance record for an ``execution_id``."""
        rows = self.list_execution_audits(execution_id=execution_id, limit=1)
        return rows[0] if rows else None
