"""Pure formatting helpers for read-only observation data (#348).

Kept free of UI-framework imports so both the Textual TUI and any future
presentation layer (or unit tests) can share consistent formatting rules.
"""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional


def format_uptime(seconds: Optional[float]) -> str:
    """Format an uptime duration in seconds as a compact human-readable string."""
    if seconds is None or seconds < 0:
        return "-"
    total = int(seconds)
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {minutes}m"
    if hours > 0:
        return f"{hours}h {minutes}m {secs}s"
    if minutes > 0:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_duration(seconds: Optional[float]) -> str:
    """Format a PJob execution duration cleanly."""
    if seconds is None or isinstance(seconds, bool):
        return "-"
    try:
        val = float(seconds)
    except (TypeError, ValueError):
        return "-"
    if val < 0:
        return "-"
    if val < 60:
        return f"{val:.1f}s"
    return format_uptime(val)


def summarize_variables(variables: Mapping[str, Any], *, max_chars: int = 240) -> str:
    """Format rendered route variables on a single readable line."""
    if not variables:
        return "(none)"
    parts = [f"{k}={v}" for k, v in sorted(variables.items(), key=lambda kv: str(kv[0]))]
    joined = ", ".join(parts)
    if len(joined) > max_chars:
        return joined[: max(0, max_chars - 3)] + "..."
    return joined


def summarize_payload_preview(payload: Mapping[str, Any], *, max_chars: int = 1200) -> str:
    """Serialize a redacted event payload into bounded pretty JSON."""
    if not payload:
        return "{}"
    rendered = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True, default=str)
    if len(rendered) > max_chars:
        return rendered[: max(0, max_chars - 16)] + "\n... [truncated]"
    return rendered
