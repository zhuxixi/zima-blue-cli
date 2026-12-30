"""Pure Push CLI/stdio JSON v1 wire protocol codec (#368).

Zero subprocess or network side effects live here. Symmetric to the Pull
CLI/stdio JSONL v1 protocol in ``zima.sources.polling``.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.projection.projector import redact_string
from zima.sources.exceptions import SourceProtocolError

PUSH_PROTOCOL_VERSION: int = 1
ALLOWED_REJECTED_HTTP_STATUSES: frozenset[int] = frozenset({400, 401, 403})
DEFAULT_REJECTED_HTTP_STATUS: int = 401
MAX_REASON_CHARS: int = 512


@dataclass(frozen=True)
class CliPushResult:
    """Decoded outcome from a single Push CLI/stdio JSON v1 invocation."""

    outcome: str  # "event" | "ignored" | "rejected"
    envelope: Optional[EventEnvelope] = None
    reason: str = ""
    http_status: Optional[int] = None


def normalize_http_headers(headers: Optional[Mapping[str, Any]]) -> dict[str, str]:
    """Normalize HTTP headers into lowercased ``key -> value`` strings.

    When ``headers`` exposes ``get_all`` (such as ``http.client.HTTPMessage``),
    duplicate header names are joined with ``", "`` per RFC 9110.
    """
    if headers is None:
        return {}
    get_all = getattr(headers, "get_all", None)
    normalized: dict[str, str] = {}
    if callable(get_all):
        seen_lower: set[str] = set()
        for raw_key in headers.keys():
            if not isinstance(raw_key, str):
                continue
            low = raw_key.lower()
            if low in seen_lower:
                continue
            seen_lower.add(low)
            values = get_all(raw_key) or []
            normalized[low] = ", ".join(str(v) for v in values if v is not None)
        return normalized

    for raw_key, raw_val in headers.items():
        if not isinstance(raw_key, str):
            continue
        low = raw_key.lower()
        val_str = "" if raw_val is None else str(raw_val)
        if low in normalized:
            normalized[low] = f"{normalized[low]}, {val_str}"
        else:
            normalized[low] = val_str
    return normalized


def build_cli_push_input(
    *,
    source_name: str,
    headers: Optional[Mapping[str, Any]],
    raw_body: bytes,
    config: Optional[Mapping[str, Any]] = None,
) -> bytes:
    """Encode the single-line UTF-8 JSON stdin request for Push CLI/stdio JSON v1."""
    if not isinstance(raw_body, (bytes, bytearray)):
        raise SourceProtocolError(f"raw_body must be bytes (got {type(raw_body).__name__})")
    payload = {
        "protocol_version": PUSH_PROTOCOL_VERSION,
        "source": source_name.strip().lower(),
        "headers": normalize_http_headers(headers),
        "raw_body_base64": base64.b64encode(bytes(raw_body)).decode("ascii"),
        "config": dict(config) if config is not None else {},
    }
    try:
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise SourceProtocolError(f"Failed to serialize CLI push input JSON: {exc}") from exc
    return (text + "\n").encode("utf-8")


def _parse_push_event(event_data: Any, *, source_name: str) -> EventEnvelope:
    if not isinstance(event_data, dict):
        raise SourceProtocolError("Push 'event' frame payload must be a JSON object")

    norm_source = source_name.strip().lower()
    raw_source = event_data.get("source")
    if raw_source is None or (isinstance(raw_source, str) and not raw_source.strip()):
        resolved_source = norm_source
    elif isinstance(raw_source, str):
        resolved_source = raw_source.strip().lower()
        if resolved_source != norm_source:
            raise SourceProtocolError(
                f"Push event source {resolved_source!r} does not match installed "
                f"plugin source {norm_source!r}"
            )
    else:
        raise SourceProtocolError("Push event 'source' must be a string")

    for req_key in ("event_type", "thread_key", "actor", "idempotency_key"):
        if req_key not in event_data:
            raise SourceProtocolError(f"Push event missing required field '{req_key}'")

    occurred_at = event_data.get("occurred_at")
    if occurred_at is None or (isinstance(occurred_at, str) and not occurred_at.strip()):
        occurred_at = now_utc_iso()

    payload = event_data.get("payload")
    if payload is None:
        payload = {}
    elif not isinstance(payload, dict):
        raise SourceProtocolError("Push event 'payload' must be a JSON object")

    try:
        envelope = EventEnvelope.create(
            source=resolved_source,
            event_type=event_data["event_type"],
            thread_key=event_data["thread_key"],
            actor=event_data["actor"],
            idempotency_key=event_data["idempotency_key"],
            occurred_at=occurred_at,
            payload=payload,
            raw_payload=event_data.get("raw_payload"),
            event_id=event_data.get("event_id"),
            received_at=event_data.get("received_at"),
        )
    except ValueError as exc:
        raise SourceProtocolError(f"Invalid Push EventEnvelope: {exc}") from exc

    errors = envelope.validate()
    if errors:
        raise SourceProtocolError(f"Invalid Push EventEnvelope: {'; '.join(errors)}")
    return envelope


def _sanitize_reason(raw_reason: Any, *, default: str = "") -> str:
    if raw_reason is None:
        return default
    if not isinstance(raw_reason, str):
        raise SourceProtocolError(
            f"Push frame 'reason' must be a string (got {type(raw_reason).__name__})"
        )
    cleaned = redact_string(raw_reason).strip()
    if len(cleaned) > MAX_REASON_CHARS:
        cleaned = cleaned[:MAX_REASON_CHARS]
    return cleaned or default


def parse_cli_push_output(raw_stdout: bytes, *, source_name: str) -> CliPushResult:
    """Parse stdout bytes from a Push CLI/stdio JSON v1 plugin (single JSON object only).

    Fail-closed rules:
    - Empty / whitespace-only stdout is a protocol error (never silently ``ignored``).
    - Multiple JSON objects or trailing non-whitespace is a protocol error.
    - ``event.source`` is strictly verified against ``source_name`` to prevent spoofing.
    - ``rejected.http_status`` is restricted to ``{400, 401, 403}`` (default ``401``).
    """
    try:
        text = raw_stdout.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceProtocolError(f"Push CLI plugin stdout is not valid UTF-8: {exc}") from exc

    stripped = text.strip()
    if not stripped:
        raise SourceProtocolError("Push CLI plugin emitted empty stdout")

    decoder = json.JSONDecoder()
    try:
        frame, end_idx = decoder.raw_decode(stripped)
    except json.JSONDecodeError as exc:
        raise SourceProtocolError(f"Push CLI plugin emitted invalid JSON: {exc}") from exc

    trailing = stripped[end_idx:].strip()
    if trailing:
        raise SourceProtocolError(
            "Push CLI plugin emitted multiple JSON values or trailing non-whitespace"
        )
    if not isinstance(frame, dict):
        raise SourceProtocolError(
            f"Push CLI plugin stdout must be a JSON object (got {type(frame).__name__})"
        )

    frame_type = frame.get("type")
    if frame_type == "event":
        envelope = _parse_push_event(frame.get("event"), source_name=source_name)
        return CliPushResult(outcome="event", envelope=envelope)

    if frame_type == "ignored":
        reason = _sanitize_reason(frame.get("reason"), default="")
        return CliPushResult(outcome="ignored", reason=reason)

    if frame_type == "rejected":
        raw_status = frame.get("http_status", DEFAULT_REJECTED_HTTP_STATUS)
        if isinstance(raw_status, bool) or not isinstance(raw_status, int):
            raise SourceProtocolError(
                "Push 'rejected' frame field 'http_status' must be an integer (400, 401, or 403)"
            )
        if raw_status not in ALLOWED_REJECTED_HTTP_STATUSES:
            raise SourceProtocolError(
                f"Push 'rejected' frame http_status {raw_status} is not allowed "
                f"(expected one of {sorted(ALLOWED_REJECTED_HTTP_STATUSES)})"
            )
        default_reason = "invalid payload" if raw_status == 400 else "unauthorized"
        reason = _sanitize_reason(frame.get("reason"), default=default_reason)
        return CliPushResult(outcome="rejected", reason=reason, http_status=raw_status)

    raise SourceProtocolError(
        f"Unsupported Push CLI frame type {frame_type!r} "
        "(expected 'event', 'ignored', or 'rejected')"
    )
