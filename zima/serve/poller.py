"""Out-of-process CLI Pull plugin runner and multi-source PollingManager (#350).

Lives in ``zima.serve`` so it can legally reuse ``terminate_process`` (``zima.execution``),
``redact_string`` (``zima.projection``), and ``ingest_normalized_envelope`` (``zima.webhook``)
without violating ``.importlinter`` layer contracts.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

import yaml

from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.process_control import terminate_process
from zima.models.source import (
    DEFAULT_MAX_OUTPUT_BYTES,
    DEFAULT_POLL_TIMEOUT_SECONDS,
    SourceConfig,
)
from zima.projection.projector import redact_string
from zima.queue.dispatcher import DispatchWorker
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.sources.cursor_store import SourceCursorRecord, SourceCursorStore
from zima.sources.exceptions import SourceNotFoundError, SourcePollError, SourceProtocolError
from zima.sources.polling import (
    DEFAULT_STDERR_MAX_BYTES,
    PollBatch,
    PollingSource,
    build_cli_poll_input,
    compute_backoff_seconds,
    parse_cli_poll_output,
    scrub_plugin_env,
    validate_poll_batch,
)
from zima.sources.registry import PollingSourceRegistry, get_default_polling_registry
from zima.tickets.store import TicketStore
from zima.webhook.server import ingest_normalized_envelope

_WAIT_TICK_SECONDS: float = 0.05
_CHUNK_BYTES: int = 8_192
_HAS_MORE_DELAY_SECONDS: float = 1.0


@dataclass(frozen=True)
class SourceLoadError:
    """Represents a Pull source YAML file that could not be loaded or validated."""

    code: str
    error: str


@dataclass(frozen=True)
class PollRunResult:
    """Structured outcome of a single Pull poll cycle (live or ``--dry-run``)."""

    source_name: str
    ok: bool
    events_fetched: int = 0
    events_recorded: int = 0
    events_duplicate: int = 0
    triggered_pjobs: tuple[str, ...] = ()
    previous_cursor: Optional[str] = None
    next_cursor: Optional[str] = None
    cursor_advanced: bool = False
    has_more: bool = False
    dry_run: bool = False
    error: str = ""
    events: tuple[EventEnvelope, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_name": self.source_name,
            "ok": self.ok,
            "events_fetched": self.events_fetched,
            "events_recorded": self.events_recorded,
            "events_duplicate": self.events_duplicate,
            "triggered_pjobs": list(self.triggered_pjobs),
            "previous_cursor": self.previous_cursor,
            "next_cursor": self.next_cursor,
            "cursor_advanced": self.cursor_advanced,
            "has_more": self.has_more,
            "dry_run": self.dry_run,
            "error": self.error,
            "events": [ev.to_dict(include_raw=False) for ev in self.events],
        }


def _utc_after(seconds: float) -> str:
    dt = datetime.now(timezone.utc) + timedelta(seconds=max(0.0, float(seconds)))
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


def _seconds_until_utc(ts: Optional[str]) -> float:
    if not ts or not isinstance(ts, str):
        return 0.0
    cleaned = ts.strip()
    if cleaned.endswith(("Z", "z")):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    remaining = (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
    return max(0.0, remaining)


def load_poll_sources_with_errors(
    config_store: Optional[ConfigManager] = None,
    *,
    codes: Optional[Sequence[str]] = None,
) -> tuple[list[SourceConfig], list[SourceLoadError]]:
    """Load and validate Pull ``SourceConfig`` YAML files, isolating corrupt entries."""
    store = config_store if config_store is not None else ConfigManager()
    sources_dir = store.config_dir / "sources"
    loaded: list[SourceConfig] = []
    errors: list[SourceLoadError] = []

    if codes is not None:
        target_codes = list(codes)
    else:
        if not sources_dir.is_dir():
            return [], []
        target_codes = sorted(p.stem for p in sources_dir.glob("*.yaml"))

    for code in target_codes:
        path = sources_dir / f"{code}.yaml"
        if not path.is_file():
            errors.append(SourceLoadError(code=code, error=f"Source '{code}' not found"))
            continue
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or not raw:
                raise ValueError(
                    "Source YAML is empty"
                    if not raw
                    else f"Source YAML must be a mapping (got {type(raw).__name__})"
                )
            cfg = SourceConfig.from_dict(raw)
            val_errors = cfg.validate()
            if val_errors:
                raise ValueError("; ".join(val_errors))
            if cfg.source_name != code.strip().lower():
                raise ValueError(
                    f"metadata.code '{cfg.metadata.code}' does not match filename '{code}.yaml'"
                )
            loaded.append(cfg)
        except Exception as exc:  # noqa: BLE001 - isolate broken YAML per file
            errors.append(SourceLoadError(code=code, error=redact_string(str(exc))))
    return loaded, errors


def load_poll_sources(
    config_store: Optional[ConfigManager] = None,
    *,
    codes: Optional[Sequence[str]] = None,
) -> list[SourceConfig]:
    """Load validated Pull ``SourceConfig`` objects, raising ValueError if any requested fails."""
    loaded, errors = load_poll_sources_with_errors(config_store=config_store, codes=codes)
    if errors:
        raise ValueError("; ".join(f"{e.code}: {e.error}" for e in errors))
    return loaded


class CliPollingSource(PollingSource):
    """Cross-language out-of-process Pull source speaking CLI/stdio JSONL v1 (#350).

    Enforces:
    - ``shell=False`` with explicit argv list.
    - Stripping ``ZIMA_WEBHOOK_SECRET`` and ``ZIMA_{THREAD,MANDATE,TICKET}_*`` env vars.
    - Bounded streaming reads for stdout (``max_output_bytes``) and stderr (64 KiB) to
      prevent memory exhaustion and pipe deadlocks.
    - Strict wall-clock ``timeout_seconds`` and ``stop_event`` interruption with full
      process-tree termination via :func:`zima.execution.process_control.terminate_process`.
    """

    def __init__(
        self,
        *,
        source_name: str,
        command: Sequence[str],
        cwd: Optional[str] = None,
        timeout_seconds: float = DEFAULT_POLL_TIMEOUT_SECONDS,
        max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES,
        stderr_max_bytes: int = DEFAULT_STDERR_MAX_BYTES,
        terminate_grace_seconds: float = 2.0,
    ) -> None:
        self._source_name = source_name.strip().lower()
        self._command = list(command)
        self._cwd = cwd
        self._timeout_seconds = float(timeout_seconds)
        self._max_output_bytes = int(max_output_bytes)
        self._stderr_max_bytes = int(stderr_max_bytes)
        self._terminate_grace_seconds = float(terminate_grace_seconds)

    @property
    def name(self) -> str:
        return self._source_name

    def poll(
        self,
        cursor: Optional[str],
        config: Mapping[str, Any],
        *,
        max_events: int = 200,
        stop_event: Optional[threading.Event] = None,
    ) -> PollBatch:
        clean_config = {k: v for k, v in config.items() if k != "_source_name"}
        stdin_bytes = build_cli_poll_input(
            source_name=self._source_name,
            cursor=cursor,
            config=clean_config,
            max_events=max_events,
        )
        env = scrub_plugin_env(
            os.environ,
            source_name=self._source_name,
            cursor=cursor,
            max_events=max_events,
        )

        popen_kwargs: dict[str, Any] = {
            "shell": False,
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "env": env,
            "cwd": self._cwd,
        }
        if sys.platform == "win32":
            popen_kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            popen_kwargs["start_new_session"] = True

        try:
            proc = subprocess.Popen(self._command, **popen_kwargs)
        except OSError as exc:
            raise SourcePollError(
                f"Failed to launch CLI plugin '{self._source_name}': {redact_string(str(exc))}"
            ) from exc

        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        stdout_overflow = threading.Event()
        kill_lock = threading.Lock()
        killed = False

        def _kill_tree(grace: float) -> None:
            nonlocal killed
            with kill_lock:
                if killed:
                    return
                killed = True
            terminate_process(proc, grace_seconds=grace, tree=True)

        def _write_stdin() -> None:
            if proc.stdin is None:
                return
            try:
                proc.stdin.write(stdin_bytes)
                proc.stdin.flush()
            except OSError:
                pass
            finally:
                try:
                    proc.stdin.close()
                except OSError:
                    pass

        def _read_stdout() -> None:
            if proc.stdout is None:
                return
            read_fn = getattr(proc.stdout, "read1", proc.stdout.read)
            total = 0
            try:
                while True:
                    chunk = read_fn(_CHUNK_BYTES)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self._max_output_bytes:
                        stdout_overflow.set()
                        _kill_tree(min(self._terminate_grace_seconds, 1.0))
                        break
                    stdout_chunks.append(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stdout.close()
                except OSError:
                    pass

        def _read_stderr() -> None:
            if proc.stderr is None:
                return
            read_fn = getattr(proc.stderr, "read1", proc.stderr.read)
            kept = 0
            try:
                while True:
                    chunk = read_fn(_CHUNK_BYTES)
                    if not chunk:
                        break
                    if kept < self._stderr_max_bytes:
                        remaining = self._stderr_max_bytes - kept
                        piece = chunk[:remaining]
                        stderr_chunks.append(piece)
                        kept += len(piece)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

        t_in = threading.Thread(target=_write_stdin, daemon=True)
        t_out = threading.Thread(target=_read_stdout, daemon=True)
        t_err = threading.Thread(target=_read_stderr, daemon=True)
        t_in.start()
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + self._timeout_seconds
        timed_out = False
        interrupted = False
        pipes_lingered = False

        try:
            while proc.poll() is None:
                if stdout_overflow.is_set():
                    break
                if stop_event is not None and stop_event.is_set():
                    interrupted = True
                    _kill_tree(min(self._terminate_grace_seconds, 1.0))
                    break
                if time.monotonic() >= deadline:
                    timed_out = True
                    _kill_tree(self._terminate_grace_seconds)
                    break
                time.sleep(min(_WAIT_TICK_SECONDS, max(0.0, deadline - time.monotonic())))
        finally:
            if proc.poll() is None:
                _kill_tree(min(self._terminate_grace_seconds, 1.0))
            t_in.join(timeout=1.0)
            t_out.join(timeout=2.0)
            t_err.join(timeout=2.0)
            if t_out.is_alive() or t_err.is_alive():
                pipes_lingered = True
                # A descendant kept inherited stdout/stderr pipes open after the direct
                # child exited; tear down the whole process group and release pipe fds.
                _kill_tree(min(self._terminate_grace_seconds, 1.0))
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                for stream in (proc.stdout, proc.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if t_out.is_alive():
                    t_out.join(timeout=0.5)
                if t_err.is_alive():
                    t_err.join(timeout=0.5)

        stderr_text = redact_string(
            b"".join(list(stderr_chunks)).decode("utf-8", errors="replace")
        ).strip()
        if stderr_text:
            print(f"[poller:{self._source_name}] stderr: {stderr_text}", file=sys.stderr)

        if stdout_overflow.is_set():
            raise SourceProtocolError(
                f"CLI plugin '{self._source_name}' stdout exceeded max_output_bytes "
                f"({self._max_output_bytes})"
            )
        if interrupted:
            raise SourcePollError(
                f"CLI plugin '{self._source_name}' interrupted by gateway shutdown"
            )
        if timed_out:
            raise SourcePollError(
                f"CLI plugin '{self._source_name}' timed out after {self._timeout_seconds}s"
            )
        if pipes_lingered:
            raise SourcePollError(
                f"CLI plugin '{self._source_name}' left stdout/stderr pipes open after exit "
                "(lingering descendant process terminated)"
            )

        rc = proc.returncode
        if rc != 0:
            detail = f": {stderr_text}" if stderr_text else ""
            raise SourcePollError(f"CLI plugin '{self._source_name}' exited with code {rc}{detail}")

        raw_stdout = b"".join(stdout_chunks)
        return parse_cli_poll_output(
            raw_stdout,
            source_name=self._source_name,
            previous_cursor=cursor,
            max_events=max_events,
        )


def instantiate_polling_source(
    cfg: SourceConfig,
    *,
    polling_registry: Optional[PollingSourceRegistry] = None,
) -> PollingSource:
    """Instantiate a concrete ``PollingSource`` for a validated ``SourceConfig``."""
    driver = cfg.driver.strip().lower()
    if driver == "plugin":
        reg = polling_registry if polling_registry is not None else get_default_polling_registry()
        return reg.get(cfg.plugin.strip())
    if driver == "cli":
        return CliPollingSource(
            source_name=cfg.source_name,
            command=cfg.command,
            cwd=cfg.cwd,
            timeout_seconds=cfg.timeout_seconds,
            max_output_bytes=cfg.max_output_bytes,
        )
    raise SourceNotFoundError(f"Unsupported polling source driver: {cfg.driver!r}")


@dataclass
class _PollerRuntimeState:
    source_name: str
    driver: str
    interval_seconds: float
    enabled: bool
    running: bool = False
    status: str = "ready"
    cursor: Optional[str] = None
    last_poll_at: Optional[str] = None
    last_success_at: Optional[str] = None
    next_poll_at: Optional[str] = None
    consecutive_errors: int = 0
    last_error: str = ""
    polls_total: int = 0
    events_ingested_total: int = 0


class PollingManager:
    """Manages independent per-source Pull polling loops inside ``zima serve`` (#350)."""

    def __init__(
        self,
        sources: Sequence[SourceConfig],
        *,
        db_path: Optional[Path] = None,
        event_ledger: Optional[EventLedger] = None,
        cursor_store: Optional[SourceCursorStore] = None,
        route_engine: Optional[RouteEngine] = None,
        route_audit_store: Optional[RouteAuditStore] = None,
        ticket_store: Optional[TicketStore] = None,
        dispatcher: Optional[DispatchWorker] = None,
        polling_registry: Optional[PollingSourceRegistry] = None,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self._sources = list(sources)
        self._db_path = get_events_db_path() if db_path is None else Path(db_path)
        self._event_ledger = event_ledger
        self._cursor_store = cursor_store
        self._route_engine = route_engine
        self._route_audit_store = route_audit_store
        self._ticket_store = ticket_store
        self._dispatcher = dispatcher
        self._polling_registry = polling_registry
        self._stop_event = stop_event if stop_event is not None else threading.Event()

        self._lock = threading.RLock()
        self._threads: list[threading.Thread] = []
        self._states: dict[str, _PollerRuntimeState] = {}

        ro_cursors = (
            self._cursor_store
            if self._cursor_store is not None
            else SourceCursorStore(db_path=self._db_path, read_only=True)
        )
        for cfg in self._sources:
            rec = ro_cursors.get(cfg.source_name)
            st = _PollerRuntimeState(
                source_name=cfg.source_name,
                driver=cfg.driver.strip().lower(),
                interval_seconds=float(cfg.interval_seconds),
                enabled=bool(cfg.enabled),
                status="disabled" if not cfg.enabled else "ready",
            )
            if rec is not None:
                self._sync_state_from_record(st, rec)
            self._states[cfg.source_name] = st

    def _get_ledger(self) -> EventLedger:
        if self._event_ledger is None:
            self._event_ledger = EventLedger(db_path=self._db_path)
        return self._event_ledger

    def _get_cursor_store(self) -> SourceCursorStore:
        if self._cursor_store is None:
            self._cursor_store = SourceCursorStore(db_path=self._db_path)
        return self._cursor_store

    def _get_audit_store(self) -> RouteAuditStore:
        if self._route_audit_store is None:
            self._route_audit_store = RouteAuditStore(db_path=self._db_path)
        return self._route_audit_store

    def _get_ticket_store(self) -> TicketStore:
        if self._ticket_store is None:
            self._ticket_store = TicketStore(db_path=self._db_path)
        return self._ticket_store

    @staticmethod
    def _sync_state_from_record(st: _PollerRuntimeState, rec: SourceCursorRecord) -> None:
        st.cursor = rec.cursor
        st.last_poll_at = rec.last_poll_at
        st.last_success_at = rec.last_success_at
        st.next_poll_at = rec.next_poll_at
        st.consecutive_errors = rec.consecutive_errors
        st.last_error = rec.last_error

    def poll_once(
        self,
        cfg: SourceConfig,
        *,
        dry_run: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> PollRunResult:
        """Execute a single poll cycle for ``cfg``, optionally without any write side effects."""
        active_stop = stop_event if stop_event is not None else self._stop_event
        if dry_run:
            cursor_reader = (
                self._cursor_store
                if self._cursor_store is not None
                else SourceCursorStore(db_path=self._db_path, read_only=True)
            )
            prev_rec = cursor_reader.get(cfg.source_name)
        else:
            cursor_writer = self._get_cursor_store()
            prev_rec = cursor_writer.get(cfg.source_name)

        prev_cursor = prev_rec.cursor if prev_rec is not None else None
        prev_errors = prev_rec.consecutive_errors if prev_rec is not None else 0

        try:
            poller = instantiate_polling_source(cfg, polling_registry=self._polling_registry)
            poll_config = dict(cfg.config)
            if cfg.driver.strip().lower() == "plugin":
                poll_config["_source_name"] = cfg.source_name

            raw_batch = poller.poll(
                prev_cursor,
                poll_config,
                max_events=cfg.max_events_per_poll,
                stop_event=active_stop,
            )
            batch = validate_poll_batch(
                raw_batch,
                source_name=cfg.source_name,
                max_events=cfg.max_events_per_poll,
            )
        except Exception as exc:  # noqa: BLE001
            redacted_err = redact_string(str(exc))
            if not dry_run and not active_stop.is_set():
                backoff = compute_backoff_seconds(
                    prev_errors + 1,
                    base_seconds=cfg.backoff_base_seconds,
                    max_seconds=cfg.backoff_max_seconds,
                )
                next_at = _utc_after(backoff)
                rec = self._get_cursor_store().record_error(
                    cfg.source_name,
                    error=redacted_err,
                    next_poll_at=next_at,
                )
                with self._lock:
                    st = self._states.get(cfg.source_name)
                    if st is not None:
                        self._sync_state_from_record(st, rec)
                        st.polls_total += 1
                        st.status = "error" if rec.consecutive_errors >= 3 else "degraded"
            return PollRunResult(
                source_name=cfg.source_name,
                ok=False,
                previous_cursor=prev_cursor,
                next_cursor=prev_cursor,
                cursor_advanced=False,
                dry_run=dry_run,
                error=redacted_err,
            )

        effective_next = batch.next_cursor if batch.cursor_provided else prev_cursor
        cursor_advanced = batch.cursor_provided and (effective_next != prev_cursor)

        if dry_run:
            return PollRunResult(
                source_name=cfg.source_name,
                ok=True,
                events_fetched=len(batch.events),
                previous_cursor=prev_cursor,
                next_cursor=effective_next,
                cursor_advanced=cursor_advanced,
                has_more=batch.has_more,
                dry_run=True,
                events=tuple(batch.events),
            )

        ledger = self._get_ledger()
        recorded_count = 0
        duplicate_count = 0
        triggered: list[str] = []

        try:
            delivery_errors: list[str] = []
            for env in batch.events:
                outcome = ingest_normalized_envelope(
                    env,
                    event_ledger=ledger,
                    route_engine=self._route_engine,
                    route_audit_store=self._route_audit_store,
                    ticket_store=self._ticket_store,
                    dispatcher=self._dispatcher,
                    resolve_audit_store_fn=self._get_audit_store,
                    resolve_ticket_store_fn=self._get_ticket_store,
                    fail_on_ledger_error=True,
                    force_persistent_dedup=True,
                    log_prefix=f"[poller:{cfg.source_name}]",
                )
                if outcome.ledger_duplicate:
                    duplicate_count += 1
                else:
                    recorded_count += 1
                if outcome.error:
                    delivery_errors.append(f"{outcome.event_id}: {outcome.error}")
                if outcome.mandate_failed_routes:
                    delivery_errors.append(
                        f"{outcome.event_id}: mandate issuance failed for route(s) "
                        + ", ".join(outcome.mandate_failed_routes)
                    )
                for code, st_val in outcome.statuses.items():
                    if st_val in {"ok", "queued"}:
                        triggered.append(code)
                    elif isinstance(st_val, str) and st_val.startswith("error:"):
                        delivery_errors.append(f"{outcome.event_id}/{code}: {st_val}")

            if delivery_errors:
                raise SourcePollError(
                    f"Delivery failed for {len(delivery_errors)} route/event item(s): "
                    + "; ".join(delivery_errors)
                )

            next_delay = (
                min(_HAS_MORE_DELAY_SECONDS, float(cfg.interval_seconds))
                if batch.has_more
                else float(cfg.interval_seconds)
            )
            rec = self._get_cursor_store().record_success(
                cfg.source_name,
                cursor=batch.next_cursor,
                cursor_provided=batch.cursor_provided,
                next_poll_at=_utc_after(next_delay),
            )
        except Exception as exc:  # noqa: BLE001 - never advance cursor on persistence error
            redacted_err = redact_string(str(exc))
            backoff = compute_backoff_seconds(
                prev_errors + 1,
                base_seconds=cfg.backoff_base_seconds,
                max_seconds=cfg.backoff_max_seconds,
            )
            rec = self._get_cursor_store().record_error(
                cfg.source_name,
                error=redacted_err,
                next_poll_at=_utc_after(backoff),
            )
            with self._lock:
                st = self._states.get(cfg.source_name)
                if st is not None:
                    self._sync_state_from_record(st, rec)
                    st.polls_total += 1
                    st.status = "error" if rec.consecutive_errors >= 3 else "degraded"
            return PollRunResult(
                source_name=cfg.source_name,
                ok=False,
                events_fetched=len(batch.events),
                events_recorded=recorded_count,
                events_duplicate=duplicate_count,
                triggered_pjobs=tuple(triggered),
                previous_cursor=prev_cursor,
                next_cursor=prev_cursor,
                cursor_advanced=False,
                has_more=batch.has_more,
                dry_run=False,
                error=redacted_err,
            )

        with self._lock:
            st = self._states.get(cfg.source_name)
            if st is not None:
                self._sync_state_from_record(st, rec)
                st.polls_total += 1
                st.events_ingested_total += recorded_count
                st.status = "active" if st.running else "ready"

        return PollRunResult(
            source_name=cfg.source_name,
            ok=True,
            events_fetched=len(batch.events),
            events_recorded=recorded_count,
            events_duplicate=duplicate_count,
            triggered_pjobs=tuple(triggered),
            previous_cursor=prev_cursor,
            next_cursor=rec.cursor,
            cursor_advanced=cursor_advanced,
            has_more=batch.has_more,
            dry_run=False,
            events=tuple(batch.events),
        )

    def _run_source_loop(self, cfg: SourceConfig) -> None:
        with self._lock:
            st = self._states.get(cfg.source_name)
            if st is not None:
                st.running = True
                if st.consecutive_errors == 0:
                    st.status = "active"

        try:
            # Honor persisted backoff window on startup if still active.
            initial_rec = self._get_cursor_store().get(cfg.source_name)
            if initial_rec is not None and initial_rec.consecutive_errors > 0:
                initial_wait = _seconds_until_utc(initial_rec.next_poll_at)
                if initial_wait > 0 and self._stop_event.wait(timeout=initial_wait):
                    return

            while not self._stop_event.is_set():
                result = self.poll_once(cfg, dry_run=False, stop_event=self._stop_event)
                if self._stop_event.is_set():
                    break
                if result.ok:
                    wait_seconds = (
                        min(_HAS_MORE_DELAY_SECONDS, float(cfg.interval_seconds))
                        if result.has_more
                        else float(cfg.interval_seconds)
                    )
                else:
                    rec = self._get_cursor_store().get(cfg.source_name)
                    wait_seconds = (
                        _seconds_until_utc(rec.next_poll_at)
                        if rec is not None and rec.next_poll_at
                        else float(cfg.backoff_base_seconds)
                    )
                if wait_seconds > 0:
                    self._stop_event.wait(timeout=wait_seconds)
        except Exception as exc:  # noqa: BLE001 - never crash gateway from one poller thread
            print(
                f"[poller:{cfg.source_name}] unexpected worker crash: {redact_string(str(exc))}",
                file=sys.stderr,
            )
        finally:
            with self._lock:
                st = self._states.get(cfg.source_name)
                if st is not None:
                    st.running = False
                    if st.status == "active":
                        st.status = "stopped"

    def start(self) -> None:
        """Start one isolated daemon worker thread per enabled Pull source."""
        with self._lock:
            if self._threads:
                return
            for cfg in self._sources:
                if not cfg.enabled:
                    continue
                t = threading.Thread(
                    target=self._run_source_loop,
                    args=(cfg,),
                    daemon=True,
                    name=f"zima-poller-{cfg.source_name}",
                )
                self._threads.append(t)
                t.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Signal all Pull worker threads to stop and wait up to ``timeout`` seconds."""
        self._stop_event.set()
        with self._lock:
            threads = list(self._threads)
        deadline = time.monotonic() + max(0.0, float(timeout))
        for t in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if t.is_alive():
                t.join(timeout=remaining)
        with self._lock:
            self._threads.clear()

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return JSON-serializable per-source status dict for ``GET /health``."""
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for name, st in sorted(self._states.items()):
                result[name] = {
                    "name": st.source_name,
                    "mode": "pull",
                    "driver": st.driver,
                    "enabled": st.enabled,
                    "running": st.running,
                    "status": st.status,
                    "interval_seconds": st.interval_seconds,
                    "cursor": st.cursor,
                    "last_poll_at": st.last_poll_at,
                    "last_success_at": st.last_success_at,
                    "next_poll_at": st.next_poll_at,
                    "consecutive_errors": st.consecutive_errors,
                    "last_error": st.last_error,
                    "polls_total": st.polls_total,
                    "events_ingested_total": st.events_ingested_total,
                }
            return result
