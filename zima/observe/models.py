"""Frozen read-only ViewModel dataclasses for Zima observation surfaces (#348)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from zima.queue.store import DispatchTask, QueueStats
from zima.router.audit import RouteAuditRecord
from zima.router.engine import (
    DeniedRoute,
    MatchedRoute,
    ObservedRoute,
    RouteLoadError,
    SkippedRoute,
)
from zima.tickets.store import Mandate, MandateExecutionAudit, Ticket, TicketThread


@dataclass(frozen=True)
class SourceSnapshot:
    """Read-only status summary for a registered inbound EventSource.

    Reserves ``mode``, ``cursor``, ``last_poll_at``, and ``last_error`` slots
    for upcoming Pull polling sources (#350) while remaining fully populated
    for built-in Push sources today.
    """

    name: str
    mode: str = "push"  # "push" | "pull"
    status: str = "ready"  # "active" | "ready" | "degraded" | "error"
    event_count: int = 0
    cursor: Optional[str] = None
    last_poll_at: Optional[str] = None
    last_error: str = ""
    description: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "mode": self.mode,
            "status": self.status,
            "event_count": self.event_count,
            "cursor": self.cursor,
            "last_poll_at": self.last_poll_at,
            "last_error": self.last_error,
            "description": self.description,
        }


@dataclass(frozen=True)
class InstalledPluginSnapshot:
    """Read-only summary of a private Git plugin installed in `<ZIMA_HOME>/plugins/` (#368)."""

    name: str
    kind: str
    runtime: str
    version: str
    short_sha: str
    source_url: str
    status: str = "ready"  # "ready" | "missing_env" | "broken"
    missing_env: tuple[str, ...] = ()
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "runtime": self.runtime,
            "version": self.version,
            "short_sha": self.short_sha,
            "source_url": self.source_url,
            "status": self.status,
            "missing_env": list(self.missing_env),
            "error": self.error,
        }


@dataclass(frozen=True)
class GatewaySnapshot:
    """Read-only snapshot of gateway `/health` probe and registered sources."""

    running: bool
    host: str
    port: int
    pid: Optional[int] = None
    version: str = ""
    uptime_seconds: float = 0.0
    webhook_enabled: bool = False
    routes_count: int = 0
    smee_enabled: bool = False
    smee_status: str = "disabled"
    smee_last_activity_age_seconds: Optional[float] = None
    schedule_enabled: bool = False
    schedule_code: Optional[str] = None
    schedule_running: bool = False
    schedule_cycle: Optional[int] = None
    schedule_stage: Optional[str] = None
    schedule_active_pjobs: tuple[str, ...] = ()
    queue_enabled: bool = False
    queue_running: bool = False
    queue_max_concurrency: Optional[int] = None
    queue_in_process_active: int = 0
    unreachable_pid: Optional[int] = None
    probe_error: str = ""
    health_raw: dict[str, Any] = field(default_factory=dict)
    sources: tuple[SourceSnapshot, ...] = ()
    db_exists: bool = False
    configured_routes_count: int = 0
    route_load_errors_count: int = 0
    installed_plugins: tuple[InstalledPluginSnapshot, ...] = ()
    plugin_load_error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "running": self.running,
            "host": self.host,
            "port": self.port,
            "pid": self.pid,
            "version": self.version,
            "uptime_seconds": self.uptime_seconds,
            "webhook_enabled": self.webhook_enabled,
            "routes_count": self.routes_count,
            "smee": {
                "enabled": self.smee_enabled,
                "status": self.smee_status,
                "last_activity_age_seconds": self.smee_last_activity_age_seconds,
            },
            "schedule": {
                "enabled": self.schedule_enabled,
                "code": self.schedule_code,
                "running": self.schedule_running,
                "current_cycle": self.schedule_cycle,
                "current_stage": self.schedule_stage,
                "active_pjobs": list(self.schedule_active_pjobs),
            },
            "queue": {
                "enabled": self.queue_enabled,
                "running": self.queue_running,
                "max_concurrency": self.queue_max_concurrency,
                "in_process_active": self.queue_in_process_active,
            },
            "unreachable_pid": self.unreachable_pid,
            "probe_error": self.probe_error,
            "sources": [s.to_dict() for s in self.sources],
            "db_exists": self.db_exists,
            "configured_routes_count": self.configured_routes_count,
            "route_load_errors_count": self.route_load_errors_count,
            "installed_plugins": [p.to_dict() for p in self.installed_plugins],
            "plugin_load_error": self.plugin_load_error,
        }


@dataclass(frozen=True)
class EventFilter:
    """Filter criteria for browsing normalized events in the inbox."""

    source: str = ""
    thread_key: str = ""
    actor: str = ""
    event_type: str = ""
    query: str = ""
    limit: int = 100

    @property
    def is_empty(self) -> bool:
        return not any(
            (
                self.source.strip(),
                self.thread_key.strip(),
                self.actor.strip(),
                self.event_type.strip(),
                self.query.strip(),
            )
        )


@dataclass(frozen=True)
class EventSummary:
    """Redacted read-only projection of a recorded ``EventEnvelope``."""

    event_id: str
    source: str
    event_type: str
    thread_key: str
    actor: str
    idempotency_key: str
    occurred_at: str
    received_at: str
    payload_redacted: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "source": self.source,
            "event_type": self.event_type,
            "thread_key": self.thread_key,
            "actor": self.actor,
            "idempotency_key": self.idempotency_key,
            "occurred_at": self.occurred_at,
            "received_at": self.received_at,
            "payload": dict(self.payload_redacted),
        }


@dataclass(frozen=True)
class RouteDebugResult:
    """Offline RouteEngine dry-run trace plus persisted route audit history."""

    event: EventSummary
    outcome: str  # "matched" | "denied" | "observed" | "no_match"
    total_routes: int
    matched: tuple[MatchedRoute, ...] = ()
    denied: tuple[DeniedRoute, ...] = ()
    observed: tuple[ObservedRoute, ...] = ()
    skipped: tuple[SkippedRoute, ...] = ()
    route_load_errors: tuple[RouteLoadError, ...] = ()
    persisted_audits: tuple[RouteAuditRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "event": self.event.to_dict(),
            "outcome": self.outcome,
            "total_routes": self.total_routes,
            "matched": [m.to_dict() for m in self.matched],
            "denied": [d.to_dict() for d in self.denied],
            "observed": [o.to_dict() for o in self.observed],
            "skipped": [s.to_dict() for s in self.skipped],
            "route_load_errors": [
                {"code": e.code, "error": e.error} for e in self.route_load_errors
            ],
            "persisted_audits": [a.to_dict() for a in self.persisted_audits],
        }


@dataclass(frozen=True)
class TicketListItem:
    """Compact summary row for the Tickets & Projection table."""

    ticket_id: str
    title: str
    status: str
    thread_count: int
    authorize_count: int
    observe_count: int
    mandate_count: int
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket_id": self.ticket_id,
            "title": self.title,
            "status": self.status,
            "thread_count": self.thread_count,
            "authorize_count": self.authorize_count,
            "observe_count": self.observe_count,
            "mandate_count": self.mandate_count,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class TicketDetailSnapshot:
    """Detailed read-only view of a Ticket, its subscriptions, Mandates, and projection."""

    ticket: Ticket
    threads: tuple[TicketThread, ...]
    mandates: tuple[Mandate, ...]
    audits: tuple[MandateExecutionAudit, ...]
    projection_markdown: str
    projection_total_events: int
    projection_included_events: int
    projection_omitted_events: int
    projection_truncated: bool
    projection_error: str = ""
    correlation_keys: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "ticket": self.ticket.to_dict(),
            "correlation_keys": list(self.correlation_keys),
            "threads": [t.to_dict() for t in self.threads],
            "mandates": [m.to_dict() for m in self.mandates],
            "audits": [a.to_dict() for a in self.audits],
            "projection": {
                "markdown": self.projection_markdown,
                "total_events": self.projection_total_events,
                "included_events": self.projection_included_events,
                "omitted_events": self.projection_omitted_events,
                "truncated": self.projection_truncated,
                "error": self.projection_error,
            },
        }


@dataclass(frozen=True)
class LivePJobItem:
    """Read-only snapshot of a running or recently completed PJob execution."""

    pjob_code: str
    execution_id: str
    status: str
    pid: Optional[int]
    alive: bool
    agent: str
    workflow: str
    started_at: str
    finished_at: str
    duration_seconds: Optional[float]
    returncode: Optional[int]
    log_path: str
    stdout_preview: str
    error_detail: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "pjob_code": self.pjob_code,
            "execution_id": self.execution_id,
            "status": self.status,
            "pid": self.pid,
            "alive": self.alive,
            "agent": self.agent,
            "workflow": self.workflow,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": self.duration_seconds,
            "returncode": self.returncode,
            "log_path": self.log_path,
            "stdout_preview": self.stdout_preview,
            "error_detail": self.error_detail,
        }


@dataclass(frozen=True)
class QueueAndJobsSnapshot:
    """Combined read-only snapshot of DispatchQueue, live/recent PJobs, and gateway logs."""

    db_exists: bool
    stats: QueueStats
    tasks: tuple[DispatchTask, ...]
    max_concurrency: Optional[int]
    running_pjobs: tuple[LivePJobItem, ...]
    recent_pjobs: tuple[LivePJobItem, ...]
    gateway_log_tail: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "db_exists": self.db_exists,
            "stats": self.stats.to_dict(),
            "tasks": [t.to_dict() for t in self.tasks],
            "max_concurrency": self.max_concurrency,
            "running_pjobs": [j.to_dict() for j in self.running_pjobs],
            "recent_pjobs": [j.to_dict() for j in self.recent_pjobs],
            "gateway_log_tail": list(self.gateway_log_tail),
        }
