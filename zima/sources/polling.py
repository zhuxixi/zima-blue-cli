"""Pull active polling source protocol and pure CLI/stdio JSONL codec (#350).

Zero subprocess or network side effects live in this module: all wire-format
encoding/decoding, environment scrubbing, batch validation, and exponential
backoff calculations are pure functions so they can be unit-tested directly
without spawning child processes.
"""

from __future__ import annotations

import json
import re
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.exceptions import SourceProtocolError

POLL_PROTOCOL_VERSION: int = 1
MAX_CURSOR_LEN: int = 4_096
DEFAULT_STDERR_MAX_BYTES: int = 65_536  # 64 KiB

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCRUBBED_ENV_EXACT: frozenset[str] = frozenset({"ZIMA_WEBHOOK_SECRET"})
_SCRUBBED_ENV_PREFIXES: tuple[str, ...] = (
    "ZIMA_THREAD_",
    "ZIMA_MANDATE_",
    "ZIMA_TICKET_",
)


@dataclass(frozen=True)
class PollBatch:
    """Result returned by a single :meth:`PollingSource.poll` invocation.

    Attributes:
        events: Normalized ``EventEnvelope`` items fetched in this poll batch.
        next_cursor: Opaque checkpoint cursor to persist after events are durably
            recorded. ``None`` means "no cursor / reset to start" when
            ``cursor_provided`` is True.
        cursor_provided: Distinguishes "plugin explicitly emitted a cursor (even
            ``None``)" from "plugin emitted no cursor frame (keep previous cursor)".
        has_more: Hint to the scheduler that additional buffered items are ready
            to be fetched sooner than the normal idle poll interval.
    """

    events: list[EventEnvelope] = field(default_factory=list)
    next_cursor: Optional[str] = None
    cursor_provided: bool = True
    has_more: bool = False


class PollingSource(ABC):
    """Abstract base class for active Pull event sources (#350).

    Coexists alongside Push :class:`zima.sources.base.EventSource`. Python
    in-process plugins register under the ``zima.polling_sources`` entry-point
    group; cross-language external plugins are bridged via ``CliPollingSource``
    in ``zima.serve.poller``.
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique plugin identifier (e.g. ``'file-jsonl'``, ``'jira-issues'``)."""

    @abstractmethod
    def poll(
        self,
        cursor: Optional[str],
        config: Mapping[str, Any],
        *,
        max_events: int = 200,
        stop_event: Optional[threading.Event] = None,
    ) -> PollBatch:
        """Fetch the next batch of normalized events starting from ``cursor``."""


def validate_cursor(cursor: Any) -> Optional[str]:
    """Validate an opaque cursor value (``None`` or bounded control-free string)."""
    if cursor is None:
        return None
    if not isinstance(cursor, str):
        raise SourceProtocolError(f"Cursor must be a string or null (got {type(cursor).__name__})")
    if len(cursor) > MAX_CURSOR_LEN:
        raise SourceProtocolError(
            f"Cursor exceeds maximum length ({len(cursor)} > {MAX_CURSOR_LEN})"
        )
    if _CONTROL_CHARS_RE.search(cursor):
        raise SourceProtocolError("Cursor must not contain control characters")
    return cursor


def compute_backoff_seconds(
    consecutive_errors: int,
    *,
    base_seconds: float = 5.0,
    max_seconds: float = 300.0,
) -> float:
    """Compute capped exponential backoff delay for consecutive poll failures."""
    if isinstance(consecutive_errors, bool) or consecutive_errors <= 0:
        return 0.0
    exponent = min(int(consecutive_errors) - 1, 30)
    delay = float(base_seconds) * (2**exponent)
    return min(float(max_seconds), delay)


def scrub_plugin_env(
    base_env: Mapping[str, str],
    *,
    source_name: str,
    cursor: Optional[str],
    max_events: int,
) -> dict[str, str]:
    """Build child env for CLI Pull plugins with gateway secrets & nested context scrubbed."""
    env: dict[str, str] = {}
    for key, val in base_env.items():
        if key in _SCRUBBED_ENV_EXACT:
            continue
        if any(key.startswith(prefix) for prefix in _SCRUBBED_ENV_PREFIXES):
            continue
        env[key] = val

    env["ZIMA_POLL_PROTOCOL_VERSION"] = str(POLL_PROTOCOL_VERSION)
    env["ZIMA_POLL_SOURCE"] = source_name
    env["ZIMA_POLL_MAX_EVENTS"] = str(int(max_events))
    if cursor is not None:
        env["ZIMA_POLL_CURSOR"] = cursor
    else:
        env.pop("ZIMA_POLL_CURSOR", None)
    return env


def build_cli_poll_input(
    *,
    source_name: str,
    cursor: Optional[str],
    config: Mapping[str, Any],
    max_events: int,
) -> bytes:
    """Encode the single-line UTF-8 JSON stdin payload for the CLI/stdio JSONL v1 protocol."""
    validate_cursor(cursor)
    payload = {
        "protocol_version": POLL_PROTOCOL_VERSION,
        "source": source_name,
        "cursor": cursor,
        "config": dict(config),
        "max_events": int(max_events),
    }
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise SourceProtocolError(f"Failed to serialize CLI poll input JSON: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _parse_event_frame(
    event_data: Any,
    *,
    source_name: str,
    line_no: int,
) -> EventEnvelope:
    if not isinstance(event_data, dict):
        raise SourceProtocolError(f"Line {line_no}: 'event' frame payload must be a JSON object")

    raw_source = event_data.get("source")
    if raw_source is None or (isinstance(raw_source, str) and not raw_source.strip()):
        resolved_source = source_name
    elif isinstance(raw_source, str):
        resolved_source = raw_source.strip().lower()
        if resolved_source != source_name:
            raise SourceProtocolError(
                f"Line {line_no}: event source {resolved_source!r} does not match configured "
                f"source {source_name!r}"
            )
    else:
        raise SourceProtocolError(f"Line {line_no}: event 'source' must be a string")

    for req_key in ("event_type", "thread_key", "actor", "idempotency_key"):
        if req_key not in event_data:
            raise SourceProtocolError(f"Line {line_no}: event missing required field '{req_key}'")

    occurred_at = event_data.get("occurred_at")
    if occurred_at is None or (isinstance(occurred_at, str) and not occurred_at.strip()):
        occurred_at = now_utc_iso()

    payload = event_data.get("payload")
    if payload is None:
        payload = {}
    elif not isinstance(payload, dict):
        raise SourceProtocolError(f"Line {line_no}: event 'payload' must be a JSON object")

    raw_payload = event_data.get("raw_payload")
    event_id = event_data.get("event_id")
    received_at = event_data.get("received_at")

    try:
        return EventEnvelope.create(
            source=resolved_source,
            event_type=event_data["event_type"],
            thread_key=event_data["thread_key"],
            actor=event_data["actor"],
            idempotency_key=event_data["idempotency_key"],
            occurred_at=occurred_at,
            payload=payload,
            raw_payload=raw_payload,
            event_id=event_id,
            received_at=received_at,
        )
    except ValueError as exc:
        raise SourceProtocolError(f"Line {line_no}: invalid EventEnvelope: {exc}") from exc


def parse_cli_poll_output(
    raw_stdout: bytes,
    *,
    source_name: str,
    previous_cursor: Optional[str],
    max_events: int,
) -> PollBatch:
    """Parse stdout JSONL bytes produced by a cross-language CLI Pull plugin.

    Wire format (protocol v1):
    - Blank lines are ignored.
    - Event frame: ``{"type": "event", "event": {...}}`` (at most ``max_events``).
    - Cursor frame: ``{"type": "cursor", "cursor": "<str>|null", "has_more": false}``
      (at most 1 frame; when omitted, ``previous_cursor`` is preserved).
    """
    try:
        text = raw_stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceProtocolError(f"CLI plugin stdout is not valid UTF-8: {exc}") from exc

    events: list[EventEnvelope] = []
    cursor_provided = False
    next_cursor: Optional[str] = previous_cursor
    has_more = False

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            frame = json.loads(line)
        except json.JSONDecodeError as exc:
            raise SourceProtocolError(f"Line {line_no}: invalid JSONL frame: {exc}") from exc
        if not isinstance(frame, dict):
            raise SourceProtocolError(f"Line {line_no}: JSONL frame must be a JSON object")

        frame_type = frame.get("type")
        if frame_type == "event":
            if len(events) >= max_events:
                raise SourceProtocolError(
                    f"CLI plugin exceeded max_events limit ({max_events}) at line {line_no}"
                )
            envelope = _parse_event_frame(
                frame.get("event"),
                source_name=source_name,
                line_no=line_no,
            )
            events.append(envelope)
        elif frame_type == "cursor":
            if cursor_provided:
                raise SourceProtocolError(
                    f"Line {line_no}: multiple 'cursor' frames emitted in one poll batch"
                )
            if "cursor" not in frame:
                raise SourceProtocolError(f"Line {line_no}: 'cursor' frame missing 'cursor' key")
            next_cursor = validate_cursor(frame["cursor"])
            raw_has_more = frame.get("has_more", False)
            if not isinstance(raw_has_more, bool):
                raise SourceProtocolError(
                    f"Line {line_no}: 'cursor' frame field 'has_more' must be a boolean"
                )
            has_more = raw_has_more
            cursor_provided = True
        else:
            raise SourceProtocolError(
                f"Line {line_no}: unsupported JSONL frame type {frame_type!r} "
                "(expected 'event' or 'cursor')"
            )

    batch = PollBatch(
        events=events,
        next_cursor=next_cursor,
        cursor_provided=cursor_provided,
        has_more=has_more,
    )
    return validate_poll_batch(batch, source_name=source_name, max_events=max_events)


def validate_poll_batch(
    batch: Any,
    *,
    source_name: str,
    max_events: int,
) -> PollBatch:
    """Enforce fail-closed batch invariants for both Python and CLI Pull plugins."""
    if not isinstance(batch, PollBatch):
        raise SourceProtocolError(
            f"PollingSource.poll must return PollBatch (got {type(batch).__name__})"
        )
    if not isinstance(batch.events, list):
        raise SourceProtocolError("PollBatch.events must be a list of EventEnvelope")
    if len(batch.events) > max_events:
        raise SourceProtocolError(
            f"PollBatch exceeded max_events limit ({len(batch.events)} > {max_events})"
        )
    validate_cursor(batch.next_cursor)
    if not isinstance(batch.cursor_provided, bool):
        raise SourceProtocolError("PollBatch.cursor_provided must be a boolean")
    if not isinstance(batch.has_more, bool):
        raise SourceProtocolError("PollBatch.has_more must be a boolean")

    norm_source = source_name.strip().lower()
    for idx, env in enumerate(batch.events):
        if not isinstance(env, EventEnvelope):
            raise SourceProtocolError(
                f"PollBatch.events[{idx}] must be an EventEnvelope (got {type(env).__name__})"
            )
        errors = env.validate()
        if errors:
            raise SourceProtocolError(f"PollBatch.events[{idx}] invalid: {'; '.join(errors)}")
        if env.source != norm_source:
            raise SourceProtocolError(
                f"PollBatch.events[{idx}] source {env.source!r} does not match "
                f"configured source {norm_source!r}"
            )
    return batch
