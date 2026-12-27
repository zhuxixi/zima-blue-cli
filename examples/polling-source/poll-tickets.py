#!/usr/bin/env python3
"""Minimal cross-language CLI/stdio JSONL v1 Pull plugin example (zero Zima imports).

Reads a single-line JSON request from stdin:
    {"protocol_version": 1, "source": "...", "cursor": "...", "config": {"feed_file": "..."}, "max_events": 200}

Reads JSON objects from ``config.feed_file`` (a JSON array of ticket items with integer ``id``),
emits ``type="event"`` frames for items with ``id > cursor``, and finishes with one ``type="cursor"``
frame so Zima advances the persisted checkpoint atomically after ledger ingestion.
"""

import json
import sys
from pathlib import Path


def main() -> int:
    req = json.loads(sys.stdin.read() or "{}")
    source = str(req.get("source") or "ticket-feed")
    raw_cursor = req.get("cursor")
    config = req.get("config") or {}
    max_events = int(req.get("max_events") or 200)

    feed_path = Path(str(config.get("feed_file") or "")).expanduser()
    if not feed_path.is_file():
        # Feed not yet created: emit no events and preserve cursor.
        return 0

    last_seen_id = int(raw_cursor) if raw_cursor is not None else 0
    items = json.loads(feed_path.read_text(encoding="utf-8"))
    pending = [item for item in items if int(item["id"]) > last_seen_id]
    pending.sort(key=lambda x: int(x["id"]))

    batch = pending[:max_events]
    has_more = len(pending) > len(batch)
    next_cursor = raw_cursor

    for item in batch:
        item_id = int(item["id"])
        frame = {
            "type": "event",
            "event": {
                "source": source,
                "event_type": item.get("event_type", "ticket.created"),
                "thread_key": f"ticket:{item.get('key', item_id)}",
                "actor": item.get("actor", "ops-bot"),
                "idempotency_key": f"{source}:item:{item_id}",
                "occurred_at": item.get("occurred_at", "2026-12-27T00:00:00Z"),
                "payload": {
                    "ticket_key": str(item.get("key", item_id)),
                    "title": str(item.get("title", "")),
                    "severity": str(item.get("severity", "normal")),
                },
                "raw_payload": item,
            },
        }
        sys.stdout.write(json.dumps(frame, ensure_ascii=False) + "\n")
        next_cursor = str(item_id)

    if batch:
        cursor_frame = {
            "type": "cursor",
            "cursor": next_cursor,
            "has_more": has_more,
        }
        sys.stdout.write(json.dumps(cursor_frame, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
