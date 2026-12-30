"""Unit tests for zima.plugins.push_protocol (A2: Push CLI/stdio JSON v1 codec)."""

from __future__ import annotations

import base64
import email.message
import json

import pytest

from zima.plugins.push_protocol import (
    PUSH_PROTOCOL_VERSION,
    build_cli_push_input,
    normalize_http_headers,
    parse_cli_push_output,
)
from zima.sources.exceptions import SourceProtocolError


class TestHeaderNormalizationAndInput:
    def test_normalize_duplicate_headers_from_http_message(self) -> None:
        msg = email.message.Message()
        msg["X-Custom"] = "first"
        msg["X-Custom"] = "second"
        msg["Content-Type"] = "application/json"
        norm = normalize_http_headers(msg)
        assert norm["x-custom"] == "first, second"
        assert norm["content-type"] == "application/json"

    def test_build_cli_push_input_encodes_base64_and_config(self) -> None:
        raw_body = b'\xff{"ok":true}'
        encoded = build_cli_push_input(
            source_name="Feishu-Ops",
            headers={"X-Token": "abc"},
            raw_body=raw_body,
            config={"channel": "ops"},
        )
        assert encoded.endswith(b"\n")
        decoded = json.loads(encoded.decode("utf-8"))
        assert decoded["protocol_version"] == PUSH_PROTOCOL_VERSION
        assert decoded["source"] == "feishu-ops"
        assert decoded["headers"] == {"x-token": "abc"}
        assert base64.b64decode(decoded["raw_body_base64"]) == raw_body
        assert decoded["config"] == {"channel": "ops"}


class TestParseCliPushOutput:
    def test_valid_event_frame_with_defaults(self) -> None:
        frame = {
            "type": "event",
            "event": {
                "event_type": "alert.fired",
                "thread_key": "pager:inc-42",
                "actor": "monitor",
                "idempotency_key": "pager:inc-42:1",
                "payload": {"title": "CPU high"},
            },
        }
        res = parse_cli_push_output(json.dumps(frame).encode("utf-8"), source_name="pager")
        assert res.outcome == "event"
        assert res.envelope is not None
        assert res.envelope.source == "pager"
        assert res.envelope.occurred_at.endswith("Z")
        assert res.envelope.thread_key == "pager:inc-42"

    def test_rejects_spoofed_source(self) -> None:
        frame = {
            "type": "event",
            "event": {
                "source": "github",
                "event_type": "alert.fired",
                "thread_key": "pager:inc-42",
                "actor": "monitor",
                "idempotency_key": "pager:inc-42:1",
            },
        }
        with pytest.raises(SourceProtocolError, match="does not match"):
            parse_cli_push_output(json.dumps(frame).encode("utf-8"), source_name="pager")

    def test_ignored_frame(self) -> None:
        frame = {"type": "ignored", "reason": "ping delivery"}
        res = parse_cli_push_output(json.dumps(frame).encode("utf-8"), source_name="pager")
        assert res.outcome == "ignored"
        assert res.envelope is None
        assert res.reason == "ping delivery"

    @pytest.mark.parametrize("status", [400, 401, 403])
    def test_rejected_frame_allowed_statuses_and_redaction(self, status: int) -> None:
        frame = {
            "type": "rejected",
            "http_status": status,
            "reason": "bad token ghp_1234567890123456789012345",
        }
        res = parse_cli_push_output(json.dumps(frame).encode("utf-8"), source_name="pager")
        assert res.outcome == "rejected"
        assert res.http_status == status
        assert "[REDACTED]" in res.reason
        assert "ghp_1234567890" not in res.reason

    def test_rejected_frame_defaults_to_401_and_rejects_disallowed_status(self) -> None:
        res = parse_cli_push_output(b'{"type":"rejected"}', source_name="pager")
        assert res.outcome == "rejected"
        assert res.http_status == 401

        with pytest.raises(SourceProtocolError, match="not allowed"):
            parse_cli_push_output(b'{"type":"rejected","http_status":200}', source_name="pager")

    @pytest.mark.parametrize(
        "raw",
        [
            b"",
            b"   \n\t ",
            b"not-json",
            b"[]",
            b'{"type":"ignored"}\n{"type":"ignored"}\n',
            b'{"type":"unknown"}',
            b"\xff\xfe",
        ],
    )
    def test_fail_closed_on_malformed_empty_or_multi_json(self, raw: bytes) -> None:
        with pytest.raises(SourceProtocolError):
            parse_cli_push_output(raw, source_name="pager")
