"""Standardized, source-agnostic EventEnvelope semantic projection contract (#351).

Follows a CloudEvents-inspired extension model:
- Top-level ``EventEnvelope`` routing/idempotency headers remain 100% unchanged.
- Standard semantic projection fields live optionally under ``payload["semantic"]``
  (preferred) or as matching top-level keys in ``payload`` for seamless compatibility.
- Pure-function extractors and strict offline validators live here with zero IO so
  ``tickets``, ``projection``, ``webhook``, ``observe``, and CLI commands can share
  one authoritative contract.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Optional
from urllib.parse import urlparse

from zima.events.envelope import EventEnvelope

SEMANTIC_SCHEMA_VERSION: str = "zima.semantic/v1"

MAX_TITLE_LEN: int = 512
MAX_SUMMARY_LEN: int = 2_048
MAX_BODY_MARKDOWN_BYTES: int = 65_536
MAX_STATUS_LEN: int = 64
MAX_PRIORITY_LEN: int = 64
MAX_LABEL_LEN: int = 64
MAX_LABELS_COUNT: int = 50
MAX_URL_LEN: int = 2_048
MAX_ATTACHMENTS_COUNT: int = 20
MAX_ATTACHMENT_NAME_LEN: int = 256
MAX_MIME_LEN: int = 128
MAX_CORRELATION_KEYS_COUNT: int = 20
MAX_CORRELATION_KEY_LEN: int = 225

SEMANTIC_FIELD_NAMES: frozenset[str] = frozenset(
    {
        "schema",
        "title",
        "summary",
        "body_markdown",
        "status",
        "priority",
        "labels",
        "url",
        "attachments",
        "correlation_keys",
    }
)

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_CORRELATION_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._-]{0,31}:[^\s\x00-\x1f\x7f]{1,192}$")
_SAFE_URL_SCHEMES: frozenset[str] = frozenset({"http", "https"})


def is_safe_http_url(value: Any) -> bool:
    """Return True iff ``value`` is a well-formed ``http://`` or ``https://`` URL."""
    if not isinstance(value, str):
        return False
    if _CONTROL_CHARS_RE.search(value):
        return False
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_URL_LEN or any(ch.isspace() for ch in cleaned):
        return False
    try:
        parsed = urlparse(cleaned)
    except ValueError:
        return False
    if parsed.scheme.lower() not in _SAFE_URL_SCHEMES:
        return False
    if not parsed.netloc or not parsed.hostname:
        return False
    return True


def normalize_correlation_key(value: Any) -> str:
    """Validate and canonicalize a cross-channel correlation key (``<namespace>:<id>``).

    Lowercases the namespace prefix (e.g. ``JIRA:OPS-123`` -> ``jira:OPS-123``) while
    preserving the external identifier's case. Rejects whitespace, control chars,
    missing namespaces, and oversized values fail-closed.
    """
    if not isinstance(value, str):
        raise ValueError(f"correlation_key must be a string (got {type(value).__name__})")
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError("correlation_key must not contain control characters")
    cleaned = value.strip()
    if not cleaned:
        raise ValueError("correlation_key cannot be empty")
    if len(cleaned) > MAX_CORRELATION_KEY_LEN or not _CORRELATION_KEY_RE.match(cleaned):
        raise ValueError(
            f"Invalid correlation_key {value!r}: expected '<namespace>:<identifier>' "
            "(alphanumeric namespace, no whitespace or control characters)"
        )
    ns, ident = cleaned.split(":", 1)
    return f"{ns.lower()}:{ident}"


@dataclass(frozen=True)
class AttachmentMeta:
    """Read-only metadata descriptor for an external attachment referenced by an event."""

    name: str
    mime_type: Optional[str] = None
    size_bytes: Optional[int] = None
    url: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"name": self.name}
        if self.mime_type is not None:
            out["mime_type"] = self.mime_type
        if self.size_bytes is not None:
            out["size_bytes"] = self.size_bytes
        if self.url is not None:
            out["url"] = self.url
        return out


@dataclass(frozen=True)
class SemanticFields:
    """Extracted canonical semantic projection fields for an ``EventEnvelope``."""

    schema: str = SEMANTIC_SCHEMA_VERSION
    title: Optional[str] = None
    summary: Optional[str] = None
    body_markdown: Optional[str] = None
    status: Optional[str] = None
    priority: Optional[str] = None
    labels: tuple[str, ...] = ()
    url: Optional[str] = None
    attachments: tuple[AttachmentMeta, ...] = ()
    correlation_keys: tuple[str, ...] = ()
    from_semantic_block: bool = False

    @property
    def has_content(self) -> bool:
        """Return True when at least one standard semantic field is populated."""
        return any(
            (
                self.title is not None,
                self.summary is not None,
                self.body_markdown is not None,
                self.status is not None,
                self.priority is not None,
                bool(self.labels),
                self.url is not None,
                bool(self.attachments),
                bool(self.correlation_keys),
            )
        )

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"schema": self.schema}
        if self.title is not None:
            data["title"] = self.title
        if self.summary is not None:
            data["summary"] = self.summary
        if self.body_markdown is not None:
            data["body_markdown"] = self.body_markdown
        if self.status is not None:
            data["status"] = self.status
        if self.priority is not None:
            data["priority"] = self.priority
        if self.labels:
            data["labels"] = list(self.labels)
        if self.url is not None:
            data["url"] = self.url
        if self.attachments:
            data["attachments"] = [a.to_dict() for a in self.attachments]
        if self.correlation_keys:
            data["correlation_keys"] = list(self.correlation_keys)
        return data


@dataclass(frozen=True)
class SemanticValidationReport:
    """Structured outcome of offline ``EventEnvelope`` + semantic contract validation."""

    valid: bool
    schema_version: str = SEMANTIC_SCHEMA_VERSION
    has_semantic_fields: bool = False
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    envelope: Optional[EventEnvelope] = None
    semantic: Optional[SemanticFields] = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "schema_version": self.schema_version,
            "has_semantic_fields": self.has_semantic_fields,
            "errors": list(self.errors),
            "warnings": list(self.warnings),
            "event_id": self.envelope.event_id if self.envelope is not None else None,
            "source": self.envelope.source if self.envelope is not None else None,
            "thread_key": self.envelope.thread_key if self.envelope is not None else None,
            "semantic": (
                self.semantic.to_dict()
                if self.semantic is not None and self.semantic.has_content
                else None
            ),
        }


def _clean_single_line(value: Any, *, max_len: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    cleaned = re.sub(r"[\x00-\x1f\x7f]+", " ", value).strip()
    if not cleaned:
        return None
    return cleaned[:max_len]


def _clean_multiline(value: Any, *, max_bytes: int) -> Optional[str]:
    if not isinstance(value, str):
        return None
    # Strip NUL / non-printable control chars while preserving \n and \t.
    cleaned = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", value).strip()
    if not cleaned:
        return None
    raw = cleaned.encode("utf-8")
    if len(raw) <= max_bytes:
        return cleaned
    return raw[:max_bytes].decode("utf-8", errors="ignore")


def _extract_attachments_lenient(raw: Any) -> tuple[AttachmentMeta, ...]:
    if not isinstance(raw, list):
        return ()
    items: list[AttachmentMeta] = []
    for entry in raw:
        if len(items) >= MAX_ATTACHMENTS_COUNT:
            break
        if not isinstance(entry, dict):
            continue
        name = _clean_single_line(entry.get("name"), max_len=MAX_ATTACHMENT_NAME_LEN)
        if not name:
            continue
        mime = _clean_single_line(entry.get("mime_type"), max_len=MAX_MIME_LEN)
        raw_size = entry.get("size_bytes")
        size_bytes: Optional[int] = (
            int(raw_size)
            if not isinstance(raw_size, bool) and isinstance(raw_size, int) and raw_size >= 0
            else None
        )
        raw_url = entry.get("url")
        safe_url = raw_url.strip() if is_safe_http_url(raw_url) else None
        items.append(AttachmentMeta(name=name, mime_type=mime, size_bytes=size_bytes, url=safe_url))
    return tuple(items)


def _extract_correlation_keys_lenient(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, list):
        return ()
    keys: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if len(keys) >= MAX_CORRELATION_KEYS_COUNT:
            break
        try:
            norm = normalize_correlation_key(item)
        except ValueError:
            continue
        if norm not in seen:
            seen.add(norm)
            keys.append(norm)
    return tuple(keys)


def extract_semantic_fields(source: EventEnvelope | Mapping[str, Any]) -> SemanticFields:
    """Leniently extract canonical semantic fields from an ``EventEnvelope`` or ``payload`` dict.

    Prefers ``payload["semantic"]`` when it is a dict; otherwise checks matching
    standard field names at the top level of ``payload``. Never raises on malformed
    values so read-only projection always degrades gracefully.
    """
    payload = source.payload if isinstance(source, EventEnvelope) else source
    if not isinstance(payload, Mapping):
        return SemanticFields()

    raw_block = payload.get("semantic")
    if isinstance(raw_block, Mapping):
        container: Mapping[str, Any] = raw_block
        from_block = True
    else:
        container = payload
        from_block = False

    raw_schema = _clean_single_line(container.get("schema"), max_len=64)
    schema = raw_schema or SEMANTIC_SCHEMA_VERSION

    title = _clean_single_line(container.get("title"), max_len=MAX_TITLE_LEN)
    summary = _clean_multiline(container.get("summary"), max_bytes=MAX_SUMMARY_LEN * 4)
    if summary is not None and len(summary) > MAX_SUMMARY_LEN:
        summary = summary[:MAX_SUMMARY_LEN]
    body_markdown = _clean_multiline(
        container.get("body_markdown"), max_bytes=MAX_BODY_MARKDOWN_BYTES
    )
    status = _clean_single_line(container.get("status"), max_len=MAX_STATUS_LEN)
    priority = _clean_single_line(container.get("priority"), max_len=MAX_PRIORITY_LEN)

    labels_list: list[str] = []
    seen_labels: set[str] = set()
    raw_labels = container.get("labels")
    if isinstance(raw_labels, list):
        for lbl in raw_labels:
            if len(labels_list) >= MAX_LABELS_COUNT:
                break
            cleaned_lbl = _clean_single_line(lbl, max_len=MAX_LABEL_LEN)
            if cleaned_lbl and cleaned_lbl not in seen_labels:
                seen_labels.add(cleaned_lbl)
                labels_list.append(cleaned_lbl)

    raw_url = container.get("url")
    safe_url = raw_url.strip() if is_safe_http_url(raw_url) else None

    attachments = _extract_attachments_lenient(container.get("attachments"))
    correlation_keys = _extract_correlation_keys_lenient(container.get("correlation_keys"))

    return SemanticFields(
        schema=schema,
        title=title,
        summary=summary,
        body_markdown=body_markdown,
        status=status,
        priority=priority,
        labels=tuple(labels_list),
        url=safe_url,
        attachments=attachments,
        correlation_keys=correlation_keys,
        from_semantic_block=from_block,
    )


def validate_semantic_envelope(data: Any) -> SemanticValidationReport:
    """Strictly validate an ``EventEnvelope`` dict and its optional semantic contract fields.

    Used by offline contract-check tooling (``zima events validate-contract``) so
    third-party Push/Pull plugin authors can verify both envelope invariants and
    projection semantics before connecting to a live gateway.
    """
    errors: list[str] = []
    warnings: list[str] = []

    if not isinstance(data, dict):
        return SemanticValidationReport(
            valid=False,
            errors=("Input must be a JSON object matching EventEnvelope",),
        )

    envelope: Optional[EventEnvelope] = None
    try:
        # Support both full EventEnvelope (with event_id/received_at) and
        # pre-ingestion plugin event drafts (auto-filling event_id/received_at).
        if "event_id" in data and "received_at" in data:
            envelope = EventEnvelope.from_dict(data)
        else:
            missing = [
                k
                for k in (
                    "source",
                    "event_type",
                    "thread_key",
                    "actor",
                    "idempotency_key",
                    "occurred_at",
                )
                if k not in data
            ]
            if missing:
                raise ValueError(f"Missing required EventEnvelope field(s): {', '.join(missing)}")
            payload_raw = data.get("payload", {})
            if not isinstance(payload_raw, dict):
                raise ValueError("payload must be a JSON object (dict)")
            envelope = EventEnvelope.create(
                source=data["source"],
                event_type=data["event_type"],
                thread_key=data["thread_key"],
                actor=data["actor"],
                idempotency_key=data["idempotency_key"],
                occurred_at=data["occurred_at"],
                payload=payload_raw,
                raw_payload=data.get("raw_payload"),
                event_id=data.get("event_id"),
                received_at=data.get("received_at"),
            )
    except ValueError as exc:
        errors.append(str(exc))

    payload = data.get("payload")
    if not isinstance(payload, dict):
        return SemanticValidationReport(
            valid=False,
            errors=tuple(errors or ["payload must be a JSON object (dict)"]),
        )

    raw_sem = payload.get("semantic")
    if "semantic" in payload and not isinstance(raw_sem, dict):
        errors.append("payload.semantic must be a JSON object when provided")
        return SemanticValidationReport(valid=False, errors=tuple(errors), envelope=envelope)

    if isinstance(raw_sem, dict):
        container = raw_sem
        prefix = "payload.semantic"
        unknown_keys = sorted(k for k in container if k not in SEMANTIC_FIELD_NAMES)
        if unknown_keys:
            warnings.append(f"{prefix} contains non-standard key(s): {', '.join(unknown_keys)}")
        if "schema" in container:
            if (
                not isinstance(container["schema"], str)
                or container["schema"].strip() != SEMANTIC_SCHEMA_VERSION
            ):
                errors.append(
                    f"{prefix}.schema must be {SEMANTIC_SCHEMA_VERSION!r} "
                    f"(got {container['schema']!r})"
                )
    else:
        container = payload
        prefix = "payload"

    for field_name, max_len in (
        ("title", MAX_TITLE_LEN),
        ("status", MAX_STATUS_LEN),
        ("priority", MAX_PRIORITY_LEN),
    ):
        if field_name in container and container[field_name] is not None:
            val = container[field_name]
            if not isinstance(val, str) or not val.strip():
                errors.append(f"{prefix}.{field_name} must be a non-empty string")
            elif _CONTROL_CHARS_RE.search(val):
                errors.append(f"{prefix}.{field_name} must not contain control characters")
            elif len(val.strip()) > max_len:
                errors.append(f"{prefix}.{field_name} exceeds maximum length ({max_len})")

    if "summary" in container and container["summary"] is not None:
        val = container["summary"]
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{prefix}.summary must be a non-empty string")
        elif len(val.strip()) > MAX_SUMMARY_LEN:
            errors.append(f"{prefix}.summary exceeds maximum length ({MAX_SUMMARY_LEN})")

    if "body_markdown" in container and container["body_markdown"] is not None:
        val = container["body_markdown"]
        if not isinstance(val, str):
            errors.append(f"{prefix}.body_markdown must be a string")
        elif len(val.encode("utf-8")) > MAX_BODY_MARKDOWN_BYTES:
            errors.append(
                f"{prefix}.body_markdown exceeds maximum size ({MAX_BODY_MARKDOWN_BYTES} bytes)"
            )

    if "url" in container and container["url"] is not None:
        if not is_safe_http_url(container["url"]):
            errors.append(
                f"{prefix}.url must be a valid http:// or https:// URL (got {container['url']!r})"
            )

    if "labels" in container and container["labels"] is not None:
        raw_labels = container["labels"]
        if not isinstance(raw_labels, list):
            errors.append(f"{prefix}.labels must be a list of strings")
        else:
            if len(raw_labels) > MAX_LABELS_COUNT:
                errors.append(f"{prefix}.labels exceeds maximum count ({MAX_LABELS_COUNT})")
            for idx, lbl in enumerate(raw_labels):
                if not isinstance(lbl, str) or not lbl.strip():
                    errors.append(f"{prefix}.labels[{idx}] must be a non-empty string")
                elif _CONTROL_CHARS_RE.search(lbl) or len(lbl.strip()) > MAX_LABEL_LEN:
                    errors.append(
                        f"{prefix}.labels[{idx}] is invalid or exceeds {MAX_LABEL_LEN} chars"
                    )

    if "attachments" in container and container["attachments"] is not None:
        raw_att = container["attachments"]
        if not isinstance(raw_att, list):
            errors.append(f"{prefix}.attachments must be a list of attachment objects")
        else:
            if len(raw_att) > MAX_ATTACHMENTS_COUNT:
                errors.append(
                    f"{prefix}.attachments exceeds maximum count ({MAX_ATTACHMENTS_COUNT})"
                )
            for idx, att in enumerate(raw_att):
                if not isinstance(att, dict):
                    errors.append(f"{prefix}.attachments[{idx}] must be a JSON object")
                    continue
                name = att.get("name")
                if not isinstance(name, str) or not name.strip() or _CONTROL_CHARS_RE.search(name):
                    errors.append(
                        f"{prefix}.attachments[{idx}].name must be a valid non-empty string"
                    )
                elif len(name.strip()) > MAX_ATTACHMENT_NAME_LEN:
                    errors.append(
                        f"{prefix}.attachments[{idx}].name exceeds {MAX_ATTACHMENT_NAME_LEN} chars"
                    )
                if "mime_type" in att and att["mime_type"] is not None:
                    mt = att["mime_type"]
                    if not isinstance(mt, str) or not mt.strip() or len(mt.strip()) > MAX_MIME_LEN:
                        errors.append(
                            f"{prefix}.attachments[{idx}].mime_type must be a valid string"
                        )
                if "size_bytes" in att and att["size_bytes"] is not None:
                    sb = att["size_bytes"]
                    if isinstance(sb, bool) or not isinstance(sb, int) or sb < 0:
                        errors.append(
                            f"{prefix}.attachments[{idx}].size_bytes must be a non-negative integer"
                        )
                if "url" in att and att["url"] is not None and not is_safe_http_url(att["url"]):
                    errors.append(
                        f"{prefix}.attachments[{idx}].url must be a valid http:// or https:// URL"
                    )

    if "correlation_keys" in container and container["correlation_keys"] is not None:
        raw_keys = container["correlation_keys"]
        if not isinstance(raw_keys, list):
            errors.append(f"{prefix}.correlation_keys must be a list of strings")
        else:
            if len(raw_keys) > MAX_CORRELATION_KEYS_COUNT:
                errors.append(
                    f"{prefix}.correlation_keys exceeds maximum count ({MAX_CORRELATION_KEYS_COUNT})"
                )
            for idx, key in enumerate(raw_keys):
                try:
                    normalize_correlation_key(key)
                except ValueError as exc:
                    errors.append(f"{prefix}.correlation_keys[{idx}]: {exc}")

    semantic = extract_semantic_fields(envelope if envelope is not None else payload)
    if not semantic.has_content:
        warnings.append(
            "Event carries no standard semantic fields; ThreadProjector will fall back to raw JSON rendering."
        )

    return SemanticValidationReport(
        valid=len(errors) == 0,
        schema_version=SEMANTIC_SCHEMA_VERSION,
        has_semantic_fields=semantic.has_content,
        errors=tuple(errors),
        warnings=tuple(warnings),
        envelope=envelope,
        semantic=semantic,
    )


def get_semantic_json_schema() -> dict[str, Any]:
    """Return the authoritative JSON Schema (Draft 2020-12) for ``zima.semantic/v1``."""
    attachment_schema: dict[str, Any] = {
        "type": "object",
        "required": ["name"],
        "additionalProperties": False,
        "properties": {
            "name": {"type": "string", "minLength": 1, "maxLength": MAX_ATTACHMENT_NAME_LEN},
            "mime_type": {"type": ["string", "null"], "maxLength": MAX_MIME_LEN},
            "size_bytes": {"type": ["integer", "null"], "minimum": 0},
            "url": {
                "type": ["string", "null"],
                "format": "uri",
                "pattern": "^https?://",
                "maxLength": MAX_URL_LEN,
            },
        },
    }
    semantic_properties: dict[str, Any] = {
        "schema": {"type": "string", "const": SEMANTIC_SCHEMA_VERSION},
        "title": {"type": ["string", "null"], "minLength": 1, "maxLength": MAX_TITLE_LEN},
        "summary": {"type": ["string", "null"], "minLength": 1, "maxLength": MAX_SUMMARY_LEN},
        "body_markdown": {"type": ["string", "null"]},
        "status": {"type": ["string", "null"], "minLength": 1, "maxLength": MAX_STATUS_LEN},
        "priority": {"type": ["string", "null"], "minLength": 1, "maxLength": MAX_PRIORITY_LEN},
        "labels": {
            "type": "array",
            "maxItems": MAX_LABELS_COUNT,
            "items": {"type": "string", "minLength": 1, "maxLength": MAX_LABEL_LEN},
        },
        "url": {
            "type": ["string", "null"],
            "format": "uri",
            "pattern": "^https?://",
            "maxLength": MAX_URL_LEN,
        },
        "attachments": {
            "type": "array",
            "maxItems": MAX_ATTACHMENTS_COUNT,
            "items": attachment_schema,
        },
        "correlation_keys": {
            "type": "array",
            "maxItems": MAX_CORRELATION_KEYS_COUNT,
            "items": {
                "type": "string",
                "pattern": _CORRELATION_KEY_RE.pattern,
                "maxLength": MAX_CORRELATION_KEY_LEN,
            },
        },
    }
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": "https://zima.io/schemas/event-envelope-semantic-v1.json",
        "title": "Zima EventEnvelope with Standardized Semantic Projection Contract (v1)",
        "type": "object",
        "required": [
            "source",
            "event_type",
            "thread_key",
            "actor",
            "idempotency_key",
            "occurred_at",
            "payload",
        ],
        "properties": {
            "event_id": {"type": "string", "minLength": 1, "maxLength": 128},
            "source": {"type": "string", "pattern": "^[a-z][a-z0-9._-]{0,63}$"},
            "event_type": {"type": "string", "pattern": "^[a-z0-9][a-z0-9._:-]{0,127}$"},
            "thread_key": {"type": "string", "minLength": 1, "maxLength": 256},
            "actor": {"type": "string", "minLength": 1, "maxLength": 128},
            "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 256},
            "occurred_at": {"type": "string", "format": "date-time"},
            "received_at": {"type": "string", "format": "date-time"},
            "payload": {
                "type": "object",
                "properties": {
                    "semantic": {
                        "type": "object",
                        "properties": semantic_properties,
                        "additionalProperties": False,
                    },
                    **semantic_properties,
                },
                "additionalProperties": True,
            },
            "raw_payload": {},
        },
    }


def format_schema_json() -> str:
    """Serialize the canonical semantic JSON Schema as pretty-printed UTF-8 JSON."""
    return json.dumps(get_semantic_json_schema(), indent=2, ensure_ascii=False) + "\n"
