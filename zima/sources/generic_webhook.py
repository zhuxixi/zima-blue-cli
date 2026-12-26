"""Generic signed JSON webhook EventSource plugin (#322).

Demonstrates onboarding a completely non-GitHub inbound event source through
the ``zima.event_sources`` entry-point group without modifying queue, ledger,
or ``PJobExecutor`` core code.

Wire contract:
- Signature header: ``X-Zima-Signature: sha256=<hex>`` computed over
  ``f"{timestamp}.".encode("utf-8") + raw_body`` using HMAC-SHA256.
- Timestamp header: ``X-Zima-Timestamp: <unix_epoch_seconds>`` validated
  against a bounded replay window (default ±300s).
- JSON payload:
  ``{"channel", "thread_id", "event_type", "delivery_id", "sender", "message", ...}``
  normalized into ``EventEnvelope`` with
  ``thread_key = "webhook:topic:<channel>:<thread_id>"`` and
  ``idempotency_key = "generic-webhook:<channel>:<delivery_id>"``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping, Optional

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.base import EventSource, get_header
from zima.sources.exceptions import SourcePayloadError

HEADER_SIGNATURE = "X-Zima-Signature"
HEADER_TIMESTAMP = "X-Zima-Timestamp"
HEADER_DELIVERY = "X-Zima-Delivery"
DEFAULT_REPLAY_TOLERANCE_SECONDS = 300

_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SAFE_EVENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")
_SAFE_DELIVERY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SAFE_ACTOR_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,128}$")


def sign_generic_webhook_payload(raw_body: bytes, secret: str, timestamp: int) -> str:
    """Compute the ``X-Zima-Signature`` HMAC-SHA256 header value for ``raw_body``."""
    signed_bytes = f"{int(timestamp)}.".encode("utf-8") + raw_body
    digest = hmac.new(secret.encode("utf-8"), signed_bytes, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _parse_iso_to_canonical_utc(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return now_utc_iso()
    cleaned = value.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return now_utc_iso()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def build_generic_webhook_thread_key(channel: str, thread_id: str) -> str:
    """Build canonical ``webhook:topic:<channel>:<thread_id>`` thread key."""
    return f"webhook:topic:{channel.strip()}:{thread_id.strip()}"


def build_generic_webhook_idempotency_key(channel: str, delivery_id: str) -> str:
    """Build deterministic idempotency key for cross-restart deduplication."""
    return f"generic-webhook:{channel.strip()}:{delivery_id.strip()}"


class GenericWebhookSource(EventSource):
    """Signed JSON webhook ``EventSource`` with HMAC + timestamp anti-replay."""

    def __init__(
        self,
        *,
        replay_tolerance_seconds: int = DEFAULT_REPLAY_TOLERANCE_SECONDS,
        clock: Optional[Callable[[], float]] = None,
    ) -> None:
        if isinstance(replay_tolerance_seconds, bool) or replay_tolerance_seconds < 0:
            raise ValueError("replay_tolerance_seconds must be a non-negative integer")
        self._replay_tolerance_seconds = int(replay_tolerance_seconds)
        self._clock = clock if clock is not None else time.time

    @property
    def name(self) -> str:
        return "generic-webhook"

    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        secret: Optional[str] = None,
    ) -> bool:
        """Verify HMAC-SHA256 signature and timestamp replay window (fail-closed when secret set)."""
        if not secret:
            return True

        sig_header = get_header(headers, HEADER_SIGNATURE).strip()
        ts_header = get_header(headers, HEADER_TIMESTAMP).strip()
        if not sig_header or not ts_header:
            return False
        if not sig_header.isascii() or not sig_header.startswith("sha256="):
            return False
        if not ts_header.isascii() or not ts_header.isdigit():
            return False

        try:
            timestamp = int(ts_header)
        except ValueError:
            return False

        now_ts = int(self._clock())
        if abs(now_ts - timestamp) > self._replay_tolerance_seconds:
            return False

        expected = sign_generic_webhook_payload(raw_body, secret, timestamp)
        return hmac.compare_digest(expected.encode("ascii"), sig_header.encode("ascii"))

    def parse(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
    ) -> dict[str, Any]:
        """Decode UTF-8 JSON object payload, raising ``SourcePayloadError`` on malformed input."""
        try:
            text = raw_body.decode("utf-8")
            parsed = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourcePayloadError(f"Invalid generic-webhook JSON payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise SourcePayloadError("Generic-webhook payload must be a JSON object")
        return parsed

    def normalize(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[EventEnvelope]:
        """Normalize heterogeneous webhook JSON into a canonical ``EventEnvelope``."""
        if not isinstance(parsed, dict):
            return None

        raw_channel = parsed.get("channel")
        raw_thread_id = parsed.get("thread_id")
        raw_event_type = parsed.get("event_type", "message.created")
        raw_delivery = parsed.get("delivery_id")
        if raw_delivery is None:
            raw_delivery = get_header(headers, HEADER_DELIVERY)

        if not all(
            isinstance(val, str)
            for val in (raw_channel, raw_thread_id, raw_event_type, raw_delivery)
        ):
            return None

        channel = raw_channel.strip()
        thread_id = raw_thread_id.strip()
        event_type = raw_event_type.strip()
        delivery_id = raw_delivery.strip()

        if not _SAFE_SEGMENT_RE.match(channel):
            return None
        if not _SAFE_SEGMENT_RE.match(thread_id):
            return None
        if not _SAFE_EVENT_TYPE_RE.match(event_type):
            return None
        if not _SAFE_DELIVERY_RE.match(delivery_id):
            return None

        raw_sender = parsed.get("sender")
        if isinstance(raw_sender, dict):
            actor = str(raw_sender.get("id") or raw_sender.get("login") or "").strip()
            sender_name = str(raw_sender.get("name") or "").strip()
        elif isinstance(raw_sender, str):
            actor = raw_sender.strip()
            sender_name = ""
        else:
            actor = str(parsed.get("actor") or "").strip()
            sender_name = ""

        if not actor or not _SAFE_ACTOR_RE.match(actor):
            return None

        raw_message = parsed.get("message")
        if isinstance(raw_message, dict):
            text = str(raw_message.get("text") or "")
        elif isinstance(raw_message, str):
            text = raw_message
        else:
            text = str(parsed.get("text") or "")

        metadata = parsed.get("metadata")
        if not isinstance(metadata, dict):
            metadata = {}

        occurred_at = _parse_iso_to_canonical_utc(parsed.get("occurred_at"))
        thread_key = build_generic_webhook_thread_key(channel, thread_id)
        idempotency_key = build_generic_webhook_idempotency_key(channel, delivery_id)

        normalized_payload: dict[str, Any] = {
            "channel": channel,
            "thread_id": thread_id,
            "delivery_id": delivery_id,
            "text": text,
        }
        if sender_name:
            normalized_payload["sender_name"] = sender_name
        if metadata:
            normalized_payload["metadata"] = metadata

        return EventEnvelope.create(
            source=self.name,
            event_type=event_type,
            thread_key=thread_key,
            actor=actor,
            idempotency_key=idempotency_key,
            occurred_at=occurred_at,
            payload=normalized_payload,
            raw_payload=dict(parsed),
        )
