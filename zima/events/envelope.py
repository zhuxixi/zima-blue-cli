"""Normalized event envelope model and strict validation (#315)."""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

MAX_EVENT_ID_LEN: int = 128
MAX_SOURCE_LEN: int = 64
MAX_EVENT_TYPE_LEN: int = 128
MAX_THREAD_KEY_LEN: int = 256
MAX_ACTOR_LEN: int = 128
MAX_IDEMPOTENCY_KEY_LEN: int = 256
MAX_PAYLOAD_BYTES: int = 512_000
MAX_RAW_PAYLOAD_BYTES: int = 1_048_576

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SOURCE_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_EVENT_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_REQUIRED_KEYS = (
    "event_id",
    "source",
    "event_type",
    "thread_key",
    "actor",
    "idempotency_key",
    "occurred_at",
    "received_at",
    "payload",
)


def generate_event_id() -> str:
    """Return a globally unique event identifier."""
    return f"evt_{uuid.uuid4().hex}"


def now_utc_iso() -> str:
    """Return the current UTC timestamp in canonical fixed-width ``...ffffffZ`` format."""
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def normalize_utc_timestamp(value: Any, *, field_name: str = "timestamp") -> str:
    """Validate and canonicalize an ISO-8601 timezone-aware timestamp to fixed-width UTC.

    Always emits 6 microsecond digits (``YYYY-MM-DDTHH:MM:SS.ffffffZ``) so
    lexicographic ordering and range comparisons in SQLite stay strictly
    chronological even when whole-second and fractional-second timestamps share
    the same second. Rejects non-strings, control characters, date-only
    strings, and naive timestamps without a UTC offset.
    """
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be an ISO-8601 string")
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    raw = value.strip()
    if not raw:
        raise ValueError(f"{field_name} must be a non-empty ISO-8601 timestamp")
    if "T" not in raw and "t" not in raw and " " not in raw:
        raise ValueError(f"{field_name} must include a time component (got {raw!r})")
    normalized_input = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        dt = datetime.fromisoformat(normalized_input)
    except ValueError as exc:
        raise ValueError(f"{field_name} is not a valid ISO-8601 timestamp: {raw!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must include timezone info (UTC 'Z' or offset): {raw!r}")
    return dt.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _validate_scalar_str(
    value: Any,
    *,
    field_name: str,
    max_len: int,
    pattern: Optional[re.Pattern[str]] = None,
) -> Optional[str]:
    if not isinstance(value, str):
        return f"{field_name} must be a string"
    if not value or not value.strip():
        return f"{field_name} cannot be empty"
    if value != value.strip():
        return f"{field_name} must not have leading or trailing whitespace"
    if _CONTROL_CHARS_RE.search(value):
        return f"{field_name} must not contain control characters"
    if len(value) > max_len:
        return f"{field_name} exceeds maximum length ({len(value)} > {max_len})"
    if pattern is not None and not pattern.match(value):
        return f"{field_name} has invalid format: {value!r}"
    return None


def _encode_json_bounded(value: Any, *, field_name: str, max_bytes: int) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} must be valid JSON-serializable data: {exc}") from exc
    size = len(encoded.encode("utf-8"))
    if size > max_bytes:
        raise ValueError(f"{field_name} exceeds maximum size ({size} > {max_bytes} bytes)")
    return encoded


@dataclass(frozen=True)
class EventEnvelope:
    """Standardized, source-agnostic message envelope persisted in ``EventLedger``."""

    event_id: str
    source: str
    event_type: str
    thread_key: str
    actor: str
    idempotency_key: str
    occurred_at: str
    received_at: str
    payload: dict[str, Any] = field(default_factory=dict)
    raw_payload: Any = None

    def validate(self) -> list[str]:
        """Validate all envelope invariants and return a list of error strings."""
        errors: list[str] = []

        for field_name, val, max_len, pattern in (
            ("event_id", self.event_id, MAX_EVENT_ID_LEN, None),
            ("source", self.source, MAX_SOURCE_LEN, _SOURCE_RE),
            ("event_type", self.event_type, MAX_EVENT_TYPE_LEN, _EVENT_TYPE_RE),
            ("thread_key", self.thread_key, MAX_THREAD_KEY_LEN, None),
            ("actor", self.actor, MAX_ACTOR_LEN, None),
            ("idempotency_key", self.idempotency_key, MAX_IDEMPOTENCY_KEY_LEN, None),
        ):
            err = _validate_scalar_str(val, field_name=field_name, max_len=max_len, pattern=pattern)
            if err:
                errors.append(err)

        for ts_field, ts_val in (
            ("occurred_at", self.occurred_at),
            ("received_at", self.received_at),
        ):
            try:
                canonical = normalize_utc_timestamp(ts_val, field_name=ts_field)
            except ValueError as exc:
                errors.append(str(exc))
            else:
                if ts_val != canonical:
                    errors.append(
                        f"{ts_field} must be in canonical UTC microsecond format "
                        f"({canonical!r}, got {ts_val!r})"
                    )

        if not isinstance(self.payload, dict):
            errors.append("payload must be a JSON object (dict)")
        else:
            try:
                _encode_json_bounded(
                    self.payload, field_name="payload", max_bytes=MAX_PAYLOAD_BYTES
                )
            except ValueError as exc:
                errors.append(str(exc))

        try:
            _encode_json_bounded(
                self.raw_payload, field_name="raw_payload", max_bytes=MAX_RAW_PAYLOAD_BYTES
            )
        except ValueError as exc:
            errors.append(str(exc))

        return errors

    @classmethod
    def create(
        cls,
        *,
        source: str,
        event_type: str,
        thread_key: str,
        actor: str,
        idempotency_key: str,
        occurred_at: str,
        payload: Optional[dict[str, Any]] = None,
        raw_payload: Any = None,
        event_id: Optional[str] = None,
        received_at: Optional[str] = None,
    ) -> "EventEnvelope":
        """Build, canonicalize timestamps, and strictly validate a new ``EventEnvelope``."""
        norm_occurred = normalize_utc_timestamp(occurred_at, field_name="occurred_at")
        norm_received = (
            now_utc_iso()
            if received_at is None
            else normalize_utc_timestamp(received_at, field_name="received_at")
        )
        envelope = cls(
            event_id=generate_event_id() if event_id is None else event_id,
            source=source.strip().lower() if isinstance(source, str) else source,
            event_type=event_type.strip().lower() if isinstance(event_type, str) else event_type,
            thread_key=thread_key.strip() if isinstance(thread_key, str) else thread_key,
            actor=actor.strip() if isinstance(actor, str) else actor,
            idempotency_key=(
                idempotency_key.strip() if isinstance(idempotency_key, str) else idempotency_key
            ),
            occurred_at=norm_occurred,
            received_at=norm_received,
            payload={} if payload is None else payload,
            raw_payload=raw_payload,
        )
        errors = envelope.validate()
        if errors:
            raise ValueError("; ".join(errors))
        return envelope

    def to_dict(self, *, include_raw: bool = True) -> dict[str, Any]:
        """Serialize envelope to a JSON-safe dictionary."""
        data: dict[str, Any] = {
            "event_id": self.event_id,
            "source": self.source,
            "event_type": self.event_type,
            "thread_key": self.thread_key,
            "actor": self.actor,
            "idempotency_key": self.idempotency_key,
            "occurred_at": self.occurred_at,
            "received_at": self.received_at,
            "payload": self.payload,
        }
        if include_raw:
            data["raw_payload"] = self.raw_payload
        return data

    def to_json(self, *, include_raw: bool = True) -> str:
        """Serialize envelope to a JSON string."""
        return json.dumps(self.to_dict(include_raw=include_raw), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Any) -> "EventEnvelope":
        """Deserialize and validate an ``EventEnvelope`` from a dictionary."""
        if not isinstance(data, dict):
            raise ValueError("EventEnvelope data must be a dict")
        missing = [k for k in _REQUIRED_KEYS if k not in data]
        if missing:
            raise ValueError(f"Missing required EventEnvelope field(s): {', '.join(missing)}")
        occurred_at = normalize_utc_timestamp(data["occurred_at"], field_name="occurred_at")
        received_at = normalize_utc_timestamp(data["received_at"], field_name="received_at")
        envelope = cls(
            event_id=data["event_id"],
            source=data["source"],
            event_type=data["event_type"],
            thread_key=data["thread_key"],
            actor=data["actor"],
            idempotency_key=data["idempotency_key"],
            occurred_at=occurred_at,
            received_at=received_at,
            payload=data["payload"],
            raw_payload=data.get("raw_payload"),
        )
        errors = envelope.validate()
        if errors:
            raise ValueError("; ".join(errors))
        return envelope

    @classmethod
    def from_json(cls, text: str) -> "EventEnvelope":
        """Deserialize and validate an ``EventEnvelope`` from a JSON string."""
        try:
            data = json.loads(text)
        except (TypeError, json.JSONDecodeError) as exc:
            raise ValueError(f"Invalid EventEnvelope JSON: {exc}") from exc
        return cls.from_dict(data)
