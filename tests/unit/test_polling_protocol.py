"""Unit tests for PollingSource protocol, CLI/stdio JSONL codec, env scrubbing, and backoff (#350)."""

from __future__ import annotations

import json

import pytest

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.exceptions import SourceProtocolError
from zima.sources.polling import (
    POLL_PROTOCOL_VERSION,
    PollBatch,
    build_cli_poll_input,
    compute_backoff_seconds,
    parse_cli_poll_output,
    scrub_plugin_env,
    validate_cursor,
    validate_poll_batch,
)


class TestBackoffAndCursorValidation:
    def test_compute_backoff_exponential_and_capped(self):
        assert compute_backoff_seconds(0, base_seconds=5.0, max_seconds=300.0) == 0.0
        assert compute_backoff_seconds(-2, base_seconds=5.0, max_seconds=300.0) == 0.0
        assert compute_backoff_seconds(1, base_seconds=5.0, max_seconds=300.0) == 5.0
        assert compute_backoff_seconds(2, base_seconds=5.0, max_seconds=300.0) == 10.0
        assert compute_backoff_seconds(3, base_seconds=5.0, max_seconds=300.0) == 20.0
        assert compute_backoff_seconds(10, base_seconds=5.0, max_seconds=300.0) == 300.0
        assert compute_backoff_seconds(100, base_seconds=5.0, max_seconds=300.0) == 300.0

    def test_validate_cursor_rejects_control_chars_and_oversized(self):
        assert validate_cursor(None) is None
        assert validate_cursor("offset:128") == "offset:128"
        with pytest.raises(SourceProtocolError, match="string or null"):
            validate_cursor(123)
        with pytest.raises(SourceProtocolError, match="control characters"):
            validate_cursor("cur\n123")
        with pytest.raises(SourceProtocolError, match="maximum length"):
            validate_cursor("a" * 5000)


class TestEnvScrubbingAndInputCodec:
    def test_scrub_plugin_env_removes_gateway_secrets_and_nested_context(self):
        base = {
            "PATH": "/usr/bin",
            "ZIMA_WEBHOOK_SECRET": "super-secret-value",
            "ZIMA_THREAD_CONTEXT_MD": "/tmp/thread.md",
            "ZIMA_MANDATE_ID": "mnd_123",
            "ZIMA_TICKET_ID": "tkt_456",
            "CUSTOM_TOKEN": "keep-me",
        }
        scrubbed = scrub_plugin_env(
            base,
            source_name="jira-ops",
            cursor="cur-9",
            max_events=50,
        )
        assert "ZIMA_WEBHOOK_SECRET" not in scrubbed
        assert "ZIMA_THREAD_CONTEXT_MD" not in scrubbed
        assert "ZIMA_MANDATE_ID" not in scrubbed
        assert "ZIMA_TICKET_ID" not in scrubbed
        assert scrubbed["CUSTOM_TOKEN"] == "keep-me"
        assert scrubbed["ZIMA_POLL_PROTOCOL_VERSION"] == str(POLL_PROTOCOL_VERSION)
        assert scrubbed["ZIMA_POLL_SOURCE"] == "jira-ops"
        assert scrubbed["ZIMA_POLL_CURSOR"] == "cur-9"
        assert scrubbed["ZIMA_POLL_MAX_EVENTS"] == "50"

        scrubbed_none = scrub_plugin_env(
            {"ZIMA_POLL_CURSOR": "stale"},
            source_name="jira-ops",
            cursor=None,
            max_events=10,
        )
        assert "ZIMA_POLL_CURSOR" not in scrubbed_none

    def test_build_cli_poll_input_single_line_json(self):
        raw = build_cli_poll_input(
            source_name="jira-ops",
            cursor="offset:10",
            config={"project": "OPS"},
            max_events=25,
        )
        assert raw.endswith(b"\n")
        assert raw.count(b"\n") == 1
        data = json.loads(raw.decode("utf-8"))
        assert data == {
            "protocol_version": 1,
            "source": "jira-ops",
            "cursor": "offset:10",
            "config": {"project": "OPS"},
            "max_events": 25,
        }


class TestCliPollOutputParser:
    def test_parse_valid_events_and_cursor_frame(self):
        lines = [
            "",
            json.dumps(
                {
                    "type": "event",
                    "event": {
                        "event_type": "ticket.created",
                        "thread_key": "jira:OPS-1",
                        "actor": "alice",
                        "idempotency_key": "jira-ops:1",
                        "occurred_at": "2026-12-27T08:00:00Z",
                        "payload": {"title": "Disk full"},
                    },
                }
            ),
            json.dumps({"type": "cursor", "cursor": "cur-2", "has_more": True}),
        ]
        batch = parse_cli_poll_output(
            ("\n".join(lines) + "\n").encode("utf-8"),
            source_name="jira-ops",
            previous_cursor="cur-1",
            max_events=10,
        )
        assert len(batch.events) == 1
        assert batch.events[0].source == "jira-ops"
        assert batch.events[0].payload == {"title": "Disk full"}
        assert batch.next_cursor == "cur-2"
        assert batch.cursor_provided is True
        assert batch.has_more is True

    def test_omitted_cursor_preserves_previous_and_explicit_null_resets(self):
        # Omitted cursor frame -> preserve previous
        batch_keep = parse_cli_poll_output(
            b"\n",
            source_name="jira-ops",
            previous_cursor="cur-9",
            max_events=10,
        )
        assert batch_keep.cursor_provided is False
        assert batch_keep.next_cursor == "cur-9"

        # Explicit null cursor frame -> reset to None
        batch_reset = parse_cli_poll_output(
            (json.dumps({"type": "cursor", "cursor": None}) + "\n").encode("utf-8"),
            source_name="jira-ops",
            previous_cursor="cur-9",
            max_events=10,
        )
        assert batch_reset.cursor_provided is True
        assert batch_reset.next_cursor is None

    def test_rejects_spoofed_source_name(self):
        line = json.dumps(
            {
                "type": "event",
                "event": {
                    "source": "github",
                    "event_type": "pull_request.labeled",
                    "thread_key": "github:pr:a/b#1",
                    "actor": "mallory",
                    "idempotency_key": "spoof:1",
                },
            }
        )
        with pytest.raises(SourceProtocolError, match="does not match configured source"):
            parse_cli_poll_output(
                (line + "\n").encode("utf-8"),
                source_name="jira-ops",
                previous_cursor=None,
                max_events=10,
            )

    def test_rejects_multiple_cursors_excess_events_and_bad_frames(self):
        two_cursors = "\n".join(
            [
                json.dumps({"type": "cursor", "cursor": "c1"}),
                json.dumps({"type": "cursor", "cursor": "c2"}),
            ]
        ).encode("utf-8")
        with pytest.raises(SourceProtocolError, match="multiple 'cursor' frames"):
            parse_cli_poll_output(
                two_cursors, source_name="jira-ops", previous_cursor=None, max_events=10
            )

        ev_line = json.dumps(
            {
                "type": "event",
                "event": {
                    "event_type": "ticket.created",
                    "thread_key": "jira:OPS-1",
                    "actor": "alice",
                    "idempotency_key": "k1",
                },
            }
        )
        with pytest.raises(SourceProtocolError, match="exceeded max_events"):
            parse_cli_poll_output(
                (ev_line + "\n" + ev_line + "\n").encode("utf-8"),
                source_name="jira-ops",
                previous_cursor=None,
                max_events=1,
            )

        with pytest.raises(SourceProtocolError, match="valid UTF-8"):
            parse_cli_poll_output(
                b"\xff\xfe", source_name="jira-ops", previous_cursor=None, max_events=10
            )

        with pytest.raises(SourceProtocolError, match="unsupported JSONL frame type"):
            parse_cli_poll_output(
                b'{"type":"log","msg":"hi"}\n',
                source_name="jira-ops",
                previous_cursor=None,
                max_events=10,
            )

    def test_validate_poll_batch_rejects_source_mismatch_and_overflow(self):
        ev = EventEnvelope.create(
            source="other-src",
            event_type="item.created",
            thread_key="t:1",
            actor="alice",
            idempotency_key="k:1",
            occurred_at=now_utc_iso(),
        )
        with pytest.raises(SourceProtocolError, match="does not match"):
            validate_poll_batch(PollBatch(events=[ev]), source_name="my-src", max_events=10)
        with pytest.raises(SourceProtocolError, match="exceeded max_events"):
            validate_poll_batch(PollBatch(events=[ev, ev]), source_name="other-src", max_events=1)
