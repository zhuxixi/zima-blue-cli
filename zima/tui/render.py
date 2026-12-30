"""Markup-safe Rich ``Text`` renderers for Zima TUI panels (#348).

All dynamic fields (event payloads, log lines, Markdown projections, error
messages) and literal bracketed permission badges (``[observe]``,
``[authorize]``, ``[REDACTED]``) are assembled via ``rich.text.Text`` rather
than BBCode markup strings so square brackets are never silently swallowed or
misinterpreted as style tags.
"""

from __future__ import annotations

from typing import Optional, Sequence

from rich.text import Text

from zima.observe.formatters import (
    format_duration,
    format_uptime,
    summarize_payload_preview,
    summarize_variables,
)
from zima.observe.models import (
    DispatchTask,
    GatewaySnapshot,
    LivePJobItem,
    QueueAndJobsSnapshot,
    RouteDebugResult,
    TicketDetailSnapshot,
)


def _append_kv(text: Text, label: str, value: str, *, value_style: str = "") -> None:
    text.append(f"  {label}: ", style="bold dim")
    text.append(f"{value}\n", style=value_style)


def render_status_bar(
    gateway: GatewaySnapshot,
    *,
    zima_home: str,
    paused: bool,
    refresh_interval: float,
    last_refreshed: str,
) -> Text:
    """Render the top read-only status ribbon."""
    bar = Text()
    bar.append(" [READ-ONLY] ", style="bold black on cyan")
    bar.append("  Gateway: ", style="bold")
    if gateway.running:
        bar.append(f"ONLINE :{gateway.port} (PID {gateway.pid})", style="bold green")
    elif gateway.unreachable_pid is not None:
        bar.append(
            f"UNREACHABLE :{gateway.port} (PID {gateway.unreachable_pid})",
            style="bold yellow",
        )
    else:
        bar.append(f"OFFLINE :{gateway.port}", style="bold red")

    bar.append("  |  Ledger: ", style="dim")
    if gateway.db_exists:
        bar.append("events.db", style="green")
    else:
        bar.append("not created (read-only)", style="yellow")

    bar.append("  |  Refresh: ", style="dim")
    if paused:
        bar.append("PAUSED", style="bold yellow")
    elif refresh_interval <= 0:
        bar.append("MANUAL", style="cyan")
    else:
        bar.append(f"AUTO {refresh_interval:.1f}s", style="green")

    if last_refreshed:
        bar.append(f" ({last_refreshed})", style="dim")
    bar.append(f"  |  Home: {zima_home}", style="dim")
    return bar


def render_gateway_overview(snapshot: GatewaySnapshot) -> Text:
    """Render Gateway health, smee, scheduler, and queue summary."""
    text = Text()
    text.append("Gateway & Control Plane\n", style="bold cyan")

    if snapshot.running:
        _append_kv(
            text,
            "Status",
            f"ONLINE (http://{snapshot.host}:{snapshot.port}, PID {snapshot.pid})",
            value_style="bold green",
        )
        _append_kv(text, "Version", snapshot.version or "unknown")
        _append_kv(text, "Uptime", format_uptime(snapshot.uptime_seconds))
        _append_kv(
            text,
            "Webhook",
            f"{'enabled' if snapshot.webhook_enabled else 'disabled'} "
            f"({snapshot.routes_count} active gateway route(s))",
        )
    elif snapshot.unreachable_pid is not None:
        _append_kv(
            text,
            "Status",
            f"UNREACHABLE (PID {snapshot.unreachable_pid} alive, "
            f"http://{snapshot.host}:{snapshot.port}/health failed)",
            value_style="bold yellow",
        )
    else:
        _append_kv(
            text,
            "Status",
            f"OFFLINE (http://{snapshot.host}:{snapshot.port}/health unreachable)",
            value_style="bold red",
        )
        text.append(
            "  Note: Offline mode active. Local ledger, routes, tickets, and PJob history "
            "remain browsable read-only.\n",
            style="dim",
        )

    if snapshot.probe_error:
        _append_kv(text, "Probe Error", snapshot.probe_error, value_style="red")

    # Smee
    smee_val = snapshot.smee_status if snapshot.smee_enabled else "disabled"
    if snapshot.smee_enabled and snapshot.smee_last_activity_age_seconds is not None:
        smee_val = f"{smee_val} (last activity {snapshot.smee_last_activity_age_seconds:.0f}s ago)"
    smee_style = "green" if snapshot.smee_status == "connected" else "dim"
    _append_kv(text, "Smee", smee_val, value_style=smee_style)

    # Schedule
    if snapshot.schedule_enabled:
        sched_summary = (
            f"{snapshot.schedule_code or '-'} "
            f"(running={snapshot.schedule_running}, cycle={snapshot.schedule_cycle}, "
            f"stage={snapshot.schedule_stage}, active={list(snapshot.schedule_active_pjobs)})"
        )
    else:
        sched_summary = "disabled"
    _append_kv(text, "Schedule", sched_summary)

    # Queue concurrency info from /health
    if snapshot.queue_enabled:
        conc = (
            str(snapshot.queue_max_concurrency)
            if snapshot.queue_max_concurrency is not None
            else "?"
        )
        q_summary = (
            f"enabled (running={snapshot.queue_running}, "
            f"in_process={snapshot.queue_in_process_active}/{conc})"
        )
    else:
        q_summary = "disabled / gateway offline"
    _append_kv(text, "Dispatch Queue", q_summary)

    # Local declarative route configs
    route_line = f"{snapshot.configured_routes_count} valid YAML route(s)"
    if snapshot.route_load_errors_count > 0:
        route_line += f", {snapshot.route_load_errors_count} load error(s)"
    _append_kv(
        text,
        "Local Routes",
        route_line,
        value_style="yellow" if snapshot.route_load_errors_count > 0 else "",
    )

    ledger_line = "present (read-only)" if snapshot.db_exists else "absent (zero-side-effect mode)"
    _append_kv(text, "Event Ledger", ledger_line)

    if snapshot.plugin_load_error:
        _append_kv(
            text,
            "Plugins",
            f"registry error: {snapshot.plugin_load_error}",
            value_style="red",
        )
    elif snapshot.installed_plugins:
        summaries: list[str] = []
        has_issue = False
        for plugin in snapshot.installed_plugins:
            tag = f"{plugin.name} ({plugin.kind}, {plugin.short_sha or '-'})"
            if plugin.status != "ready":
                tag += f" [{plugin.status}]"
                has_issue = True
            summaries.append(tag)
        _append_kv(
            text,
            "Plugins",
            f"{len(snapshot.installed_plugins)} installed: " + ", ".join(summaries),
            value_style="yellow" if has_issue else "green",
        )
    else:
        _append_kv(text, "Plugins", "0 installed", value_style="dim")
    return text


def render_route_debug_empty(*, db_exists: bool, has_filter: bool) -> Text:
    """Render an informative empty state for the Route Debugger detail pane."""
    text = Text()
    text.append("Route Debugger (Offline Dry-Run)\n\n", style="bold cyan")
    if not db_exists:
        text.append(
            "No events.db found in ZIMA_HOME.\n"
            "TUI stays strictly read-only and will not implicitly create a database.\n",
            style="yellow",
        )
    elif has_filter:
        text.append("No events match the current filter. Press 'c' to clear filter.\n", style="dim")
    else:
        text.append(
            "Select an event on the left to inspect offline RouteEngine verdicts.\n", style="dim"
        )
    return text


def render_route_debug_detail(result: RouteDebugResult) -> Text:
    """Render full offline RouteEngine evaluation trace + persisted route audits."""
    ev = result.event
    text = Text()

    text.append("Event ", style="bold cyan")
    text.append(f"{ev.event_id}\n", style="bold white")
    _append_kv(text, "Source / Type", f"{ev.source} / {ev.event_type}")
    _append_kv(text, "Thread Key", ev.thread_key)
    _append_kv(text, "Actor", ev.actor)
    _append_kv(text, "Received At", ev.received_at)

    outcome_style = {
        "matched": "bold green",
        "denied": "bold red",
        "observed": "bold yellow",
        "no_match": "dim",
    }.get(result.outcome, "bold")
    text.append("\nOffline RouteEngine Verdict: ", style="bold")
    text.append(result.outcome.upper(), style=outcome_style)
    text.append(f"  ({result.total_routes} configured route(s))\n", style="dim")

    if result.route_load_errors:
        text.append(
            f"\nRoute Load Errors ({len(result.route_load_errors)}):\n",
            style="bold yellow",
        )
        for err in result.route_load_errors:
            text.append(f"  ! {err.code}: {err.error}\n", style="yellow")

    if result.matched:
        text.append(f"\nMatched Routes ({len(result.matched)}):\n", style="bold green")
        for m in result.matched:
            text.append("  + ", style="bold green")
            text.append(m.route_code, style="bold cyan")
            text.append(f" (priority={m.priority}) -> pjob={m.pjob_code}\n")
            text.append(f"    reason: {m.reason}\n", style="dim")
            if m.variables:
                text.append(f"    variables: {summarize_variables(m.variables)}\n", style="green")

    if result.denied:
        text.append(f"\nDenied Routes ({len(result.denied)}):\n", style="bold red")
        for d in result.denied:
            text.append("  x ", style="bold red")
            text.append(d.route_code, style="bold cyan")
            text.append(f" (priority={d.priority}) -> pjob={d.pjob_code}\n")
            text.append(f"    reason: {d.reason}\n", style="red")

    if result.observed:
        text.append(f"\nObserved Routes ({len(result.observed)}):\n", style="bold yellow")
        for o in result.observed:
            text.append("  ~ ", style="bold yellow")
            text.append(o.route_code, style="bold cyan")
            text.append(f" (priority={o.priority}) -> pjob={o.pjob_code}\n")
            text.append(f"    reason: {o.reason}\n", style="yellow")

    if result.skipped:
        text.append(f"\nSkipped Routes ({len(result.skipped)}):\n", style="bold dim")
        for s in result.skipped:
            text.append(f"  - {s.route_code} (priority={s.priority}): {s.reason}\n", style="dim")

    if result.total_routes == 0 and not result.route_load_errors:
        text.append(
            "\n  (No declarative YAML routes configured under ZIMA_HOME/configs/routes.)\n",
            style="dim",
        )

    text.append(
        f"\nPersisted Route Audits ({len(result.persisted_audits)}):\n",
        style="bold cyan",
    )
    if not result.persisted_audits:
        text.append("  (none recorded in route_audits for this event)\n", style="dim")
    else:
        for audit in result.persisted_audits:
            rc = audit.route_code or "-"
            pj = audit.target_pjob or "-"
            text.append(
                f"  - [{audit.decision}] route={rc} pjob={pj} | {audit.reason} "
                f"({audit.created_at})\n",
                style="dim",
            )

    text.append("\nRedacted Payload Preview:\n", style="bold cyan")
    text.append(summarize_payload_preview(ev.payload_redacted) + "\n")
    return text


def render_ticket_empty(*, db_exists: bool, has_filter: bool) -> Text:
    """Render an informative empty state for the Ticket detail/projection pane."""
    text = Text()
    text.append("Tickets & Cross-Thread Projection\n\n", style="bold cyan")
    if not db_exists:
        text.append(
            "No events.db found in ZIMA_HOME.\n"
            "TUI stays strictly read-only and will not implicitly create a database.\n",
            style="yellow",
        )
    elif has_filter:
        text.append(
            "No tickets match the current filter. Press 'c' to clear filter.\n", style="dim"
        )
    else:
        text.append("No tickets recorded yet, or select a ticket on the left.\n", style="dim")
    return text


def render_ticket_detail(
    detail: TicketDetailSnapshot,
    *,
    view_mode: str = "combined",
) -> Text:
    """Render Ticket subscriptions (literal ``[observe]``/``[authorize]``), Mandates, audits, and projection.

    Args:
        detail: Read-only Ticket detail snapshot.
        view_mode: ``"combined"`` (Overview + Projection) or ``"projection"``
            (focused full Markdown projection reading mode, toggled via ``t``).
    """
    t = detail.ticket
    text = Text()

    text.append(f"{t.ticket_id}", style="bold cyan")
    text.append(f" — {t.title}\n", style="bold")
    mode_label = "Projection Only" if view_mode == "projection" else "Overview + Projection"
    text.append(f"  View: {mode_label} (press 't' to toggle)\n", style="dim")
    _append_kv(text, "Status", t.status, value_style="bold green" if t.status == "open" else "")
    _append_kv(text, "Updated At", t.updated_at)
    if detail.correlation_keys:
        _append_kv(text, "Correlation Keys", ", ".join(detail.correlation_keys), value_style="cyan")

    if view_mode != "projection":
        # Subscribed Threads with explicit literal [observe] / [authorize] badges
        text.append(f"\nSubscribed Threads ({len(detail.threads)}):\n", style="bold")
        if not detail.threads:
            text.append("  (none)\n", style="dim")
        for lk in detail.threads:
            text.append(f"  - {lk.thread_key}  ")
            badge_style = "bold green" if lk.mode == "authorize" else "bold magenta"
            text.append(f"[{lk.mode}]", style=badge_style)
            text.append(f"  (by {lk.linked_by}, at {lk.linked_at})\n", style="dim")

        # Immutable Mandates
        text.append(f"\nImmutable Mandates ({len(detail.mandates)}):\n", style="bold")
        if not detail.mandates:
            text.append("  (none)\n", style="dim")
        for m in detail.mandates:
            text.append("  - ", style="dim")
            text.append(m.mandate_id, style="bold cyan")
            text.append(
                f"  granted_by={m.granted_by}  trigger_event={m.trigger_event_id}  "
                f"pjob={m.target_pjob or '-'}  route={m.route_code or 'direct'}\n"
            )
            if m.scope:
                text.append(f"    scope: {summarize_variables(m.scope)}\n", style="dim")

        # Collapsed Mandate Execution Audits (latest_only=True)
        text.append(
            f"\nMandate Execution Audits ({len(detail.audits)}, collapsed):\n", style="bold"
        )
        if not detail.audits:
            text.append("  (none)\n", style="dim")
        for a in detail.audits:
            text.append(
                f"  - exec={a.execution_id}  pjob={a.pjob_code}  status={a.status}  "
                f"mandate={a.mandate_id}  trigger={a.trigger_event_id}  by={a.granted_by}\n"
            )

    # Redacted Markdown Projection (from ThreadProjector.project_ticket)
    text.append(
        f"\nThreadProjector Context "
        f"(events: {detail.projection_included_events}/{detail.projection_total_events}, "
        f"truncated={'true' if detail.projection_truncated else 'false'}):\n",
        style="bold cyan",
    )
    if detail.projection_error:
        text.append(f"  Projection error: {detail.projection_error}\n", style="red")
    elif detail.projection_markdown:
        text.append("─" * 60 + "\n", style="dim")
        # Append verbatim via Text.append (zero markup parsing, preserves [REDACTED] etc.)
        text.append(detail.projection_markdown)
        if not detail.projection_markdown.endswith("\n"):
            text.append("\n")
    else:
        text.append("  (empty projection)\n", style="dim")

    return text


def render_queue_summary(snapshot: QueueAndJobsSnapshot) -> Text:
    """Render aggregate queue counters, global concurrency slots, and active thread locks."""
    s = snapshot.stats
    text = Text()
    text.append("Dispatch Queue Summary  ", style="bold cyan")

    slots = (
        f"{s.running}/{snapshot.max_concurrency}"
        if snapshot.max_concurrency is not None
        else f"{s.running}/n/a (gateway offline or queue off)"
    )
    text.append("Slots: ", style="bold")
    text.append(slots, style="bold green" if s.running > 0 else "dim")
    text.append("  |  ", style="dim")

    counters = [
        ("pending", s.pending, "yellow"),
        ("running", s.running, "green"),
        ("done", s.done, "cyan"),
        ("failed", s.failed, "red"),
        ("dead_letter", s.dead_letter, "bold red"),
    ]
    for idx, (label, count, style) in enumerate(counters):
        if idx > 0:
            text.append("  ")
        text.append(f"{label}=", style="dim")
        text.append(str(count), style=style if count > 0 else "dim")

    text.append(f"  |  live_pjobs={len(snapshot.running_pjobs)}\n", style="bold")

    text.append("Active thread_key locks: ", style="bold dim")
    if s.active_threads:
        text.append(", ".join(s.active_threads) + "\n", style="bold yellow")
    else:
        text.append("(none)\n", style="dim")
    return text


def render_pjob_log_detail(
    item: Optional[LivePJobItem],
    log_lines: Sequence[str],
    *,
    selected_task: Optional[DispatchTask] = None,
    gateway_logs: Sequence[str] = (),
) -> Text:
    """Render selected PJob / DispatchTask details and redacted log tail."""
    text = Text()

    if item is not None:
        text.append("PJob Execution: ", style="bold cyan")
        text.append(f"{item.pjob_code} / {item.execution_id}\n", style="bold")
        status_style = {
            "running": "bold green",
            "success": "green",
            "failed": "bold red",
            "dead": "red",
            "timeout": "yellow",
        }.get(item.status, "")
        _append_kv(text, "Status", item.status, value_style=status_style)
        pid_str = f"{item.pid} ({'alive' if item.alive else 'not alive'})" if item.pid else "-"
        _append_kv(text, "PID", pid_str)
        _append_kv(text, "Agent / Workflow", f"{item.agent or '-'} / {item.workflow or '-'}")
        _append_kv(text, "Started At", item.started_at or "-")
        _append_kv(text, "Duration", format_duration(item.duration_seconds))
        if item.returncode is not None:
            _append_kv(text, "Return Code", str(item.returncode))
        if item.log_path:
            _append_kv(text, "Log Path", item.log_path)
        if item.error_detail:
            text.append("\nError Detail:\n", style="bold red")
            text.append(item.error_detail + "\n", style="red")

        text.append("\nRedacted Log Tail:\n", style="bold cyan")
        if log_lines:
            text.append("─" * 56 + "\n", style="dim")
            for line in log_lines:
                text.append(line + "\n")
        elif item.stdout_preview:
            text.append("(Log file absent; showing redacted stdout preview)\n", style="dim")
            text.append(item.stdout_preview + "\n")
        else:
            text.append("  (No log file or output preview available.)\n", style="dim")
        return text

    if selected_task is not None:
        text.append("Dispatch Queue Task: ", style="bold cyan")
        text.append(f"{selected_task.task_id}\n", style="bold")
        _append_kv(text, "Status", selected_task.status)
        _append_kv(text, "PJob", selected_task.pjob_code)
        _append_kv(text, "Thread Key", selected_task.thread_key)
        _append_kv(text, "Event ID", selected_task.event_id or "-")
        _append_kv(text, "Attempts", f"{selected_task.attempts}/{selected_task.max_attempts}")
        _append_kv(text, "PID", str(selected_task.pid) if selected_task.pid is not None else "-")
        _append_kv(text, "Execution ID", selected_task.execution_id or "-")
        _append_kv(text, "Updated At", selected_task.updated_at)
        if selected_task.last_error:
            text.append("\nLast Error:\n", style="bold red")
            text.append(selected_task.last_error + "\n", style="red")
        text.append("\nGateway Log Tail (Redacted):\n", style="bold cyan")
        if gateway_logs:
            for line in gateway_logs:
                text.append(line + "\n")
        else:
            text.append("  (No gateway logs found.)\n", style="dim")
        return text

    text.append("Live PJobs & Gateway Log Tail\n", style="bold cyan")
    if gateway_logs:
        text.append("─" * 56 + "\n", style="dim")
        for line in gateway_logs:
            text.append(line + "\n")
    else:
        text.append(
            "\nNo running/recent PJobs or gateway logs found.\n"
            "Select a queue task or PJob on the left to inspect its details and log tail.\n",
            style="dim",
        )
    return text
