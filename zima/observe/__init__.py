"""Reusable read-only observation & ViewModel query layer (`zima.observe`, #348).

This package aggregates gateway health, EventSource metadata, SQLite WAL
event ledger, offline RouteEngine evaluations, Ticket/Mandate projections,
dispatch queue stats, and PJob execution logs with zero write side effects
and zero UI-framework coupling (shared by the Textual TUI and any future
local Web Console).
"""

from zima.observe.formatters import (
    format_duration,
    format_uptime,
    summarize_payload_preview,
    summarize_variables,
)
from zima.observe.models import (
    EventFilter,
    EventSummary,
    GatewaySnapshot,
    LivePJobItem,
    QueueAndJobsSnapshot,
    RouteDebugResult,
    SourceSnapshot,
    TicketDetailSnapshot,
    TicketListItem,
)
from zima.observe.service import (
    ReadOnlyObserver,
    filter_events,
    parse_event_filter_query,
    read_redacted_log_tail,
)

__all__ = [
    "EventFilter",
    "EventSummary",
    "GatewaySnapshot",
    "LivePJobItem",
    "QueueAndJobsSnapshot",
    "ReadOnlyObserver",
    "RouteDebugResult",
    "SourceSnapshot",
    "TicketDetailSnapshot",
    "TicketListItem",
    "filter_events",
    "format_duration",
    "format_uptime",
    "parse_event_filter_query",
    "read_redacted_log_tail",
    "summarize_payload_preview",
    "summarize_variables",
]
