"""Built-in minimal example Pull plugin: incremental local JSONL file poller (#350).

Reads appended newline-delimited JSON objects from a local file using an opaque
byte-offset cursor (``offset:<int>``). Zero external services required, making it
ideal as a reference Python ``zima.polling_sources`` plugin and for local/CI tests.
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.exceptions import SourcePollError, SourceProtocolError
from zima.sources.polling import PollBatch, PollingSource

_OFFSET_PREFIX = "offset:"


def parse_offset_cursor(cursor: Optional[str]) -> int:
    """Parse ``offset:<non-negative-int>`` cursor into a byte offset (0 when None)."""
    if cursor is None or not cursor.strip():
        return 0
    cleaned = cursor.strip()
    if not cleaned.startswith(_OFFSET_PREFIX):
        raise SourcePollError(f"Invalid file-jsonl cursor {cursor!r} (expected 'offset:<int>')")
    raw_num = cleaned[len(_OFFSET_PREFIX) :]
    if not raw_num.isascii() or not raw_num.isdigit():
        raise SourcePollError(f"Invalid file-jsonl cursor offset {cursor!r}")
    return int(raw_num)


def format_offset_cursor(offset: int) -> str:
    """Format a non-negative byte offset into canonical ``offset:<int>`` cursor."""
    return f"{_OFFSET_PREFIX}{max(0, int(offset))}"


class FileJsonlPollingSource(PollingSource):
    """Built-in ``file-jsonl`` Pull plugin reading incremental JSONL records."""

    @property
    def name(self) -> str:
        return "file-jsonl"

    def poll(
        self,
        cursor: Optional[str],
        config: Mapping[str, Any],
        *,
        max_events: int = 200,
        stop_event: Optional[threading.Event] = None,
    ) -> PollBatch:
        raw_path = config.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise SourcePollError("file-jsonl plugin requires non-empty config.path")

        source_name = (
            str(config.get("_source_name") or config.get("source_name") or self.name)
            .strip()
            .lower()
        )
        default_event_type = (
            str(config.get("default_event_type") or "record.created").strip().lower()
        )
        default_actor = str(config.get("default_actor") or source_name).strip()
        default_thread_key = str(
            config.get("default_thread_key") or f"{source_name}:default"
        ).strip()
        fail_if_missing = bool(config.get("fail_if_missing", False))

        file_path = Path(raw_path).expanduser()
        offset = parse_offset_cursor(cursor)

        if not file_path.exists():
            if fail_if_missing:
                raise SourcePollError(f"file-jsonl path does not exist: {file_path}")
            return PollBatch(events=[], next_cursor=cursor, cursor_provided=False, has_more=False)
        if not file_path.is_file():
            raise SourcePollError(f"file-jsonl path is not a regular file: {file_path}")

        try:
            file_size = file_path.stat().st_size
        except OSError as exc:
            raise SourcePollError(f"Failed to stat file-jsonl path '{file_path}': {exc}") from exc

        # Handle file truncation / log rotation gracefully by rewinding to byte 0.
        if file_size < offset:
            offset = 0

        events: list[EventEnvelope] = []
        new_offset = offset
        has_more = False

        try:
            with file_path.open("rb") as fh:
                fh.seek(offset)
                while len(events) < max_events:
                    if stop_event is not None and stop_event.is_set():
                        break
                    line_start = fh.tell()
                    raw_line = fh.readline()
                    if not raw_line:
                        break
                    line_end = fh.tell()

                    stripped = raw_line.strip()
                    if not stripped:
                        new_offset = line_end
                        continue

                    try:
                        decoded = stripped.decode("utf-8")
                        record = json.loads(decoded)
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        # Avoid torn reads if the writer has not flushed the trailing newline yet.
                        if not raw_line.endswith(b"\n"):
                            break
                        raise SourceProtocolError(
                            f"file-jsonl invalid JSON at byte offset {line_start}: {exc}"
                        ) from exc

                    if not isinstance(record, dict):
                        raise SourceProtocolError(
                            f"file-jsonl record at byte offset {line_start} must be a JSON object"
                        )

                    event_type = str(record.get("event_type") or default_event_type).strip().lower()
                    thread_key = str(record.get("thread_key") or default_thread_key).strip()
                    actor = str(record.get("actor") or default_actor).strip()

                    raw_idem = record.get("idempotency_key")
                    if isinstance(raw_idem, str) and raw_idem.strip():
                        idempotency_key = raw_idem.strip()
                    else:
                        digest = hashlib.sha256(stripped).hexdigest()[:16]
                        idempotency_key = f"{source_name}:offset:{line_start}:{digest}"

                    occurred_at = record.get("occurred_at")
                    if not isinstance(occurred_at, str) or not occurred_at.strip():
                        occurred_at = now_utc_iso()

                    payload = record.get("payload")
                    if payload is None:
                        payload = {
                            k: v
                            for k, v in record.items()
                            if k
                            not in {
                                "event_id",
                                "source",
                                "event_type",
                                "thread_key",
                                "actor",
                                "idempotency_key",
                                "occurred_at",
                                "received_at",
                                "raw_payload",
                            }
                        }
                    elif not isinstance(payload, dict):
                        raise SourceProtocolError(
                            f"file-jsonl record at byte offset {line_start}: 'payload' must be an object"
                        )

                    try:
                        envelope = EventEnvelope.create(
                            source=source_name,
                            event_type=event_type,
                            thread_key=thread_key,
                            actor=actor,
                            idempotency_key=idempotency_key,
                            occurred_at=occurred_at,
                            payload=payload,
                            raw_payload=record.get("raw_payload", record),
                            event_id=record.get("event_id"),
                            received_at=record.get("received_at"),
                        )
                    except ValueError as exc:
                        raise SourceProtocolError(
                            f"file-jsonl record at byte offset {line_start} invalid: {exc}"
                        ) from exc

                    events.append(envelope)
                    new_offset = line_end

                if len(events) >= max_events and fh.tell() < file_size:
                    has_more = True
        except OSError as exc:
            raise SourcePollError(f"Failed to read file-jsonl path '{file_path}': {exc}") from exc

        next_cursor = format_offset_cursor(new_offset)
        return PollBatch(
            events=events,
            next_cursor=next_cursor,
            cursor_provided=True,
            has_more=has_more,
        )
