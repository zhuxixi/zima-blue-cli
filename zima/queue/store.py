"""Persistent SQLite WAL dispatch queue store (`ZIMA_HOME/events.db`, #317)."""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import uuid
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from zima.events.envelope import (
    MAX_EVENT_ID_LEN,
    MAX_PAYLOAD_BYTES,
    MAX_THREAD_KEY_LEN,
    normalize_utc_timestamp,
    now_utc_iso,
)
from zima.events.ledger import get_events_db_path
from zima.execution.history import _is_pid_alive

DEFAULT_MAX_CONCURRENCY: int = 2
MAX_CONCURRENCY_LIMIT: int = 64
DEFAULT_MAX_ATTEMPTS: int = 3
MAX_ATTEMPTS_LIMIT: int = 20
DEFAULT_LIST_LIMIT: int = 50
MAX_LIST_LIMIT: int = 1000
MAX_PJOB_CODE_LEN: int = 64

VALID_QUEUE_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "done", "failed", "dead_letter"}
)

_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

_QUEUE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS dispatch_queue (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL UNIQUE,
    event_id TEXT,
    thread_key TEXT NOT NULL,
    pjob_code TEXT NOT NULL,
    variables_json TEXT NOT NULL,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    max_attempts INTEGER NOT NULL DEFAULT 3,
    next_attempt_at TEXT NOT NULL,
    pid INTEGER,
    execution_id TEXT,
    last_error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dispatch_queue_status_next
    ON dispatch_queue(status, next_attempt_at ASC, id ASC);
CREATE INDEX IF NOT EXISTS idx_dispatch_queue_thread_status
    ON dispatch_queue(thread_key, status);
CREATE UNIQUE INDEX IF NOT EXISTS idx_dispatch_queue_one_running_per_thread
    ON dispatch_queue(thread_key)
    WHERE status = 'running';
"""


def generate_task_id() -> str:
    """Return a globally unique dispatch task identifier."""
    return f"tsk_{uuid.uuid4().hex}"


def _validate_text(value: Any, *, field_name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError(f"{field_name} cannot be empty")
    if len(cleaned) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length ({len(cleaned)} > {max_len})")
    return cleaned


def _encode_variables(variables: Optional[dict[str, Any]]) -> str:
    data = {} if variables is None else variables
    if not isinstance(data, dict):
        raise ValueError("variables must be a dict")
    try:
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"variables must be valid JSON-serializable data: {exc}") from exc
    size = len(encoded.encode("utf-8"))
    if size > MAX_PAYLOAD_BYTES:
        raise ValueError(f"variables exceeds maximum size ({size} > {MAX_PAYLOAD_BYTES} bytes)")
    return encoded


@dataclass(frozen=True)
class DispatchTask:
    """Persistent task row in ``dispatch_queue``."""

    id: int
    task_id: str
    event_id: Optional[str]
    thread_key: str
    pjob_code: str
    variables: dict[str, Any]
    status: str
    attempts: int
    max_attempts: int
    next_attempt_at: str
    pid: Optional[int]
    execution_id: Optional[str]
    last_error: str
    created_at: str
    started_at: Optional[str]
    finished_at: Optional[str]
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize task metadata into a JSON-safe dictionary."""
        return {
            "id": self.id,
            "task_id": self.task_id,
            "event_id": self.event_id,
            "thread_key": self.thread_key,
            "pjob_code": self.pjob_code,
            "variables": self.variables,
            "status": self.status,
            "attempts": self.attempts,
            "max_attempts": self.max_attempts,
            "next_attempt_at": self.next_attempt_at,
            "pid": self.pid,
            "execution_id": self.execution_id,
            "last_error": self.last_error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class QueueStats:
    """Aggregate counts across queue states and currently locked threads."""

    pending: int = 0
    running: int = 0
    done: int = 0
    failed: int = 0
    dead_letter: int = 0
    active_threads: tuple[str, ...] = ()

    @property
    def total(self) -> int:
        return self.pending + self.running + self.done + self.failed + self.dead_letter

    def to_dict(self) -> dict[str, Any]:
        return {
            "pending": self.pending,
            "running": self.running,
            "done": self.done,
            "failed": self.failed,
            "dead_letter": self.dead_letter,
            "total": self.total,
            "active_threads": list(self.active_threads),
        }


class DispatchQueueStore:
    """SQLite WAL backing store for ``dispatch_queue`` inside ``ZIMA_HOME/events.db``.

    Supports ``read_only=True`` for CLI inspection commands (``zima queue status/list``)
    so pure reads never open write transactions or fail on read-only filesystems.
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
            raise RuntimeError("DispatchQueueStore was opened in read-only mode")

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
            # Probe query so WAL shm-creation errors on read-only dirs surface immediately.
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
                    for stmt in _QUEUE_SCHEMA_SQL.strip().split(";"):
                        cleaned = stmt.strip()
                        if cleaned:
                            conn.execute(cleaned)
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> DispatchTask:
        return DispatchTask(
            id=int(row["id"]),
            task_id=str(row["task_id"]),
            event_id=str(row["event_id"]) if row["event_id"] is not None else None,
            thread_key=str(row["thread_key"]),
            pjob_code=str(row["pjob_code"]),
            variables=json.loads(row["variables_json"]),
            status=str(row["status"]),
            attempts=int(row["attempts"]),
            max_attempts=int(row["max_attempts"]),
            next_attempt_at=str(row["next_attempt_at"]),
            pid=int(row["pid"]) if row["pid"] is not None else None,
            execution_id=str(row["execution_id"]) if row["execution_id"] is not None else None,
            last_error=str(row["last_error"] or ""),
            created_at=str(row["created_at"]),
            started_at=str(row["started_at"]) if row["started_at"] is not None else None,
            finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
            updated_at=str(row["updated_at"]),
        )

    def enqueue(
        self,
        *,
        thread_key: str,
        pjob_code: str,
        variables: Optional[dict[str, Any]] = None,
        event_id: Optional[str] = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        next_attempt_at: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> DispatchTask:
        """Insert a new ``pending`` task into ``dispatch_queue``."""
        self._require_writable()
        clean_thread = _validate_text(
            thread_key, field_name="thread_key", max_len=MAX_THREAD_KEY_LEN
        )
        clean_pjob = _validate_text(pjob_code, field_name="pjob_code", max_len=MAX_PJOB_CODE_LEN)
        clean_event_id = (
            _validate_text(event_id, field_name="event_id", max_len=MAX_EVENT_ID_LEN)
            if event_id is not None
            else None
        )
        clean_task_id = (
            generate_task_id()
            if task_id is None
            else _validate_text(task_id, field_name="task_id", max_len=MAX_EVENT_ID_LEN)
        )
        if (
            isinstance(max_attempts, bool)
            or not isinstance(max_attempts, int)
            or not (1 <= max_attempts <= MAX_ATTEMPTS_LIMIT)
        ):
            raise ValueError(f"max_attempts must be an integer between 1 and {MAX_ATTEMPTS_LIMIT}")

        vars_json = _encode_variables(variables)
        now = now_utc_iso()
        scheduled_at = (
            now
            if next_attempt_at is None
            else normalize_utc_timestamp(next_attempt_at, field_name="next_attempt_at")
        )

        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        INSERT INTO dispatch_queue (
                            task_id, event_id, thread_key, pjob_code, variables_json,
                            status, attempts, max_attempts, next_attempt_at,
                            pid, execution_id, last_error, created_at, started_at,
                            finished_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, NULL, NULL, '', ?, NULL, NULL, ?)
                        """,
                        (
                            clean_task_id,
                            clean_event_id,
                            clean_thread,
                            clean_pjob,
                            vars_json,
                            max_attempts,
                            scheduled_at,
                            now,
                            now,
                        ),
                    )
                    row = conn.execute(
                        "SELECT * FROM dispatch_queue WHERE id = ?",
                        (cur.lastrowid,),
                    ).fetchone()
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        assert row is not None
        return self._row_to_task(row)

    def claim_next_batch(
        self,
        max_concurrency: int,
        *,
        now_iso: Optional[str] = None,
    ) -> list[DispatchTask]:
        """Atomically claim up to available concurrency slots respecting per-thread exclusion."""
        self._require_writable()
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or max_concurrency < 1
        ):
            raise ValueError("max_concurrency must be an integer >= 1")

        now = (
            now_utc_iso()
            if now_iso is None
            else normalize_utc_timestamp(now_iso, field_name="now_iso")
        )
        claimed: list[DispatchTask] = []

        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    running_row = conn.execute(
                        "SELECT COUNT(*) FROM dispatch_queue WHERE status = 'running'"
                    ).fetchone()
                    running_count = int(running_row[0]) if running_row else 0
                    slots = max(0, max_concurrency - running_count)

                    for _ in range(slots):
                        candidate = conn.execute(
                            """
                            SELECT * FROM dispatch_queue
                            WHERE status = 'pending'
                              AND next_attempt_at <= ?
                              AND thread_key NOT IN (
                                  SELECT thread_key FROM dispatch_queue WHERE status = 'running'
                              )
                            ORDER BY next_attempt_at ASC, id ASC
                            LIMIT 1
                            """,
                            (now,),
                        ).fetchone()
                        if candidate is None:
                            break
                        cur = conn.execute(
                            """
                            UPDATE dispatch_queue
                            SET status = 'running',
                                attempts = attempts + 1,
                                started_at = ?,
                                updated_at = ?,
                                pid = NULL
                            WHERE id = ? AND status = 'pending'
                            """,
                            (now, now, candidate["id"]),
                        )
                        if cur.rowcount == 1:
                            refreshed = conn.execute(
                                "SELECT * FROM dispatch_queue WHERE id = ?",
                                (candidate["id"],),
                            ).fetchone()
                            if refreshed is not None:
                                claimed.append(self._row_to_task(refreshed))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        return claimed

    def set_running_pid(
        self,
        task_id: str,
        pid: int,
        *,
        execution_id: Optional[str] = None,
    ) -> bool:
        """Record the spawned worker PID (and optional execution_id) for a running task."""
        self._require_writable()
        if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
            raise ValueError(f"pid must be a positive integer (got {pid!r})")
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE dispatch_queue
                        SET pid = ?,
                            execution_id = COALESCE(?, execution_id),
                            updated_at = ?
                        WHERE task_id = ? AND status = 'running'
                        """,
                        (pid, execution_id, now, task_id),
                    )
                    conn.execute("COMMIT")
                    return cur.rowcount == 1
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def mark_done(self, task_id: str) -> bool:
        """Transition a ``running`` task to ``done``."""
        self._require_writable()
        now = now_utc_iso()
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE dispatch_queue
                        SET status = 'done',
                            finished_at = ?,
                            updated_at = ?,
                            last_error = ''
                        WHERE task_id = ? AND status = 'running'
                        """,
                        (now, now, task_id),
                    )
                    conn.execute("COMMIT")
                    return cur.rowcount == 1
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def mark_failed(self, task_id: str, *, error: str = "") -> bool:
        """Transition a ``running`` task directly to ``failed`` (no retry)."""
        self._require_writable()
        now = now_utc_iso()
        err_text = str(error or "")[:2000]
        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    cur = conn.execute(
                        """
                        UPDATE dispatch_queue
                        SET status = 'failed',
                            finished_at = ?,
                            updated_at = ?,
                            last_error = ?
                        WHERE task_id = ? AND status = 'running'
                        """,
                        (now, now, err_text, task_id),
                    )
                    conn.execute("COMMIT")
                    return cur.rowcount == 1
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def requeue_or_dead_letter(
        self,
        task_id: str,
        *,
        error: str,
        backoff_seconds: float,
    ) -> str:
        """Retry a transient launch failure with backoff, or move to ``dead_letter`` if exhausted.

        Returns the resulting status (``'pending'``, ``'dead_letter'``, or ``'missing'``).
        """
        self._require_writable()
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
        err_text = str(error or "")[:2000]

        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    row = conn.execute(
                        "SELECT attempts, max_attempts FROM dispatch_queue "
                        "WHERE task_id = ? AND status = 'running'",
                        (task_id,),
                    ).fetchone()
                    if row is None:
                        conn.execute("COMMIT")
                        return "missing"

                    attempts = int(row["attempts"])
                    max_attempts = int(row["max_attempts"])
                    if attempts >= max_attempts:
                        conn.execute(
                            """
                            UPDATE dispatch_queue
                            SET status = 'dead_letter',
                                pid = NULL,
                                finished_at = ?,
                                updated_at = ?,
                                last_error = ?
                            WHERE task_id = ? AND status = 'running'
                            """,
                            (now, now, err_text, task_id),
                        )
                        conn.execute("COMMIT")
                        return "dead_letter"

                    next_dt = now_dt + timedelta(seconds=max(0.0, float(backoff_seconds)))
                    next_at = next_dt.isoformat(timespec="microseconds").replace("+00:00", "Z")
                    conn.execute(
                        """
                        UPDATE dispatch_queue
                        SET status = 'pending',
                            pid = NULL,
                            started_at = NULL,
                            next_attempt_at = ?,
                            updated_at = ?,
                            last_error = ?
                        WHERE task_id = ? AND status = 'running'
                        """,
                        (next_at, now, err_text, task_id),
                    )
                    conn.execute("COMMIT")
                    return "pending"
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise

    def recover_stale_running(
        self,
        *,
        is_pid_alive: Callable[[Optional[int]], bool] = _is_pid_alive,
    ) -> tuple[list[DispatchTask], list[DispatchTask]]:
        """Reconcile leftover ``running`` rows after a restart using PID liveness checks.

        Rows whose PID is missing or no longer alive are marked ``failed`` so their
        ``thread_key`` lock is immediately released; rows with live PIDs are returned
        in ``still_alive`` for continued monitoring.
        """
        self._require_writable()
        now = now_utc_iso()
        recovered_failed: list[DispatchTask] = []
        still_alive: list[DispatchTask] = []

        with self._write_lock:
            with closing(self._connect_rw()) as conn:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    rows = conn.execute(
                        "SELECT * FROM dispatch_queue WHERE status = 'running' ORDER BY id ASC"
                    ).fetchall()
                    for row in rows:
                        task = self._row_to_task(row)
                        alive = task.pid is not None and bool(is_pid_alive(task.pid))
                        if alive:
                            still_alive.append(task)
                            continue
                        reason = (
                            "Recovered stale running task on startup (missing PID)"
                            if task.pid is None
                            else f"Recovered stale running task on startup (PID {task.pid} not alive)"
                        )
                        conn.execute(
                            """
                            UPDATE dispatch_queue
                            SET status = 'failed',
                                finished_at = ?,
                                updated_at = ?,
                                last_error = ?
                            WHERE id = ? AND status = 'running'
                            """,
                            (now, now, reason, task.id),
                        )
                        refreshed = conn.execute(
                            "SELECT * FROM dispatch_queue WHERE id = ?",
                            (task.id,),
                        ).fetchone()
                        if refreshed is not None:
                            recovered_failed.append(self._row_to_task(refreshed))
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
        return recovered_failed, still_alive

    def get_task(self, task_id: str) -> Optional[DispatchTask]:
        """Fetch a single task by ``task_id``, or return ``None`` if absent."""
        cleaned = str(task_id or "").strip()
        if not cleaned:
            return None
        if self._read_only and not self._db_path.exists():
            return None
        try:
            with closing(self._connect_for_read()) as conn:
                row = conn.execute(
                    "SELECT * FROM dispatch_queue WHERE task_id = ?",
                    (cleaned,),
                ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return None
            raise
        return self._row_to_task(row) if row is not None else None

    def list_tasks(
        self,
        *,
        status: Optional[str] = None,
        thread_key: Optional[str] = None,
        limit: int = DEFAULT_LIST_LIMIT,
    ) -> list[DispatchTask]:
        """List tasks ordered newest-first with optional status and thread filters."""
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not (1 <= limit <= MAX_LIST_LIMIT)
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_LIST_LIMIT}")
        if status is not None and status.strip():
            norm_status = status.strip().lower()
            if norm_status not in VALID_QUEUE_STATUSES:
                raise ValueError(
                    f"Invalid status '{status}': expected one of {sorted(VALID_QUEUE_STATUSES)}"
                )
        else:
            norm_status = None

        if self._read_only and not self._db_path.exists():
            return []

        clauses: list[str] = []
        params: list[Any] = []
        if norm_status is not None:
            clauses.append("status = ?")
            params.append(norm_status)
        if thread_key is not None and thread_key.strip():
            clauses.append("thread_key = ?")
            params.append(thread_key.strip())

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM dispatch_queue {where_sql} ORDER BY id DESC LIMIT ?"
        params.append(limit)

        try:
            with closing(self._connect_for_read()) as conn:
                rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return []
            raise
        return [self._row_to_task(row) for row in rows]

    def get_stats(self) -> QueueStats:
        """Return aggregate counts per status and the list of active locked threads."""
        if self._read_only and not self._db_path.exists():
            return QueueStats()
        counts = {s: 0 for s in VALID_QUEUE_STATUSES}
        active_threads: list[str] = []
        try:
            with closing(self._connect_for_read()) as conn:
                for row in conn.execute(
                    "SELECT status, COUNT(*) AS cnt FROM dispatch_queue GROUP BY status"
                ).fetchall():
                    st = str(row["status"])
                    if st in counts:
                        counts[st] = int(row["cnt"])
                for row in conn.execute(
                    "SELECT thread_key FROM dispatch_queue WHERE status = 'running' ORDER BY id ASC"
                ).fetchall():
                    active_threads.append(str(row["thread_key"]))
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return QueueStats()
            raise
        return QueueStats(
            pending=counts["pending"],
            running=counts["running"],
            done=counts["done"],
            failed=counts["failed"],
            dead_letter=counts["dead_letter"],
            active_threads=tuple(active_threads),
        )
