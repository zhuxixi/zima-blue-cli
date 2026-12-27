"""Unit tests for built-in file-jsonl PollingSource plugin and PollingSourceRegistry (#350)."""

from __future__ import annotations

import json

import pytest

from zima.sources.exceptions import SourceNotFoundError, SourcePollError, SourceProtocolError
from zima.sources.file_jsonl import FileJsonlPollingSource, parse_offset_cursor
from zima.sources.registry import (
    PollingSourceRegistry,
    get_default_polling_registry,
    reset_polling_registry,
)


class TestPollingSourceRegistry:
    def test_discovers_builtin_file_jsonl_plugin(self):
        reset_polling_registry()
        reg = get_default_polling_registry()
        assert "file-jsonl" in reg.list()
        plugin = reg.get("file-jsonl")
        assert isinstance(plugin, FileJsonlPollingSource)

        with pytest.raises(SourceNotFoundError):
            reg.get("no-such-plugin")

        fresh = PollingSourceRegistry()
        assert "file-jsonl" in fresh.list()


class TestFileJsonlPollingSource:
    def test_incremental_read_has_more_and_truncation_rewind(self, tmp_path):
        feed = tmp_path / "tickets.jsonl"
        src = FileJsonlPollingSource()
        cfg = {"path": str(feed), "_source_name": "local-tickets"}

        # Missing file returns empty batch and does not advance cursor
        empty = src.poll(None, cfg, max_events=10)
        assert empty.events == []
        assert empty.cursor_provided is False

        with pytest.raises(SourcePollError, match="does not exist"):
            src.poll(None, {**cfg, "fail_if_missing": True}, max_events=10)

        # Write 3 records and fetch max_events=2 -> has_more=True
        records = [
            {
                "event_type": "ticket.created",
                "thread_key": f"ticket:T-{i}",
                "actor": "alice",
                "idempotency_key": f"local-tickets:T-{i}",
                "payload": {"id": i},
            }
            for i in (1, 2, 3)
        ]
        feed.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

        b1 = src.poll(None, cfg, max_events=2)
        assert len(b1.events) == 2
        assert b1.has_more is True
        assert b1.cursor_provided is True
        assert parse_offset_cursor(b1.next_cursor) > 0

        b2 = src.poll(b1.next_cursor, cfg, max_events=2)
        assert len(b2.events) == 1
        assert b2.events[0].idempotency_key == "local-tickets:T-3"
        assert b2.has_more is False

        # Re-poll at EOF returns 0 events
        b3 = src.poll(b2.next_cursor, cfg, max_events=2)
        assert b3.events == []
        assert b3.next_cursor == b2.next_cursor

        # Truncating/rotating file rewinds to offset 0
        feed.write_text(
            json.dumps(
                {
                    "event_type": "ticket.created",
                    "thread_key": "ticket:T-99",
                    "actor": "bob",
                    "idempotency_key": "local-tickets:T-99",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        b4 = src.poll(b3.next_cursor, cfg, max_events=5)
        assert len(b4.events) == 1
        assert b4.events[0].idempotency_key == "local-tickets:T-99"

    def test_partial_unterminated_line_waits_while_bad_complete_line_fails(self, tmp_path):
        feed = tmp_path / "stream.jsonl"
        src = FileJsonlPollingSource()
        cfg = {"path": str(feed), "_source_name": "stream-src"}

        # Half-written line without newline: wait without advancing past it
        feed.write_text('{"event_type": "incomplete', encoding="utf-8")
        b_wait = src.poll(None, cfg, max_events=10)
        assert b_wait.events == []
        assert b_wait.next_cursor == "offset:0"

        # Complete line with invalid JSON: fail-closed
        feed.write_text('{"event_type": broken}\n', encoding="utf-8")
        with pytest.raises(SourceProtocolError, match="invalid JSON"):
            src.poll(None, cfg, max_events=10)
