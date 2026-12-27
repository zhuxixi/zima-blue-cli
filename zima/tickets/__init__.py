"""Ticket, immutable Mandate, and multi-thread subscription domain layer (#321)."""

from zima.tickets.store import (
    AUTO_CORRELATE_LINKED_BY_PREFIX,
    DEFAULT_MAX_AUTO_CREATED_TICKETS_PER_SOURCE,
    DEFAULT_TICKET_LIMIT,
    MAX_TICKET_LIMIT,
    VALID_SUBSCRIPTION_MODES,
    VALID_TICKET_STATUSES,
    CorrelationResult,
    Mandate,
    MandateExecutionAudit,
    Ticket,
    TicketStore,
    TicketThread,
    is_auto_correlated_link,
    source_owns_key_namespace,
)

__all__ = [
    "AUTO_CORRELATE_LINKED_BY_PREFIX",
    "CorrelationResult",
    "DEFAULT_MAX_AUTO_CREATED_TICKETS_PER_SOURCE",
    "DEFAULT_TICKET_LIMIT",
    "MAX_TICKET_LIMIT",
    "Mandate",
    "MandateExecutionAudit",
    "Ticket",
    "TicketStore",
    "TicketThread",
    "VALID_SUBSCRIPTION_MODES",
    "VALID_TICKET_STATUSES",
    "is_auto_correlated_link",
    "source_owns_key_namespace",
]
