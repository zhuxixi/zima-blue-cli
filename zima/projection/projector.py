"""Read-only chronological Thread message projector with redaction and UTF-8 caps (#320)."""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional, Sequence

from zima.events.envelope import EventEnvelope
from zima.events.ledger import get_events_db_path
from zima.events.semantic import SEMANTIC_FIELD_NAMES, extract_semantic_fields
from zima.tickets.store import TicketStore

DEFAULT_MAX_EVENTS: int = 50
MAX_EVENTS_LIMIT: int = 500
DEFAULT_MAX_BYTES: int = 32_768
MIN_MAX_BYTES: int = 256
MAX_MAX_BYTES: int = 512_000
_MAX_REDACT_DEPTH: int = 16
_PER_STRING_JSON_CAP: int = 8_192

_BUSY_TIMEOUT_MS: int = 15_000
_CONNECT_TIMEOUT_SECONDS: float = 15.0

_SENSITIVE_KEY_RE = re.compile(
    r"(token|secret|password|passwd|credential|private[-_]?key|api[-_]?key|authorization|cookie|_pat\b)",
    re.IGNORECASE,
)
_INLINE_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:ghp|gho|ghs|ghu)_[A-Za-z0-9]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"), "[REDACTED]"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}"), "Bearer [REDACTED]"),
    (
        re.compile(
            r"(?i)\b([A-Za-z0-9_-]*(?:api[_-]?key|token|secret|password|passwd))"
            r"(['\"]?)\s*([:=])\s*(?:(['\"])[^\r\n'\"]{8,}\4|[^\s,'\";]{8,})"
        ),
        r"\1\2\3[REDACTED]",
    ),
)


def truncate_utf8_bytes(text: str, limit: int) -> str:
    """Truncate ``text`` to at most ``limit`` UTF-8 bytes without splitting codepoints."""
    if limit <= 0:
        return ""
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", errors="ignore")


def redact_string(text: str) -> str:
    """Mask inline credential patterns inside a string value."""
    result = text
    for pattern, replacement in _INLINE_SECRET_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_value(
    value: Any,
    *,
    _depth: int = 0,
    max_string_bytes: Optional[int] = None,
) -> Any:
    """Recursively redact sensitive keys and inline token patterns in payload structures."""
    if _depth >= _MAX_REDACT_DEPTH:
        return "[TRUNCATED_DEPTH]"
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in sorted(value.items(), key=lambda kv: str(kv[0])):
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str):
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = redact_value(
                    v,
                    _depth=_depth + 1,
                    max_string_bytes=max_string_bytes,
                )
        return sanitized
    if isinstance(value, list):
        return [
            redact_value(item, _depth=_depth + 1, max_string_bytes=max_string_bytes)
            for item in value
        ]
    if isinstance(value, str):
        cleaned = redact_string(value)
        if max_string_bytes is not None and len(cleaned.encode("utf-8")) > max_string_bytes:
            suffix = "...[truncated]"
            budget = max(0, max_string_bytes - len(suffix.encode("utf-8")))
            cleaned = truncate_utf8_bytes(cleaned, budget) + suffix
        return cleaned
    return value


@dataclass(frozen=True)
class ThreadProjection:
    """Deterministic read-only projection of a ``thread_key`` event stream."""

    thread_key: str
    total_events: int
    included_events: int
    omitted_events: int
    truncated: bool
    latest_event_id: str
    markdown: str
    json_data: dict[str, Any]
    json_text: str

    def write_to_dir(self, target_dir: Path) -> tuple[Path, Path]:
        """Write ``thread-context.md`` and ``thread-context.json`` into ``target_dir``."""
        target_dir.mkdir(parents=True, exist_ok=True)
        md_path = target_dir / "thread-context.md"
        json_path = target_dir / "thread-context.json"
        md_path.write_text(self.markdown, encoding="utf-8")
        json_path.write_text(self.json_text, encoding="utf-8")
        return md_path, json_path


@dataclass(frozen=True)
class TicketProjection:
    """Deterministic read-only aggregated projection across all Threads linked to a Ticket (#321)."""

    ticket_id: str
    ticket_title: str
    thread_keys: tuple[str, ...]
    total_events: int
    included_events: int
    omitted_events: int
    truncated: bool
    latest_event_id: str
    markdown: str
    json_data: dict[str, Any]
    json_text: str

    def write_to_dir(self, target_dir: Path) -> tuple[Path, Path]:
        """Write ``ticket-context.md`` and ``ticket-context.json`` into ``target_dir``."""
        target_dir.mkdir(parents=True, exist_ok=True)
        md_path = target_dir / "ticket-context.md"
        json_path = target_dir / "ticket-context.json"
        md_path.write_text(self.markdown, encoding="utf-8")
        json_path.write_text(self.json_text, encoding="utf-8")
        return md_path, json_path


def _format_size_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KiB"
    return f"{size / (1024 * 1024):.1f} MiB"


def _sanitize_semantic_dict(
    envelope: EventEnvelope,
    *,
    max_string_bytes: Optional[int] = _PER_STRING_JSON_CAP,
) -> Optional[dict[str, Any]]:
    fields = extract_semantic_fields(envelope)
    if not fields.has_content:
        return None

    def _cap_str(text: str) -> str:
        cleaned = redact_string(text)
        if max_string_bytes is not None and len(cleaned.encode("utf-8")) > max_string_bytes:
            suffix = "...[truncated]"
            budget = max(0, max_string_bytes - len(suffix.encode("utf-8")))
            return truncate_utf8_bytes(cleaned, budget) + suffix
        return cleaned

    sem: dict[str, Any] = {"schema": fields.schema}
    if fields.title is not None:
        sem["title"] = _cap_str(fields.title)
    if fields.summary is not None:
        sem["summary"] = _cap_str(fields.summary)
    if fields.body_markdown is not None:
        sem["body_markdown"] = _cap_str(fields.body_markdown)
    if fields.status is not None:
        sem["status"] = redact_string(fields.status)
    if fields.priority is not None:
        sem["priority"] = redact_string(fields.priority)
    if fields.labels:
        sem["labels"] = [redact_string(lbl) for lbl in fields.labels]
    if fields.url is not None:
        sem["url"] = redact_string(fields.url)
    if fields.attachments:
        sanitized_atts: list[dict[str, Any]] = []
        for att in fields.attachments:
            entry: dict[str, Any] = {"name": redact_string(att.name)}
            if att.mime_type is not None:
                entry["mime_type"] = redact_string(att.mime_type)
            if att.size_bytes is not None:
                entry["size_bytes"] = att.size_bytes
            if att.url is not None:
                entry["url"] = redact_string(att.url)
            sanitized_atts.append(entry)
        sem["attachments"] = sanitized_atts
    if fields.correlation_keys:
        sem["correlation_keys"] = [redact_string(k) for k in fields.correlation_keys]
    return sem


def _sanitize_event_dict(
    envelope: EventEnvelope,
    *,
    max_string_bytes: Optional[int] = _PER_STRING_JSON_CAP,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "event_id": envelope.event_id,
        "source": envelope.source,
        "event_type": envelope.event_type,
        "thread_key": envelope.thread_key,
        "actor": envelope.actor,
        "idempotency_key": envelope.idempotency_key,
        "occurred_at": envelope.occurred_at,
        "received_at": envelope.received_at,
        "payload": redact_value(envelope.payload, max_string_bytes=max_string_bytes),
    }
    sem = _sanitize_semantic_dict(envelope, max_string_bytes=max_string_bytes)
    if sem is not None:
        out["semantic"] = sem
    return out


def _extract_extra_payload(ev_dict: dict[str, Any]) -> dict[str, Any]:
    payload = ev_dict.get("payload")
    if not isinstance(payload, dict):
        return {}
    if isinstance(payload.get("semantic"), dict):
        return {k: v for k, v in payload.items() if k != "semantic"}
    return {k: v for k, v in payload.items() if k not in SEMANTIC_FIELD_NAMES}


def _format_semantic_event_markdown(
    ev_dict: dict[str, Any],
    sem: dict[str, Any],
    *,
    is_trigger: bool = False,
    payload_byte_cap: Optional[int] = None,
    include_thread: bool = False,
    subscription_mode: Optional[str] = None,
) -> str:
    tag = " [LATEST/TRIGGER]" if is_trigger else ""
    title = sem.get("title")
    if title:
        heading = f"## {title} (`{ev_dict['event_type']}` · `{ev_dict['event_id']}`){tag}"
    else:
        heading = f"## {ev_dict['event_type']} (`{ev_dict['event_id']}`){tag}"

    lines = [
        heading,
        f"- **Source**: `{ev_dict['source']}`",
    ]
    if include_thread:
        mode_note = f" ({subscription_mode})" if subscription_mode else ""
        lines.append(f"- **Thread**: `{ev_dict['thread_key']}`{mode_note}")
    lines.append(f"- **Actor**: `{ev_dict['actor']}`")

    meta_parts: list[str] = []
    if sem.get("status"):
        meta_parts.append(f"**Status**: `{sem['status']}`")
    if sem.get("priority"):
        meta_parts.append(f"**Priority**: `{sem['priority']}`")
    if meta_parts:
        lines.append("- " + " | ".join(meta_parts))

    if sem.get("labels"):
        labels_fmt = ", ".join(f"`{lbl}`" for lbl in sem["labels"])
        lines.append(f"- **Labels**: {labels_fmt}")
    if sem.get("url"):
        lines.append(f"- **URL**: {sem['url']}")
    if sem.get("correlation_keys"):
        keys_fmt = ", ".join(f"`{k}`" for k in sem["correlation_keys"])
        lines.append(f"- **Correlation Keys**: {keys_fmt}")

    lines.append(f"- **Occurred At**: `{ev_dict['occurred_at']}`")
    lines.append(f"- **Received At**: `{ev_dict['received_at']}`")

    remaining_cap = payload_byte_cap
    if sem.get("summary"):
        summary_text = str(sem["summary"])
        if remaining_cap is not None and _utf8_len(summary_text) > remaining_cap:
            suffix = "...[truncated]"
            budget = max(0, remaining_cap - _utf8_len(suffix))
            summary_text = truncate_utf8_bytes(summary_text, budget) + suffix
        lines.append(f"- **Summary**: {summary_text}")
        if remaining_cap is not None:
            remaining_cap = max(0, remaining_cap - _utf8_len(summary_text))

    if sem.get("body_markdown"):
        body_text = str(sem["body_markdown"])
        if remaining_cap is not None and _utf8_len(body_text) > remaining_cap:
            suffix = "\n... [body truncated]"
            budget = max(0, remaining_cap - _utf8_len(suffix))
            body_text = truncate_utf8_bytes(body_text, budget) + suffix
        lines.append("- **Body**:")
        lines.append("")
        lines.append(body_text)
        lines.append("")
        if remaining_cap is not None:
            remaining_cap = max(0, remaining_cap - _utf8_len(body_text))

    if sem.get("attachments"):
        lines.append("- **Attachments**:")
        for att in sem["attachments"]:
            details: list[str] = []
            if att.get("mime_type"):
                details.append(str(att["mime_type"]))
            if isinstance(att.get("size_bytes"), int):
                details.append(_format_size_bytes(att["size_bytes"]))
            meta_str = f" ({', '.join(details)})" if details else ""
            url_str = f" — {att['url']}" if att.get("url") else ""
            lines.append(f"  - `{att['name']}`{meta_str}{url_str}")

    extra_payload = _extract_extra_payload(ev_dict)
    if extra_payload:
        extra_str = json.dumps(extra_payload, indent=2, ensure_ascii=False, sort_keys=True)
        if remaining_cap is not None and _utf8_len(extra_str) > remaining_cap:
            suffix = "\n... [payload truncated]"
            budget = max(0, remaining_cap - _utf8_len(suffix))
            extra_str = truncate_utf8_bytes(extra_str, budget) + suffix
        lines.extend(["- **Details**:", "```json", extra_str, "```"])

    lines.append("")
    return "\n".join(lines)


def _format_event_markdown(
    ev_dict: dict[str, Any],
    *,
    is_trigger: bool = False,
    payload_byte_cap: Optional[int] = None,
    include_thread: bool = False,
    subscription_mode: Optional[str] = None,
) -> str:
    sem = ev_dict.get("semantic")
    if isinstance(sem, dict) and sem:
        return _format_semantic_event_markdown(
            ev_dict,
            sem,
            is_trigger=is_trigger,
            payload_byte_cap=payload_byte_cap,
            include_thread=include_thread,
            subscription_mode=subscription_mode,
        )

    tag = " [LATEST/TRIGGER]" if is_trigger else ""
    payload_str = json.dumps(ev_dict["payload"], indent=2, ensure_ascii=False, sort_keys=True)
    if payload_byte_cap is not None and len(payload_str.encode("utf-8")) > payload_byte_cap:
        suffix = "\n... [payload truncated]"
        budget = max(0, payload_byte_cap - len(suffix.encode("utf-8")))
        payload_str = truncate_utf8_bytes(payload_str, budget) + suffix
    lines = [
        f"## {ev_dict['event_type']} (`{ev_dict['event_id']}`){tag}",
        f"- **Source**: `{ev_dict['source']}`",
    ]
    if include_thread:
        mode_note = f" ({subscription_mode})" if subscription_mode else ""
        lines.append(f"- **Thread**: `{ev_dict['thread_key']}`{mode_note}")
    lines.extend(
        [
            f"- **Actor**: `{ev_dict['actor']}`",
            f"- **Occurred At**: `{ev_dict['occurred_at']}`",
            f"- **Received At**: `{ev_dict['received_at']}`",
            "- **Payload**:",
            "```json",
            payload_str,
            "```",
            "",
        ]
    )
    return "\n".join(lines)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


class ThreadProjector:
    """Projects normalized ``EventLedger`` history for a ``thread_key`` into MD + JSON."""

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._db_path = get_events_db_path() if db_path is None else Path(db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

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

    def _load_thread_events(
        self,
        thread_key: str,
        *,
        max_events: int,
        trigger_event_id: Optional[str] = None,
    ) -> tuple[list[EventEnvelope], int]:
        """Read up to ``max_events`` newest events for ``thread_key`` in chronological order.

        When ``trigger_event_id`` falls outside the newest ``max_events`` slice, fetches it
        explicitly and retains it in place of the oldest window entry so the requested trigger
        is never silently dropped.
        """
        if not self._db_path.exists():
            return [], 0
        clean_trigger = str(trigger_event_id or "").strip() or None
        try:
            with closing(self._connect_ro()) as conn:
                total_row = conn.execute(
                    "SELECT COUNT(*) FROM events WHERE thread_key = ?",
                    (thread_key,),
                ).fetchone()
                total = int(total_row[0]) if total_row else 0
                if total == 0:
                    return [], 0
                rows = list(
                    conn.execute(
                        """
                        SELECT * FROM events
                        WHERE thread_key = ?
                        ORDER BY received_at DESC, seq DESC
                        LIMIT ?
                        """,
                        (thread_key, max_events),
                    ).fetchall()
                )
                if clean_trigger and not any(row["event_id"] == clean_trigger for row in rows):
                    trigger_row = conn.execute(
                        """
                        SELECT * FROM events
                        WHERE thread_key = ? AND event_id = ?
                        LIMIT 1
                        """,
                        (thread_key, clean_trigger),
                    ).fetchone()
                    if trigger_row is not None:
                        if len(rows) >= max_events and rows:
                            rows = rows[:-1]
                        rows.append(trigger_row)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return [], 0
            raise

        envelopes = [
            EventEnvelope(
                event_id=row["event_id"],
                source=row["source"],
                event_type=row["event_type"],
                thread_key=row["thread_key"],
                actor=row["actor"],
                idempotency_key=row["idempotency_key"],
                occurred_at=row["occurred_at"],
                received_at=row["received_at"],
                payload=json.loads(row["payload_json"]),
                raw_payload=json.loads(row["raw_payload_json"]),
            )
            for row in reversed(rows)
        ]
        return envelopes, total

    def project_thread(
        self,
        thread_key: str,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        trigger_event_id: Optional[str] = None,
    ) -> ThreadProjection:
        """Read ``thread_key`` events from SQLite (read-only) and build MD + JSON projection."""
        clean_key = str(thread_key or "").strip()
        if not clean_key:
            raise ValueError("thread_key cannot be empty")
        if (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or not (1 <= max_events <= MAX_EVENTS_LIMIT)
        ):
            raise ValueError(f"max_events must be an integer between 1 and {MAX_EVENTS_LIMIT}")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES)
        ):
            raise ValueError(
                f"max_bytes must be an integer between {MIN_MAX_BYTES} and {MAX_MAX_BYTES}"
            )

        events, total = self._load_thread_events(
            clean_key,
            max_events=max_events,
            trigger_event_id=trigger_event_id,
        )
        return self.project_events(
            clean_key,
            events,
            total_events=total,
            max_events=max_events,
            max_bytes=max_bytes,
            trigger_event_id=trigger_event_id,
        )

    def project_events(
        self,
        thread_key: str,
        events: Sequence[EventEnvelope],
        *,
        total_events: Optional[int] = None,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        trigger_event_id: Optional[str] = None,
    ) -> ThreadProjection:
        """Deterministically project an ordered sequence of events into Markdown and JSON."""
        clean_key = str(thread_key or "").strip()
        if not clean_key:
            raise ValueError("thread_key cannot be empty")
        if (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or not (1 <= max_events <= MAX_EVENTS_LIMIT)
        ):
            raise ValueError(f"max_events must be an integer between 1 and {MAX_EVENTS_LIMIT}")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES)
        ):
            raise ValueError(
                f"max_bytes must be an integer between {MIN_MAX_BYTES} and {MAX_MAX_BYTES}"
            )

        clean_trigger = str(trigger_event_id or "").strip() or None

        # Keep chronological order (oldest -> newest) and cap by max_events,
        # preserving an explicit trigger_event_id even when older than the window.
        matching = [ev for ev in events if ev.thread_key == clean_key]
        matching.sort(key=lambda ev: (ev.received_at, ev.occurred_at, ev.event_id))
        computed_total = len(matching) if total_events is None else max(total_events, len(matching))
        if len(matching) > max_events:
            window = matching[-max_events:]
            if clean_trigger and not any(ev.event_id == clean_trigger for ev in window):
                trigger_ev = next((ev for ev in matching if ev.event_id == clean_trigger), None)
                if trigger_ev is not None:
                    window = [trigger_ev] + window[1:]
            matching = window

        if not matching:
            trigger_not_found = bool(clean_trigger)
            trigger_line = (
                f"- **Trigger Event**: `{clean_trigger}` (not found in thread)\n"
                if trigger_not_found
                else ""
            )
            header = (
                f"# Thread Context: `{clean_key}`\n\n"
                "- **Total Events**: 0\n"
                "- **Included Events**: 0\n"
                f"{trigger_line}"
                "- **Truncated**: false\n\n"
                "_No normalized events recorded for this thread._\n"
            )
            markdown = truncate_utf8_bytes(header, max_bytes)
            json_data: dict[str, Any] = {
                "thread_key": clean_key,
                "total_events": 0,
                "included_events": 0,
                "omitted_events": 0,
                "truncated": False,
                "max_events": max_events,
                "max_bytes": max_bytes,
                "trigger_event_id": clean_trigger or "",
                "trigger_not_found": trigger_not_found,
                "events": [],
            }
            json_text = json.dumps(json_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
            return ThreadProjection(
                thread_key=clean_key,
                total_events=0,
                included_events=0,
                omitted_events=0,
                truncated=False,
                latest_event_id=clean_trigger or "",
                markdown=markdown,
                json_data=json_data,
                json_text=json_text,
            )

        # Identify the trigger event. If caller requested a specific trigger_event_id
        # that does not exist in the thread, keep the caller's ID and mark
        # trigger_not_found=True instead of silently relabeling the newest event.
        trigger_idx: Optional[int] = None
        if clean_trigger:
            for idx, ev in enumerate(matching):
                if ev.event_id == clean_trigger:
                    trigger_idx = idx
                    break
            if trigger_idx is not None:
                latest_id = matching[trigger_idx].event_id
                trigger_not_found = False
                anchor_idx = trigger_idx
            else:
                latest_id = clean_trigger
                trigger_not_found = True
                anchor_idx = len(matching) - 1
        else:
            trigger_idx = len(matching) - 1
            latest_id = matching[trigger_idx].event_id
            trigger_not_found = False
            anchor_idx = trigger_idx

        sanitized_all = [_sanitize_event_dict(ev) for ev in matching]
        blocks_all = [
            _format_event_markdown(
                ev_d,
                is_trigger=(trigger_idx is not None and idx == trigger_idx),
            )
            for idx, ev_d in enumerate(sanitized_all)
        ]

        def _build_header(included_count: int, omitted_count: int, is_truncated: bool) -> str:
            trigger_suffix = " (not found in thread)" if trigger_not_found else ""
            lines = [
                f"# Thread Context: `{clean_key}`",
                "",
                f"- **Total Events**: {computed_total}",
                f"- **Included Events**: {included_count}",
                f"- **Trigger Event**: `{latest_id}`{trigger_suffix}",
                f"- **Truncated**: {'true' if is_truncated else 'false'}",
                "",
            ]
            if omitted_count > 0:
                lines.append(
                    f"> Note: {omitted_count} older event(s) omitted "
                    f"(limit: {max_events} events / {max_bytes} UTF-8 bytes)."
                )
                lines.append("")
            return "\n".join(lines)

        omitted_by_count = computed_total - len(matching)
        full_header = _build_header(len(matching), omitted_by_count, omitted_by_count > 0)
        full_md = full_header + "\n".join(blocks_all)

        if _utf8_len(full_md) <= max_bytes:
            selected_indices = list(range(len(matching)))
            truncated = omitted_by_count > 0
            markdown = full_md
        else:
            truncated = True
            # Always keep anchor event (trigger event, or newest if trigger not found) first;
            # pack remaining events newest-to-oldest.
            selected_set: set[int] = {anchor_idx}
            reserve_header = _build_header(len(matching), computed_total, True)
            anchor_block = blocks_all[anchor_idx]
            remaining_budget = max_bytes - _utf8_len(reserve_header)

            if _utf8_len(anchor_block) > remaining_budget:
                # Shrink anchor event payload/body safely at UTF-8 boundary so it fits.
                is_anchor_trigger = trigger_idx is not None and anchor_idx == trigger_idx
                anchor_shell = {**sanitized_all[anchor_idx], "payload": {}}
                if isinstance(anchor_shell.get("semantic"), dict):
                    anchor_shell["semantic"] = {
                        k: v
                        for k, v in anchor_shell["semantic"].items()
                        if k not in {"body_markdown", "summary"}
                    }
                shell_overhead = _utf8_len(
                    _format_event_markdown(
                        anchor_shell,
                        is_trigger=is_anchor_trigger,
                    )
                )
                payload_budget = max(0, remaining_budget - shell_overhead - 32)
                anchor_block = _format_event_markdown(
                    sanitized_all[anchor_idx],
                    is_trigger=is_anchor_trigger,
                    payload_byte_cap=payload_budget,
                )
                blocks_all[anchor_idx] = anchor_block
                used_bytes = _utf8_len(anchor_block)
            else:
                used_bytes = _utf8_len(anchor_block)
                # Pack older/other events from newest to oldest within remaining budget.
                for idx in range(len(matching) - 1, -1, -1):
                    if idx == anchor_idx:
                        continue
                    candidate_bytes = _utf8_len(blocks_all[idx]) + 1
                    if used_bytes + candidate_bytes <= remaining_budget:
                        selected_set.add(idx)
                        used_bytes += candidate_bytes

            selected_indices = sorted(selected_set)
            omitted_total = computed_total - len(selected_indices)
            final_header = _build_header(len(selected_indices), omitted_total, True)
            markdown = final_header + "\n".join(blocks_all[i] for i in selected_indices)
            if _utf8_len(markdown) > max_bytes:
                markdown = truncate_utf8_bytes(markdown, max_bytes)

        selected_events = [sanitized_all[i] for i in selected_indices]
        omitted_final = computed_total - len(selected_events)
        json_data = {
            "thread_key": clean_key,
            "total_events": computed_total,
            "included_events": len(selected_events),
            "omitted_events": omitted_final,
            "truncated": truncated,
            "max_events": max_events,
            "max_bytes": max_bytes,
            "trigger_event_id": latest_id,
            "trigger_not_found": trigger_not_found,
            "events": selected_events,
        }
        json_text = json.dumps(json_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

        return ThreadProjection(
            thread_key=clean_key,
            total_events=computed_total,
            included_events=len(selected_events),
            omitted_events=omitted_final,
            truncated=truncated,
            latest_event_id=latest_id,
            markdown=markdown,
            json_data=json_data,
            json_text=json_text,
        )

    def _load_multi_thread_events(
        self,
        thread_keys: Sequence[str],
        *,
        max_events: int,
        trigger_event_id: Optional[str] = None,
    ) -> tuple[list[EventEnvelope], int]:
        """Read up to ``max_events`` newest events across multiple ``thread_keys`` read-only."""
        unique_keys = list(dict.fromkeys(k for k in thread_keys if k))
        if not unique_keys or not self._db_path.exists():
            return [], 0
        placeholders = ", ".join("?" for _ in unique_keys)
        clean_trigger = str(trigger_event_id or "").strip() or None
        try:
            with closing(self._connect_ro()) as conn:
                total_row = conn.execute(
                    f"SELECT COUNT(*) FROM events WHERE thread_key IN ({placeholders})",
                    tuple(unique_keys),
                ).fetchone()
                total = int(total_row[0]) if total_row else 0
                if total == 0:
                    return [], 0
                rows = list(
                    conn.execute(
                        f"""
                        SELECT * FROM events
                        WHERE thread_key IN ({placeholders})
                        ORDER BY received_at DESC, seq DESC
                        LIMIT ?
                        """,
                        (*unique_keys, max_events),
                    ).fetchall()
                )
                if clean_trigger and not any(row["event_id"] == clean_trigger for row in rows):
                    trigger_row = conn.execute(
                        f"""
                        SELECT * FROM events
                        WHERE thread_key IN ({placeholders}) AND event_id = ?
                        LIMIT 1
                        """,
                        (*unique_keys, clean_trigger),
                    ).fetchone()
                    if trigger_row is not None:
                        if len(rows) >= max_events and rows:
                            rows = rows[:-1]
                        rows.append(trigger_row)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return [], 0
            raise

        envelopes = [
            EventEnvelope(
                event_id=row["event_id"],
                source=row["source"],
                event_type=row["event_type"],
                thread_key=row["thread_key"],
                actor=row["actor"],
                idempotency_key=row["idempotency_key"],
                occurred_at=row["occurred_at"],
                received_at=row["received_at"],
                payload=json.loads(row["payload_json"]),
                raw_payload=json.loads(row["raw_payload_json"]),
            )
            for row in reversed(rows)
        ]
        return envelopes, total

    def project_ticket(
        self,
        ticket_id: str,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
        trigger_event_id: Optional[str] = None,
    ) -> TicketProjection:
        """Read-only aggregated chronological projection across all Threads linked to ``ticket_id``."""
        clean_ticket_id = str(ticket_id or "").strip()
        if not clean_ticket_id:
            raise ValueError("ticket_id cannot be empty")
        if (
            isinstance(max_events, bool)
            or not isinstance(max_events, int)
            or not (1 <= max_events <= MAX_EVENTS_LIMIT)
        ):
            raise ValueError(f"max_events must be an integer between 1 and {MAX_EVENTS_LIMIT}")
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES)
        ):
            raise ValueError(
                f"max_bytes must be an integer between {MIN_MAX_BYTES} and {MAX_MAX_BYTES}"
            )

        store = TicketStore(db_path=self._db_path, read_only=True)
        ticket = store.get_ticket(clean_ticket_id)
        if ticket is None:
            raise ValueError(f"Ticket '{clean_ticket_id}' not found")
        links = store.list_ticket_threads(clean_ticket_id)
        correlation_keys = tuple(store.list_ticket_correlations(clean_ticket_id))
        mode_by_thread = {link.thread_key: link.mode for link in links}
        thread_keys = tuple(link.thread_key for link in links)
        events, total = self._load_multi_thread_events(
            thread_keys,
            max_events=max_events,
            trigger_event_id=trigger_event_id,
        )

        clean_trigger = str(trigger_event_id or "").strip() or None
        matching = sorted(events, key=lambda ev: (ev.received_at, ev.occurred_at, ev.event_id))
        computed_total = max(total, len(matching))
        if len(matching) > max_events:
            window = matching[-max_events:]
            if clean_trigger and not any(ev.event_id == clean_trigger for ev in window):
                trigger_ev = next((ev for ev in matching if ev.event_id == clean_trigger), None)
                if trigger_ev is not None:
                    window = [trigger_ev] + window[1:]
            matching = window

        threads_meta = [{"thread_key": link.thread_key, "mode": link.mode} for link in links]

        if not matching:
            trigger_not_found = bool(clean_trigger)
            trigger_line = (
                f"- **Trigger Event**: `{clean_trigger}` (not found in ticket threads)\n"
                if trigger_not_found
                else ""
            )
            threads_lines = (
                "\n".join(f"  - `{link.thread_key}` (`{link.mode}`)" for link in links)
                if links
                else "  - _none_"
            )
            corr_line = (
                f"- **Correlation Keys**: {', '.join(f'`{redact_string(k)}`' for k in correlation_keys)}\n"
                if correlation_keys
                else ""
            )
            header = (
                f"# Ticket Context: `{clean_ticket_id}` — {ticket.title}\n\n"
                f"- **Status**: `{ticket.status}`\n"
                f"{corr_line}"
                f"- **Subscribed Threads ({len(links)})**:\n{threads_lines}\n"
                "- **Total Events**: 0\n"
                "- **Included Events**: 0\n"
                f"{trigger_line}"
                "- **Truncated**: false\n\n"
                "_No normalized events recorded across subscribed threads._\n"
            )
            markdown = truncate_utf8_bytes(header, max_bytes)
            json_data: dict[str, Any] = {
                "ticket_id": clean_ticket_id,
                "ticket_title": ticket.title,
                "ticket_status": ticket.status,
                "correlation_keys": [redact_string(k) for k in correlation_keys],
                "threads": threads_meta,
                "total_events": 0,
                "included_events": 0,
                "omitted_events": 0,
                "truncated": False,
                "max_events": max_events,
                "max_bytes": max_bytes,
                "trigger_event_id": clean_trigger or "",
                "trigger_not_found": trigger_not_found,
                "events": [],
            }
            json_text = json.dumps(json_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
            return TicketProjection(
                ticket_id=clean_ticket_id,
                ticket_title=ticket.title,
                thread_keys=thread_keys,
                total_events=0,
                included_events=0,
                omitted_events=0,
                truncated=False,
                latest_event_id=clean_trigger or "",
                markdown=markdown,
                json_data=json_data,
                json_text=json_text,
            )

        trigger_idx: Optional[int] = None
        if clean_trigger:
            for idx, ev in enumerate(matching):
                if ev.event_id == clean_trigger:
                    trigger_idx = idx
                    break
            if trigger_idx is not None:
                latest_id = matching[trigger_idx].event_id
                trigger_not_found = False
                anchor_idx = trigger_idx
            else:
                latest_id = clean_trigger
                trigger_not_found = True
                anchor_idx = len(matching) - 1
        else:
            trigger_idx = len(matching) - 1
            latest_id = matching[trigger_idx].event_id
            trigger_not_found = False
            anchor_idx = trigger_idx

        sanitized_all = [
            {
                **_sanitize_event_dict(ev),
                "subscription_mode": mode_by_thread.get(ev.thread_key, "observe"),
            }
            for ev in matching
        ]
        blocks_all = [
            _format_event_markdown(
                ev_d,
                is_trigger=(trigger_idx is not None and idx == trigger_idx),
                include_thread=True,
                subscription_mode=ev_d["subscription_mode"],
            )
            for idx, ev_d in enumerate(sanitized_all)
        ]

        def _build_ticket_header(
            included_count: int, omitted_count: int, is_truncated: bool
        ) -> str:
            trigger_suffix = " (not found in ticket threads)" if trigger_not_found else ""
            lines = [
                f"# Ticket Context: `{clean_ticket_id}` — {ticket.title}",
                "",
                f"- **Status**: `{ticket.status}`",
            ]
            if correlation_keys:
                lines.append(
                    "- **Correlation Keys**: "
                    + ", ".join(f"`{redact_string(k)}`" for k in correlation_keys)
                )
            lines.extend(
                [
                    f"- **Subscribed Threads ({len(links)})**: "
                    + ", ".join(f"`{link.thread_key}` ({link.mode})" for link in links),
                    f"- **Total Events**: {computed_total}",
                    f"- **Included Events**: {included_count}",
                    f"- **Trigger Event**: `{latest_id}`{trigger_suffix}",
                    f"- **Truncated**: {'true' if is_truncated else 'false'}",
                    "",
                ]
            )
            if omitted_count > 0:
                lines.append(
                    f"> Note: {omitted_count} older event(s) omitted "
                    f"(limit: {max_events} events / {max_bytes} UTF-8 bytes)."
                )
                lines.append("")
            return "\n".join(lines)

        omitted_by_count = computed_total - len(matching)
        full_header = _build_ticket_header(len(matching), omitted_by_count, omitted_by_count > 0)
        full_md = full_header + "\n".join(blocks_all)

        if _utf8_len(full_md) <= max_bytes:
            selected_indices = list(range(len(matching)))
            truncated = omitted_by_count > 0
            markdown = full_md
        else:
            truncated = True
            selected_set: set[int] = {anchor_idx}
            reserve_header = _build_ticket_header(len(matching), computed_total, True)
            anchor_block = blocks_all[anchor_idx]
            remaining_budget = max_bytes - _utf8_len(reserve_header)

            if _utf8_len(anchor_block) > remaining_budget:
                is_anchor_trigger = trigger_idx is not None and anchor_idx == trigger_idx
                anchor_shell = {**sanitized_all[anchor_idx], "payload": {}}
                if isinstance(anchor_shell.get("semantic"), dict):
                    anchor_shell["semantic"] = {
                        k: v
                        for k, v in anchor_shell["semantic"].items()
                        if k not in {"body_markdown", "summary"}
                    }
                shell_overhead = _utf8_len(
                    _format_event_markdown(
                        anchor_shell,
                        is_trigger=is_anchor_trigger,
                        include_thread=True,
                        subscription_mode=sanitized_all[anchor_idx]["subscription_mode"],
                    )
                )
                payload_budget = max(0, remaining_budget - shell_overhead - 32)
                anchor_block = _format_event_markdown(
                    sanitized_all[anchor_idx],
                    is_trigger=is_anchor_trigger,
                    payload_byte_cap=payload_budget,
                    include_thread=True,
                    subscription_mode=sanitized_all[anchor_idx]["subscription_mode"],
                )
                blocks_all[anchor_idx] = anchor_block
                used_bytes = _utf8_len(anchor_block)
            else:
                used_bytes = _utf8_len(anchor_block)
                for idx in range(len(matching) - 1, -1, -1):
                    if idx == anchor_idx:
                        continue
                    candidate_bytes = _utf8_len(blocks_all[idx]) + 1
                    if used_bytes + candidate_bytes <= remaining_budget:
                        selected_set.add(idx)
                        used_bytes += candidate_bytes

            selected_indices = sorted(selected_set)
            omitted_total = computed_total - len(selected_indices)
            final_header = _build_ticket_header(len(selected_indices), omitted_total, True)
            markdown = final_header + "\n".join(blocks_all[i] for i in selected_indices)
            if _utf8_len(markdown) > max_bytes:
                markdown = truncate_utf8_bytes(markdown, max_bytes)

        selected_events = [sanitized_all[i] for i in selected_indices]
        omitted_final = computed_total - len(selected_events)
        json_data = {
            "ticket_id": clean_ticket_id,
            "ticket_title": ticket.title,
            "ticket_status": ticket.status,
            "correlation_keys": [redact_string(k) for k in correlation_keys],
            "threads": threads_meta,
            "total_events": computed_total,
            "included_events": len(selected_events),
            "omitted_events": omitted_final,
            "truncated": truncated,
            "max_events": max_events,
            "max_bytes": max_bytes,
            "trigger_event_id": latest_id,
            "trigger_not_found": trigger_not_found,
            "events": selected_events,
        }
        json_text = json.dumps(json_data, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

        return TicketProjection(
            ticket_id=clean_ticket_id,
            ticket_title=ticket.title,
            thread_keys=thread_keys,
            total_events=computed_total,
            included_events=len(selected_events),
            omitted_events=omitted_final,
            truncated=truncated,
            latest_event_id=latest_id,
            markdown=markdown,
            json_data=json_data,
            json_text=json_text,
        )
