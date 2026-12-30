"""HTTP server for receiving GitHub webhooks."""

from __future__ import annotations

import ipaddress
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable, ClassVar, Iterator, Optional

from zima import get_version
from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.events.ledger import EventLedger, get_events_db_path
from zima.events.semantic import extract_semantic_fields
from zima.plugins.push_source import CliPushEventSource, resolve_installed_push_source
from zima.projection.projector import redact_string
from zima.queue.dispatcher import DispatchWorker
from zima.router.audit import RouteAuditStore
from zima.router.engine import MatchedRoute, RouteEngine
from zima.sources.base import EventSource
from zima.sources.exceptions import (
    SourceAuthError,
    SourceConfigError,
    SourceNotFoundError,
    SourcePayloadError,
    SourceProtocolError,
)
from zima.sources.github import GitHubWebhookSource
from zima.sources.registry import get_default_source_registry
from zima.tickets.store import Mandate, TicketStore
from zima.webhook.payload import (
    PullRequestLabeledEvent,
    envelope_to_pr_labeled_event,
)

# Maximum request body size accepted by the webhook server (1 MB).
_MAX_CONTENT_LENGTH = 1_048_576

# Window within which duplicate deliveries of the same event are de-duplicated
# (GitHub redelivers on non-2xx and on hook misconfiguration; collapsing those
# avoids double-triggering PJobs for the same PR/SHA).
_DEDUP_WINDOW = 60.0
_REAPER_ACTIVE_INTERVAL = 0.25
_REAPER_IDLE_INTERVAL = 5.0
# Kept as a compatibility alias for callers referencing the original constant.
_REAPER_INTERVAL = _REAPER_IDLE_INTERVAL

# Bounded wait for in-flight HTTP handlers to finish during graceful shutdown.
SHUTDOWN_DRAIN_SECONDS = 5.0

# Guards the module-global state below, which is mutated by both the
# request-handler threads (ThreadingHTTPServer) and the reaper daemon thread.
_state_lock = threading.Lock()
# Spawned `zima pjob run` wrapper handles, kept so finished ones can be reaped
# (otherwise the long-running server accumulates zombies, one per trigger).
_spawned_processes: list[subprocess.Popen] = []
# event-key -> last-triggered monotonic time, for delivery de-duplication.
_recent_events: dict[str, float] = {}
# Ensures the reaper daemon thread is started only once per process.
_reaper_started = False
# Signalled from normal request threads when new wrapper handles are queued so
# the background reaper switches immediately to its fast non-blocking cadence.
_reaper_wake = threading.Event()


@dataclass
class PjobRoute:
    """A PJob binding for the webhook server.

    ``repo`` is the ``owner/name`` the PJob is bound to. ``None`` means
    "trigger on any repo" (broadcast) — the legacy behavior when the server is
    started without any ``--repo`` options. Case-insensitive comparison is used
    because GitHub owner/repo names are case-insensitive in practice.
    """

    code: str
    repo: Optional[str] = None


def _route_matches(route: PjobRoute, event_repo: str) -> bool:
    """Return True if ``route`` should fire for ``event_repo``.

    Broadcast routes (``repo is None``) always match. Bound routes match
    case-insensitively against the event's repo full_name.
    """
    if route.repo is None:
        return True
    return route.repo.lower() == event_repo.lower()


def _next_reaper_wait(has_active_children: bool) -> float:
    """Return the reaper sleep interval based on whether spawned handles remain."""
    return _REAPER_ACTIVE_INTERVAL if has_active_children else _REAPER_IDLE_INTERVAL


def _reap_children() -> int:
    """Poll spawned wrapper processes and drop finished ones (prevent zombies).

    Also expires stale de-dup entries. Returns the number of handles reaped or
    dropped. Callers must NOT hold ``_state_lock``.
    """
    reaped = 0
    with _state_lock:
        remaining: list[subprocess.Popen] = []
        for proc in _spawned_processes:
            try:
                if proc.poll() is None:  # still running -> keep
                    remaining.append(proc)
                else:
                    reaped += 1
            except Exception:
                # Never let a bad handle break triggering; just drop it.
                reaped += 1
        _spawned_processes[:] = remaining
        now = time.monotonic()
        for key in [k for k, ts in _recent_events.items() if now - ts > _DEDUP_WINDOW]:
            _recent_events.pop(key, None)
    return reaped


def _start_reaper_thread() -> None:
    """Start a daemon thread that non-blockingly reaps finished wrapper processes.

    Idempotent: only one reaper per process even if ``run_server`` is called
    again (tests, restart). Uses an adaptive cadence (fast while wrapper
    children are in flight, idle otherwise) woken by ``_reaper_wake``.
    """
    global _reaper_started
    with _state_lock:
        if _reaper_started:
            return
        _reaper_started = True

    def _loop() -> None:
        while True:
            _reaper_wake.clear()
            try:
                _reap_children()
            except Exception:
                pass
            with _state_lock:
                has_active = bool(_spawned_processes)
            _reaper_wake.wait(timeout=_next_reaper_wait(has_active))

    threading.Thread(target=_loop, daemon=True, name="zima-webhook-reaper").start()


def _build_pjob_subprocess_env() -> dict[str, str]:
    """Build subprocess env for spawned PJobs with gateway-only secrets scrubbed."""
    env = os.environ.copy()
    env.pop("ZIMA_WEBHOOK_SECRET", None)
    return env


def _dup_key(event: PullRequestLabeledEvent, code: str) -> str:
    return f"{event.repo}#{event.pr_number}#{event.head_sha}#{code}"


def _is_duplicate(event: PullRequestLabeledEvent, code: str) -> bool:
    """Peek whether this (event, pjob) was triggered within the dedup window."""
    with _state_lock:
        last = _recent_events.get(_dup_key(event, code))
        return last is not None and time.monotonic() - last < _DEDUP_WINDOW


def _mark_seen(event: PullRequestLabeledEvent, code: str) -> None:
    """Record that this (event, pjob) has been handled (for future de-duplication)."""
    with _state_lock:
        _recent_events[_dup_key(event, code)] = time.monotonic()


def trigger_pjobs(event: PullRequestLabeledEvent, routes: list[PjobRoute]) -> dict[str, str]:
    """Trigger configured PJobs for a labeled event, routed by repo.

    Only routes whose ``repo`` matches ``event.repo`` (broadcast routes always
    match) are considered. Returns a mapping from triggered PJob code to a
    status string (``"ok"``, ``"duplicate"``, or an error message). Failures are
    logged to stderr so they remain observable while the HTTP handler still
    returns 200 to GitHub to avoid retry storms.

    When the server is in routing mode (every route has a ``repo``) and none of
    them match the event's repo, nothing is triggered and a single notice is
    logged — this is the "ignore unknown repos" behavior that lets one server
    instance serve many repos without cross-triggering.
    """
    # Opportunistic reap: collect finished wrapper handles before spawning more.
    _reap_children()
    statuses: dict[str, str] = {}
    matched = False
    for route in routes:
        if not _route_matches(route, event.repo):
            continue
        matched = True
        code = route.code
        # De-dup per (event, pjob_code): a transient spawn failure leaves the
        # code unmarked, so a re-delivery / re-label re-runs only that code.
        if _is_duplicate(event, code):
            statuses[code] = "duplicate"
            continue
        args = [
            sys.executable,
            "-m",
            "zima",
            "pjob",
            "run",
            code,
            f"--set-var=repo={event.repo}",
            # pr_number is the consumed name; bare pr kept during the
            # compatibility window so user templates with {{ pr }} still
            # render under webhook triggers (renamed in #158).
            f"--set-var=pr_number={event.pr_number}",
            f"--set-var=pr={event.pr_number}",
            f"--set-var=head_sha={event.head_sha}",
        ]
        try:
            # Detach the spawned PJob so it survives the webhook request cycle,
            # matching the detachment pattern used by the daemon/pjob runners.
            popen_kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": _build_pjob_subprocess_env(),
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(args, **popen_kwargs)
            # Keep the handle so the reaper can poll/reap it once the wrapper
            # exits (the wrapper returns immediately after spawning background_runner).
            with _state_lock:
                _spawned_processes.append(proc)
            _reaper_wake.set()
            statuses[code] = "ok"
            # Mark only this (event, code) as handled, after a successful spawn.
            _mark_seen(event, code)
        except (FileNotFoundError, OSError) as exc:
            statuses[code] = f"error: {exc}"
            print(
                f"[webhook] failed to spawn zima for pjob {code}: {exc}",
                file=sys.stderr,
            )
    # Routing mode + zero matches: ignore the event but leave a trace so
    # operators can see why a known repo's event triggered nothing.
    if routes and not matched:
        print(
            f"[webhook] event repo {event.repo} matched no --pjob binding; ignored",
            file=sys.stderr,
        )
    return statuses


def enqueue_pjobs(
    event: PullRequestLabeledEvent,
    routes: list[PjobRoute],
    dispatcher: DispatchWorker,
) -> dict[str, str]:
    """Enqueue matching PJobs onto ``dispatcher`` with per-PR ``thread_key`` serialization."""
    _reap_children()
    statuses: dict[str, str] = {}
    matched = False
    thread_key = f"github:pr:{event.repo.lower()}#{event.pr_number}"
    variables = {
        "repo": event.repo,
        "pr_number": str(event.pr_number),
        "pr": str(event.pr_number),
        "head_sha": event.head_sha,
    }
    for route in routes:
        if not _route_matches(route, event.repo):
            continue
        matched = True
        code = route.code
        if _is_duplicate(event, code):
            statuses[code] = "duplicate"
            continue
        try:
            dispatcher.enqueue(
                thread_key=thread_key,
                pjob_code=code,
                variables=variables,
            )
            statuses[code] = "queued"
            _mark_seen(event, code)
        except Exception as exc:  # noqa: BLE001 - never 500 to GitHub
            statuses[code] = f"error: {exc}"
            print(
                f"[webhook] failed to enqueue pjob {code}: {exc}",
                file=sys.stderr,
            )
    if routes and not matched:
        print(
            f"[webhook] event repo {event.repo} matched no --pjob binding; ignored",
            file=sys.stderr,
        )
    return statuses


def _build_mandate_scope(matched: MatchedRoute, envelope: EventEnvelope) -> dict:
    """Build deterministic authorization scope metadata for an issued Mandate."""
    scope: dict = dict(matched.scope) if isinstance(matched.scope, dict) else {}
    scope.setdefault("access", "write")
    scope.setdefault("pjob", matched.pjob_code)
    scope.setdefault("source", envelope.source)
    repo = envelope.payload.get("repo")
    if isinstance(repo, str) and repo.strip() and "repos" not in scope:
        scope["repos"] = [repo.strip()]
    channel = envelope.payload.get("channel") or envelope.payload.get("chat_id")
    if isinstance(channel, str) and channel.strip() and "channels" not in scope:
        scope["channels"] = [channel.strip()]
    return scope


_DISPATCH_DEDUP_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS webhook_dispatches (
    event_id TEXT NOT NULL,
    pjob_code TEXT NOT NULL,
    dispatched_at TEXT NOT NULL,
    PRIMARY KEY (event_id, pjob_code)
);
"""


def _has_persisted_dispatch(db_path: Path, event_id: str, pjob_code: str) -> bool:
    """Return True iff ``(event_id, pjob_code)`` was previously dispatched successfully."""
    if not db_path.exists():
        return False
    try:
        with closing(sqlite3.connect(str(db_path), timeout=15.0)) as conn:
            row = conn.execute(
                "SELECT 1 FROM webhook_dispatches WHERE event_id = ? AND pjob_code = ? LIMIT 1",
                (event_id, pjob_code),
            ).fetchone()
            return row is not None
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc).lower():
            return False
        raise


def _record_persisted_dispatch(db_path: Path, event_id: str, pjob_code: str) -> None:
    """Persist successful ``(event_id, pjob_code)`` dispatch for cross-restart deduplication."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)) as conn:
        conn.execute("PRAGMA busy_timeout=15000")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute(_DISPATCH_DEDUP_SCHEMA_SQL)
            conn.execute(
                """
                INSERT OR IGNORE INTO webhook_dispatches (event_id, pjob_code, dispatched_at)
                VALUES (?, ?, ?)
                """,
                (event_id, pjob_code, now_utc_iso()),
            )
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise


def dispatch_matched_routes(
    envelope: EventEnvelope,
    matched_routes: list[MatchedRoute],
    *,
    dispatcher: Optional[DispatchWorker] = None,
    event_id_override: Optional[str] = None,
    extra_vars_by_route: Optional[dict[str, dict[str, str]]] = None,
    ledger_duplicate: bool = False,
    dispatch_db_path: Optional[Path] = None,
    force_persistent_dedup: bool = False,
) -> dict[str, str]:
    """Dispatch declarative ``RouteEngine`` matches via ``dispatcher`` or detached subprocess.

    Cross-restart deduplication (via ``webhook_dispatches`` in SQLite) is applied per
    ``(event_id, pjob_code)`` for non-GitHub delivery-ID sources and unconditionally when
    ``force_persistent_dedup=True`` (used by Pull polling sources), and only after a prior
    dispatch succeeded, so failed enqueues/spawns remain retryable on redelivery while
    GitHub's 60s in-memory re-label semantics stay unchanged.
    """
    _reap_children()
    statuses: dict[str, str] = {}
    dispatch_event_id = event_id_override or envelope.event_id
    extra_map = extra_vars_by_route or {}
    use_persistent_dedup = (
        force_persistent_dedup or envelope.source != "github"
    ) and dispatch_db_path is not None
    for matched in matched_routes:
        code = matched.pjob_code
        dedup_key = f"route:{envelope.idempotency_key}#{code}"
        with _state_lock:
            last = _recent_events.get(dedup_key)
            is_dup = last is not None and time.monotonic() - last < _DEDUP_WINDOW
        if (
            not is_dup
            and use_persistent_dedup
            and ledger_duplicate
            and dispatch_db_path is not None
        ):
            try:
                is_dup = _has_persisted_dispatch(dispatch_db_path, dispatch_event_id, code)
            except Exception as exc:  # noqa: BLE001
                print(
                    f"[webhook] failed to check persisted dispatch for {dispatch_event_id}/{code}: {exc}",
                    file=sys.stderr,
                )
        if is_dup:
            statuses[code] = "duplicate"
            continue

        merged_vars = dict(matched.variables)
        for ek, ev in extra_map.get(matched.route_code, {}).items():
            if ek not in merged_vars and ev:
                merged_vars[ek] = ev
        safe_vars = {
            k: str(v).replace("\x00", "")
            for k, v in merged_vars.items()
            if isinstance(k, str) and k and "=" not in k and "\x00" not in k
        }
        if dispatcher is not None:
            try:
                dispatcher.enqueue(
                    thread_key=envelope.thread_key,
                    pjob_code=code,
                    variables=safe_vars,
                    event_id=dispatch_event_id,
                )
                statuses[code] = "queued"
                with _state_lock:
                    _recent_events[dedup_key] = time.monotonic()
                if use_persistent_dedup and dispatch_db_path is not None:
                    try:
                        _record_persisted_dispatch(dispatch_db_path, dispatch_event_id, code)
                    except Exception as rec_exc:  # noqa: BLE001
                        print(
                            f"[webhook] failed to record persisted dispatch for "
                            f"{dispatch_event_id}/{code}: {rec_exc}",
                            file=sys.stderr,
                        )
            except Exception as exc:  # noqa: BLE001
                statuses[code] = f"error: {exc}"
                print(f"[webhook] failed to enqueue pjob {code}: {exc}", file=sys.stderr)
            continue

        args = [sys.executable, "-m", "zima", "pjob", "run", code]
        for k, v in safe_vars.items():
            args.append(f"--set-var={k}={v}")
        try:
            popen_kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
                "env": _build_pjob_subprocess_env(),
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(args, **popen_kwargs)
            with _state_lock:
                _spawned_processes.append(proc)
                _recent_events[dedup_key] = time.monotonic()
            if use_persistent_dedup and dispatch_db_path is not None:
                try:
                    _record_persisted_dispatch(dispatch_db_path, dispatch_event_id, code)
                except Exception as rec_exc:  # noqa: BLE001
                    print(
                        f"[webhook] failed to record persisted dispatch for "
                        f"{dispatch_event_id}/{code}: {rec_exc}",
                        file=sys.stderr,
                    )
            _reaper_wake.set()
            statuses[code] = "ok"
        except (FileNotFoundError, OSError) as exc:
            statuses[code] = f"error: {exc}"
            print(f"[webhook] failed to spawn zima for pjob {code}: {exc}", file=sys.stderr)
    return statuses


@dataclass(frozen=True)
class IngestOutcome:
    """Result of running a normalized ``EventEnvelope`` through ledger, routing, and dispatch."""

    event_id: str
    ledger_duplicate: bool
    statuses: dict[str, str]
    denied: list[str]
    observed_routes: list[str]
    observed_tickets: list[str]
    mandates: list[str]
    mandate_failed_routes: list[str]
    error: Optional[str] = None
    correlated_tickets: tuple[str, ...] = ()


def ingest_normalized_envelope(
    envelope: EventEnvelope,
    *,
    event_ledger: EventLedger,
    route_engine: Optional[RouteEngine] = None,
    route_audit_store: Optional[RouteAuditStore] = None,
    ticket_store: Optional[TicketStore] = None,
    dispatcher: Optional[DispatchWorker] = None,
    pjob_routes: Optional[list[PjobRoute]] = None,
    on_event: Optional[Callable[[PullRequestLabeledEvent], None]] = None,
    classify_subscription_fn: Optional[Callable[[str], tuple[list[str], list[str]]]] = None,
    resolve_audit_store_fn: Optional[Callable[[], RouteAuditStore]] = None,
    resolve_ticket_store_fn: Optional[Callable[[], TicketStore]] = None,
    fail_on_ledger_error: bool = False,
    force_persistent_dedup: bool = False,
    log_prefix: str = "[webhook]",
) -> IngestOutcome:
    """Persist, authorize, audit, issue Mandates, and dispatch a normalized ``EventEnvelope``.

    Shared by both Push (``WebhookRequestHandler``) and Pull (``PollingManager``)
    ingestion paths so permission boundaries (#321), fail-closed actor allow-lists (#319),
    and cross-restart deduplication stay 100% consistent across channels.
    """
    persisted_event_id = envelope.event_id
    is_ledger_duplicate = False
    try:
        record_res = event_ledger.record(envelope)
        if record_res.is_duplicate:
            is_ledger_duplicate = True
            if record_res.existing_event_id:
                persisted_event_id = record_res.existing_event_id
    except Exception as ledger_exc:  # noqa: BLE001
        print(
            f"{log_prefix} failed to record event {envelope.event_id} to ledger: {ledger_exc}",
            file=sys.stderr,
        )
        if fail_on_ledger_error:
            raise

    db_path = event_ledger.db_path

    def _get_audit_store() -> RouteAuditStore:
        if resolve_audit_store_fn is not None:
            return resolve_audit_store_fn()
        if route_audit_store is not None:
            return route_audit_store
        return RouteAuditStore(db_path=db_path)

    def _get_ticket_store() -> TicketStore:
        if resolve_ticket_store_fn is not None:
            return resolve_ticket_store_fn()
        if ticket_store is not None:
            return ticket_store
        return TicketStore(db_path=db_path)

    def _classify_subscription(thread_key: str) -> tuple[list[str], list[str]]:
        if classify_subscription_fn is not None:
            return classify_subscription_fn(thread_key)
        if ticket_store is not None:
            return ticket_store.classify_thread_subscription(thread_key)
        if not db_path.exists():
            return [], []
        return TicketStore(db_path=db_path, read_only=True).classify_thread_subscription(thread_key)

    semantic = extract_semantic_fields(envelope)
    corr_keys = semantic.correlation_keys

    def _correlate_observe_only(
        *,
        allow_create: bool = True,
        enforce_source_namespace: bool = True,
        trusted_create: bool = False,
    ) -> tuple[str, ...]:
        if not corr_keys:
            return ()
        try:
            res = _get_ticket_store().correlate_thread_by_keys(
                envelope.thread_key,
                corr_keys,
                actor=envelope.actor,
                title=semantic.title,
                allow_create=allow_create,
                mode="observe",
                source=envelope.source if enforce_source_namespace else None,
                trusted_create=trusted_create,
            )
            return res.ticket_ids
        except (
            Exception
        ) as corr_exc:  # noqa: BLE001 - never escalate privilege on correlation error
            print(
                f"{log_prefix} failed to correlate thread '{envelope.thread_key}': {corr_exc}",
                file=sys.stderr,
            )
            return ()

    if route_engine is not None:
        # Permission boundary (#321): if this thread is subscribed exclusively
        # in observe mode across open Tickets, keep the event in the ledger for
        # Ticket projection context and suppress write PJob execution.
        # Fail closed if subscription classification cannot be read so an
        # observe-only thread can never fall through to write-PJob dispatch.
        try:
            auth_ticket_ids, obs_ticket_ids = _classify_subscription(envelope.thread_key)
        except Exception as ticket_exc:  # noqa: BLE001 - permission gate must fail closed
            print(
                f"{log_prefix} failed to inspect ticket subscriptions for "
                f"{envelope.thread_key}: {ticket_exc}",
                file=sys.stderr,
            )
            return IngestOutcome(
                event_id=persisted_event_id,
                ledger_duplicate=is_ledger_duplicate,
                statuses={},
                denied=[],
                observed_routes=[],
                observed_tickets=[],
                mandates=[],
                mandate_failed_routes=[],
                error="ticket_classification_failed",
            )

        if obs_ticket_ids and not auth_ticket_ids:
            extra_corr = _correlate_observe_only(allow_create=False)
            all_obs_tickets = list(dict.fromkeys([*obs_ticket_ids, *extra_corr]))
            try:
                _get_audit_store().record_decision(
                    event_id=persisted_event_id,
                    route_code=None,
                    decision="observed_only",
                    reason=(
                        f"thread '{envelope.thread_key}' is observe-only for ticket(s): "
                        + ", ".join(all_obs_tickets)
                    ),
                    actor=envelope.actor,
                    target_pjob=None,
                )
            except Exception as audit_exc:  # noqa: BLE001
                print(
                    f"{log_prefix} failed to record observe audit for {persisted_event_id}: "
                    f"{audit_exc}",
                    file=sys.stderr,
                )
            return IngestOutcome(
                event_id=persisted_event_id,
                ledger_duplicate=is_ledger_duplicate,
                statuses={},
                denied=[],
                observed_routes=[],
                observed_tickets=all_obs_tickets,
                mandates=[],
                mandate_failed_routes=[],
                correlated_tickets=extra_corr,
            )

        evaluation = route_engine.evaluate(envelope)
        try:
            _get_audit_store().record_evaluation(evaluation, event_id_override=persisted_event_id)
        except Exception as audit_exc:  # noqa: BLE001
            print(
                f"{log_prefix} failed to record route audit for {persisted_event_id}: {audit_exc}",
                file=sys.stderr,
            )

        extra_vars_by_route: dict[str, dict[str, str]] = {}
        issued_mandates: list[Mandate] = []
        dispatchable_matches: list[MatchedRoute] = []
        mandate_failed_routes: list[str] = []
        correlated_ids: list[str] = []
        if evaluation.matched:
            try:
                t_store = _get_ticket_store()
                existing_for_event = t_store.list_mandates(
                    trigger_event_id=persisted_event_id,
                    limit=50,
                )
            except Exception as store_exc:  # noqa: BLE001 - fail closed without Mandate
                print(
                    f"{log_prefix} failed to access ticket store for mandate issuance on "
                    f"{persisted_event_id}: {store_exc}",
                    file=sys.stderr,
                )
                mandate_failed_routes.extend(m.route_code for m in evaluation.matched)
            else:
                for matched in evaluation.matched:
                    try:
                        reuse = next(
                            (
                                m
                                for m in existing_for_event
                                if m.route_code == matched.route_code
                                and m.target_pjob == matched.pjob_code
                            ),
                            None,
                        )
                        if reuse is not None:
                            mandate = reuse
                        else:
                            allow_corr_auth = (
                                getattr(matched, "auto_correlate_mode", "observe") == "authorize"
                            )
                            _, mandate = t_store.ensure_authorized_ticket_and_mandate(
                                thread_key=envelope.thread_key,
                                granted_by=envelope.actor,
                                trigger_event_id=persisted_event_id,
                                route_code=matched.route_code,
                                target_pjob=matched.pjob_code,
                                scope=_build_mandate_scope(matched, envelope),
                                default_title=semantic.title,
                                correlation_keys=corr_keys,
                                allow_correlated_authorize=allow_corr_auth,
                            )
                    except Exception as mandate_exc:  # noqa: BLE001 - fail closed per route
                        print(
                            f"{log_prefix} failed to issue mandate for route "
                            f"'{matched.route_code}' on {persisted_event_id}: {mandate_exc}",
                            file=sys.stderr,
                        )
                        mandate_failed_routes.append(matched.route_code)
                        continue
                    issued_mandates.append(mandate)
                    if corr_keys and mandate.ticket_id not in correlated_ids:
                        correlated_ids.append(mandate.ticket_id)
                    dispatchable_matches.append(matched)
                    extra_vars_by_route[matched.route_code] = {
                        "mandate_id": mandate.mandate_id,
                        "ticket_id": mandate.ticket_id,
                        "trigger_event_id": persisted_event_id,
                    }

                # Attach context-only observe links to any other existing correlated Tickets
                # without downgrading this thread's authorized Ticket link.
                if corr_keys:
                    for cid in _correlate_observe_only(
                        allow_create=False,
                        enforce_source_namespace=False,
                        trusted_create=False,
                    ):
                        if cid not in correlated_ids:
                            correlated_ids.append(cid)
        elif corr_keys:
            # No authorized route matched:
            # - If an operator-configured observe route matched, auto-correlate strictly in
            #   read-only 'observe' mode; mark the created Ticket trusted ONLY when at least
            #   one matched observe route explicitly verified the actor against a non-empty
            #   allowedActors list with allowAnyActor=False and pinned match.source.
            # - If all matching routes explicitly denied the actor, fail closed (skip correlation).
            # - If no route matched at all, auto-correlate strictly in 'observe' mode with
            #   untrusted_origin=True (excluded from autoCorrelateMode='authorize' lookups)
            #   and source-namespace enforcement.
            if evaluation.observed:
                has_trusted_observe = any(
                    bool(getattr(obs, "actor_allowed", False)) for obs in evaluation.observed
                )
                correlated_ids.extend(
                    _correlate_observe_only(
                        allow_create=True,
                        enforce_source_namespace=True,
                        trusted_create=has_trusted_observe,
                    )
                )
            elif not evaluation.denied:
                correlated_ids.extend(
                    _correlate_observe_only(
                        allow_create=True,
                        enforce_source_namespace=True,
                        trusted_create=False,
                    )
                )

        event = envelope_to_pr_labeled_event(envelope)
        if event is not None and on_event and dispatchable_matches:
            on_event(event)

        statuses = dispatch_matched_routes(
            envelope,
            dispatchable_matches,
            dispatcher=dispatcher,
            event_id_override=persisted_event_id,
            extra_vars_by_route=extra_vars_by_route,
            ledger_duplicate=is_ledger_duplicate,
            dispatch_db_path=db_path,
            force_persistent_dedup=force_persistent_dedup,
        )
        return IngestOutcome(
            event_id=persisted_event_id,
            ledger_duplicate=is_ledger_duplicate,
            statuses=statuses,
            denied=[d.route_code for d in evaluation.denied],
            observed_routes=[o.route_code for o in evaluation.observed],
            observed_tickets=[],
            mandates=[m.mandate_id for m in issued_mandates],
            mandate_failed_routes=mandate_failed_routes,
            correlated_tickets=tuple(correlated_ids),
        )

    correlated_no_route = (
        _correlate_observe_only(
            allow_create=True,
            enforce_source_namespace=True,
            trusted_create=False,
        )
        if corr_keys
        else ()
    )

    event = envelope_to_pr_labeled_event(envelope)
    if event is None:
        return IngestOutcome(
            event_id=persisted_event_id,
            ledger_duplicate=is_ledger_duplicate,
            statuses={},
            denied=[],
            observed_routes=[],
            observed_tickets=[],
            mandates=[],
            mandate_failed_routes=[],
            correlated_tickets=correlated_no_route,
        )

    if on_event:
        on_event(event)
    routes = pjob_routes or []
    if dispatcher is not None:
        statuses = enqueue_pjobs(event, routes, dispatcher)
    else:
        statuses = trigger_pjobs(event, routes)
    return IngestOutcome(
        event_id=persisted_event_id,
        ledger_duplicate=is_ledger_duplicate,
        statuses=statuses,
        denied=[],
        observed_routes=[],
        observed_tickets=[],
        mandates=[],
        mandate_failed_routes=[],
        correlated_tickets=correlated_no_route,
    )


def _is_loopback_address(host: Optional[str]) -> bool:
    """Return True iff ``host`` is a loopback IP address (fail-closed)."""
    if not host or not isinstance(host, str):
        return False
    cleaned = host.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _is_loopback_host_header(host_header: Optional[str]) -> bool:
    """Return True iff an HTTP ``Host`` header targets localhost or a loopback IP.

    Defends control-plane endpoints against DNS rebinding (e.g. an attacker
    domain rebinding to 127.0.0.1 still carries ``Host: evil.example``).
    Accepts ``localhost[:port]``, ``127.x.x.x[:port]``, and ``[::1][:port]``.
    """
    if not host_header or not isinstance(host_header, str):
        return False
    raw = host_header.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return False

    port_str: Optional[str] = None
    is_bracketed = False
    if raw.startswith("["):
        is_bracketed = True
        end = raw.find("]")
        if end == -1:
            return False
        host_part = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return False
            port_str = rest[1:]
    else:
        if raw.count(":") > 1:
            # Unbracketed IPv6 literal is not a valid Host header (RFC 3986).
            return False
        if ":" in raw:
            host_part, port_str = raw.rsplit(":", 1)
        else:
            host_part = raw

    if port_str is not None:
        if not port_str.isascii() or not port_str.isdigit() or len(port_str) > 5:
            return False
        port_num = int(port_str)
        if not (1 <= port_num <= 65535):
            return False

    if is_bracketed:
        try:
            addr = ipaddress.ip_address(host_part)
        except ValueError:
            return False
        if not isinstance(addr, ipaddress.IPv6Address):
            return False
        if addr.ipv4_mapped is not None:
            return addr.ipv4_mapped.is_loopback
        return addr.is_loopback

    if host_part.lower() == "localhost":
        return True
    return _is_loopback_address(host_part)


def _default_smee_status() -> dict:
    return {
        "enabled": False,
        "status": "disabled",
        "last_activity_age_seconds": None,
    }


class _InFlightTracker:
    """Track active request connections so graceful shutdown can drain them."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._count = 0

    @property
    def count(self) -> int:
        with self._cond:
            return self._count

    def acquire(self) -> None:
        with self._cond:
            self._count += 1

    def release(self) -> None:
        with self._cond:
            if self._count > 0:
                self._count -= 1
            if self._count == 0:
                self._cond.notify_all()

    @contextmanager
    def track(self) -> Iterator[None]:
        self.acquire()
        try:
            yield
        finally:
            self.release()

    def wait_empty(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True


class _GracefulThreadingHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that tracks every accepted connection for draining."""

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        in_flight: _InFlightTracker,
    ) -> None:
        self._in_flight = in_flight
        super().__init__(server_address, handler_cls)

    def process_request(self, request, client_address) -> None:
        # Increment synchronously on the accept thread before spawning the worker
        # so serve_forever() exiting right after accept cannot miss the connection.
        self._in_flight.acquire()
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._in_flight.release()
            raise

    def process_request_thread(self, request, client_address) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._in_flight.release()


class WebhookRequestHandler(BaseHTTPRequestHandler):
    """Handle GitHub webhook POST requests and local HTTP control plane."""

    timeout = 10.0

    pjob_routes: ClassVar[Optional[list[PjobRoute]]] = None
    secret: ClassVar[Optional[str]] = None
    skip_draft: ClassVar[bool] = True
    webhook_enabled: ClassVar[bool] = True
    on_event: ClassVar[Optional[Callable[[PullRequestLabeledEvent], None]]] = None
    started_at: ClassVar[float] = 0.0
    smee_status: ClassVar[Optional[Callable[[], dict]]] = None
    health_extra: ClassVar[Optional[Callable[[], dict]]] = None
    on_shutdown: ClassVar[Optional[Callable[[], None]]] = None
    shutdown_triggered: ClassVar[Optional[threading.Event]] = None
    stop_event: ClassVar[Optional[threading.Event]] = None
    event_source: ClassVar[Optional[EventSource]] = None
    event_ledger: ClassVar[Optional[EventLedger]] = None
    dispatcher: ClassVar[Optional[DispatchWorker]] = None
    route_engine: ClassVar[Optional[RouteEngine]] = None
    route_audit_store: ClassVar[Optional[RouteAuditStore]] = None
    ticket_store: ClassVar[Optional[TicketStore]] = None
    _lazy_ledger_lock: ClassVar[threading.Lock] = threading.Lock()
    _lazy_ledger_cache: ClassVar[Optional[tuple[str, EventLedger]]] = None
    _lazy_audit_cache: ClassVar[Optional[tuple[str, RouteAuditStore]]] = None
    _lazy_ticket_cache: ClassVar[Optional[tuple[str, TicketStore]]] = None

    def log_message(self, format: str, *args) -> None:
        """Suppress default logging."""
        pass

    def _send_json(self, status: int, body: dict) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()

    def _trigger_shutdown(self) -> None:
        """Trigger server shutdown idempotently without blocking the request thread."""
        if self.on_shutdown is not None:
            self.on_shutdown()
            return
        gate = self.shutdown_triggered
        if gate is not None:
            if gate.is_set():
                return
            gate.set()
        threading.Thread(
            target=self.server.shutdown,
            daemon=True,
            name="zima-webhook-shutdown",
        ).start()

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            self._send_json(404, {"error": "not found"})
            return

        if not _is_loopback_host_header(self.headers.get("Host")):
            self._send_json(403, {"error": "forbidden"})
            return

        uptime = (
            round(max(0.0, time.monotonic() - self.started_at), 3) if self.started_at > 0 else 0.0
        )
        if self.smee_status is not None:
            try:
                smee_info = self.smee_status()
            except Exception:  # noqa: BLE001 - /health must stay resilient
                smee_info = {
                    "enabled": True,
                    "status": "unknown",
                    "last_activity_age_seconds": None,
                }
        else:
            smee_info = _default_smee_status()

        routes_count = (
            len(self.route_engine.routes)
            if self.route_engine is not None
            else len(self.pjob_routes or [])
        )
        payload: dict = {
            "status": "ok",
            "pid": os.getpid(),
            "version": get_version(),
            "uptime_seconds": uptime,
            "routes_count": routes_count,
            "smee": smee_info,
        }
        if self.health_extra is not None:
            try:
                extra = self.health_extra()
                if isinstance(extra, dict):
                    for key, value in extra.items():
                        if key not in payload:
                            payload[key] = value
            except Exception:  # noqa: BLE001 - /health must stay resilient
                pass

        self._send_json(200, payload)

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/shutdown":
            self._handle_shutdown_post()
            return

        source_name: Optional[str] = None
        if self.path == "/webhook":
            source_name = None
        elif self.path.startswith("/webhook/"):
            candidate = self.path[len("/webhook/") :].strip("/")
            if not candidate or "/" in candidate or "?" in candidate:
                self._send_json(404, {"error": "not found"})
                return
            source_name = candidate
        else:
            self._send_json(404, {"error": "not found"})
            return

        if not self.webhook_enabled:
            self._send_json(404, {"error": "webhook disabled"})
            return

        self._handle_webhook_post(source_name=source_name)

    def _handle_shutdown_post(self) -> None:
        client_ip = self.client_address[0] if self.client_address else None
        if not _is_loopback_address(client_ip):
            self._send_json(403, {"error": "forbidden"})
            return
        # Block browser CSRF (simple POSTs always send Origin and/or
        # Sec-Fetch-Site) and DNS rebinding (non-loopback Host). Local CLI
        # tools (curl, urllib, HTTPConnection) send a loopback Host and neither
        # browser header.
        if not _is_loopback_host_header(self.headers.get("Host")):
            self._send_json(403, {"error": "forbidden"})
            return
        if self.headers.get("Origin") is not None:
            self._send_json(403, {"error": "forbidden"})
            return
        if self.headers.get("Sec-Fetch-Site") is not None:
            self._send_json(403, {"error": "forbidden"})
            return
        self._send_json(200, {"status": "shutting_down"})
        self._trigger_shutdown()

    def _resolve_event_source(self, source_name: Optional[str] = None) -> EventSource:
        if source_name is not None:
            if self.event_source is not None and self.event_source.name == source_name:
                return self.event_source
            try:
                return get_default_source_registry().get(source_name)
            except SourceNotFoundError as reg_exc:
                installed = resolve_installed_push_source(
                    source_name,
                    stop_event=self.stop_event,
                )
                if installed is not None:
                    return installed
                raise reg_exc
        if self.event_source is not None:
            return self.event_source
        try:
            return get_default_source_registry().get("github")
        except SourceNotFoundError:
            return GitHubWebhookSource(skip_draft=self.skip_draft)

    def _resolve_event_ledger(self) -> EventLedger:
        if self.event_ledger is not None:
            return self.event_ledger
        db_path = get_events_db_path()
        key = str(db_path)
        cls = type(self)
        with cls._lazy_ledger_lock:
            cached = cls._lazy_ledger_cache
            if cached is not None and cached[0] == key:
                return cached[1]
            ledger = EventLedger(db_path=db_path)
            cls._lazy_ledger_cache = (key, ledger)
            return ledger

    def _resolve_route_audit_store(self) -> RouteAuditStore:
        if self.route_audit_store is not None:
            return self.route_audit_store
        db_path = get_events_db_path()
        key = str(db_path)
        cls = type(self)
        with cls._lazy_ledger_lock:
            cached = cls._lazy_audit_cache
            if cached is not None and cached[0] == key:
                return cached[1]
            store = RouteAuditStore(db_path=db_path)
            cls._lazy_audit_cache = (key, store)
            return store

    def _resolve_ticket_store(self) -> TicketStore:
        if self.ticket_store is not None:
            return self.ticket_store
        db_path = get_events_db_path()
        key = str(db_path)
        cls = type(self)
        with cls._lazy_ledger_lock:
            cached = cls._lazy_ticket_cache
            if cached is not None and cached[0] == key:
                return cached[1]
            store = TicketStore(db_path=db_path)
            cls._lazy_ticket_cache = (key, store)
            return store

    def _classify_thread_subscription(self, thread_key: str) -> tuple[list[str], list[str]]:
        if self.ticket_store is not None:
            return self.ticket_store.classify_thread_subscription(thread_key)
        db_path = get_events_db_path()
        if not db_path.exists():
            return [], []
        return TicketStore(db_path=db_path, read_only=True).classify_thread_subscription(thread_key)

    def _handle_webhook_post(self, source_name: Optional[str] = None) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except (ValueError, TypeError):
            self._send_json(400, {"error": "invalid content-length"})
            return

        # Reject negative Content-Length (a crafted "-1" would otherwise bypass
        # the upper-bound guard and make rfile.read(-1) block until EOF).
        if content_length < 0:
            self._send_json(400, {"error": "invalid content-length"})
            return
        if content_length > _MAX_CONTENT_LENGTH:
            self._send_json(413, {"error": "payload too large"})
            return

        try:
            source = self._resolve_event_source(source_name=source_name)
        except SourceNotFoundError:
            self._send_json(404, {"error": f"unknown event source: {source_name}"})
            return
        except SourceProtocolError as exc:
            print(
                f"[webhook] push plugin resolve error ({source_name}): {redact_string(str(exc))}",
                file=sys.stderr,
            )
            self._send_json(502, {"error": "event source plugin execution failed"})
            return

        payload = self.rfile.read(content_length)

        if isinstance(source, CliPushEventSource):
            try:
                envelope, ignore_reason = source.ingest_detailed(
                    payload, self.headers, secret=self.secret
                )
            except SourceConfigError as exc:
                self._send_json(
                    503,
                    {
                        "error": "plugin configuration error",
                        "missing_env": list(exc.missing_env),
                    },
                )
                return
            except SourceAuthError as exc:
                status = exc.http_status if exc.http_status in (401, 403) else 401
                self._send_json(status, {"error": redact_string(str(exc)) or "unauthorized"})
                return
            except SourcePayloadError as exc:
                self._send_json(400, {"error": redact_string(str(exc)) or "invalid payload"})
                return
            except SourceProtocolError as exc:
                print(
                    f"[webhook] push plugin error ({source.name}): {redact_string(str(exc))}",
                    file=sys.stderr,
                )
                self._send_json(502, {"error": "event source plugin execution failed"})
                return
        else:
            if not source.verify(payload, self.headers, secret=self.secret):
                self._send_json(400, {"error": "invalid signature"})
                return

            try:
                data = source.parse(payload, self.headers)
            except SourcePayloadError:
                self._send_json(400, {"error": "invalid json"})
                return

            try:
                if isinstance(source, GitHubWebhookSource):
                    envelope, ignore_reason = source.normalize_detailed(
                        data, self.headers, skip_draft=self.skip_draft
                    )
                else:
                    envelope = source.normalize(data, self.headers)
                    ignore_reason = None
            except Exception as exc:  # noqa: BLE001 - keep legacy 200 guard for built-in sources
                print(f"[webhook] error: {exc}", file=sys.stderr)
                self._send_json(200, {"triggered": [], "error": str(exc)})
                return

        # Top-level guard: any failure in persistence/triggering
        # must still return 200 to upstream (avoid retry storms); surface errors
        # in the body/log.
        try:
            if envelope is None:
                ignored_body: dict = {"ignored": True}
                if ignore_reason:
                    ignored_body["reason"] = ignore_reason
                self._send_json(200, ignored_body)
                return

            outcome = ingest_normalized_envelope(
                envelope,
                event_ledger=self._resolve_event_ledger(),
                route_engine=self.route_engine,
                route_audit_store=self.route_audit_store,
                ticket_store=self.ticket_store,
                dispatcher=self.dispatcher,
                pjob_routes=self.pjob_routes,
                on_event=self.on_event,
                classify_subscription_fn=self._classify_thread_subscription,
                resolve_audit_store_fn=self._resolve_route_audit_store,
                resolve_ticket_store_fn=self._resolve_ticket_store,
                fail_on_ledger_error=False,
                force_persistent_dedup=False,
                log_prefix="[webhook]",
            )

            if self.route_engine is not None:
                if outcome.error:
                    self._send_json(200, {"triggered": [], "error": outcome.error})
                    return
                if outcome.observed_tickets:
                    self._send_json(
                        200,
                        {"triggered": [], "observed_tickets": outcome.observed_tickets},
                    )
                    return
                body: dict = {"triggered": list(outcome.statuses.keys())}
                if outcome.statuses:
                    body["statuses"] = outcome.statuses
                if outcome.denied:
                    body["denied"] = outcome.denied
                if outcome.observed_routes:
                    body["observed_routes"] = outcome.observed_routes
                if outcome.mandate_failed_routes:
                    body["skipped"] = outcome.mandate_failed_routes
                    body["reason"] = "mandate_issuance_failed"
                if self.ticket_store is not None and outcome.mandates:
                    body["mandates"] = outcome.mandates
                self._send_json(200, body)
                return

            if envelope_to_pr_labeled_event(envelope) is None:
                self._send_json(200, {"event_id": outcome.event_id, "triggered": []})
                return

            body = {"triggered": list(outcome.statuses.keys())}
            if outcome.statuses:
                body["statuses"] = outcome.statuses
            self._send_json(200, body)
        except Exception as exc:  # noqa: BLE001 - never 500 to GitHub
            print(f"[webhook] error handling delivery: {exc}", file=sys.stderr)
            self._send_json(200, {"error": "internal error"})


def make_handler(
    routes: list[PjobRoute],
    secret: Optional[str] = None,
    skip_draft: bool = True,
    on_event: Optional[Callable[[PullRequestLabeledEvent], None]] = None,
    started_at: Optional[float] = None,
    smee_status: Optional[Callable[[], dict]] = None,
    on_shutdown: Optional[Callable[[], None]] = None,
    webhook_enabled: bool = True,
    health_extra: Optional[Callable[[], dict]] = None,
    event_source: Optional[EventSource] = None,
    event_ledger: Optional[EventLedger] = None,
    dispatcher: Optional[DispatchWorker] = None,
    route_engine: Optional[RouteEngine] = None,
    route_audit_store: Optional[RouteAuditStore] = None,
    ticket_store: Optional[TicketStore] = None,
    stop_event: Optional[threading.Event] = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a BaseHTTPRequestHandler subclass configured for zima webhooks."""
    return type(
        "ConfiguredWebhookHandler",
        (WebhookRequestHandler,),
        {
            "pjob_routes": list(routes),
            "secret": secret,
            "skip_draft": skip_draft,
            "webhook_enabled": webhook_enabled,
            "on_event": staticmethod(on_event) if on_event is not None else None,
            "started_at": time.monotonic() if started_at is None else started_at,
            "smee_status": staticmethod(smee_status) if smee_status is not None else None,
            "health_extra": staticmethod(health_extra) if health_extra is not None else None,
            "on_shutdown": staticmethod(on_shutdown) if on_shutdown is not None else None,
            "shutdown_triggered": threading.Event(),
            "stop_event": stop_event,
            "event_source": event_source,
            "event_ledger": event_ledger,
            "dispatcher": dispatcher,
            "route_engine": route_engine,
            "route_audit_store": route_audit_store,
            "ticket_store": ticket_store,
            "_lazy_ledger_lock": threading.Lock(),
            "_lazy_ledger_cache": None,
            "_lazy_audit_cache": None,
            "_lazy_ticket_cache": None,
        },
    )


#: Poll interval for the shutdown watcher to observe a lock-free SIGTERM flag.
_SIGTERM_POLL_SECONDS = 0.05


def run_server(
    port: int,
    routes: list[PjobRoute],
    secret: Optional[str] = None,
    skip_draft: bool = True,
    on_listening: Optional[Callable[[], None]] = None,
    smee_status: Optional[Callable[[], dict]] = None,
    webhook_enabled: bool = True,
    health_extra: Optional[Callable[[], dict]] = None,
    stop_event: Optional[threading.Event] = None,
    host: str = "127.0.0.1",
    event_source: Optional[EventSource] = None,
    event_ledger: Optional[EventLedger] = None,
    dispatcher: Optional[DispatchWorker] = None,
    route_engine: Optional[RouteEngine] = None,
    route_audit_store: Optional[RouteAuditStore] = None,
    ticket_store: Optional[TicketStore] = None,
) -> None:
    """Run the webhook HTTP server with graceful SIGTERM and /shutdown handling.

    ``on_listening`` (if given) is invoked after the listening socket is bound
    but before serving begins, so callers can start dependents (e.g. the smee
    forwarder) that must not race the bind.
    """
    stop_event = stop_event if stop_event is not None else threading.Event()
    server_closed = threading.Event()
    in_flight = _InFlightTracker()
    sigterm_received = False

    handler = make_handler(
        routes=routes,
        secret=secret,
        skip_draft=skip_draft,
        started_at=time.monotonic(),
        smee_status=smee_status,
        on_shutdown=stop_event.set,
        webhook_enabled=webhook_enabled,
        health_extra=health_extra,
        event_source=event_source,
        event_ledger=event_ledger,
        dispatcher=dispatcher,
        route_engine=route_engine,
        route_audit_store=route_audit_store,
        ticket_store=ticket_store,
        stop_event=stop_event,
    )
    _start_reaper_thread()
    # ThreadingHTTPServer so a slow/malformed delivery can't block the single
    # worker and stall the whole pipeline; wrapper tracks accepted connections
    # across their full lifecycle for graceful drain.
    server = _GracefulThreadingHTTPServer((host, port), handler, in_flight)

    def _watch_stop() -> None:
        while not stop_event.is_set() and not sigterm_received:
            stop_event.wait(timeout=_SIGTERM_POLL_SECONDS)
        if sigterm_received and not stop_event.is_set():
            stop_event.set()
        if not server_closed.is_set():
            server.shutdown()

    watcher = threading.Thread(
        target=_watch_stop, daemon=True, name="zima-webhook-shutdown-watcher"
    )

    prev_sigterm = None
    sigterm_installed = False
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():

        def _handle_sigterm(signum, frame) -> None:
            # Pure lock-free flag assignment only: never call Event.set() or
            # server.shutdown() in a signal handler (Event.set acquires a
            # non-reentrant Condition lock and can self-deadlock the main
            # thread if a second SIGTERM arrives during finally cleanup).
            nonlocal sigterm_received
            sigterm_received = True

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        sigterm_installed = True

    try:
        if not stop_event.is_set() and not sigterm_received:
            if on_listening is not None:
                on_listening()
        if not stop_event.is_set() and not sigterm_received:
            watcher.start()
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server_closed.set()
        stop_event.set()
        try:
            if not in_flight.wait_empty(SHUTDOWN_DRAIN_SECONDS):
                print(
                    f"[webhook] graceful shutdown drain timed out after "
                    f"{SHUTDOWN_DRAIN_SECONDS}s ({in_flight.count} request(s) still in-flight)",
                    file=sys.stderr,
                )
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()
            if sigterm_installed:
                signal.signal(signal.SIGTERM, prev_sigterm)
            if watcher.is_alive():
                watcher.join(timeout=1.0)
            _reap_children()
