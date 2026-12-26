"""Unit tests for GenericWebhookSource plugin (#322)."""

from __future__ import annotations

import json

import pytest

from zima.sources.exceptions import SourceAuthError, SourcePayloadError
from zima.sources.generic_webhook import (
    HEADER_DELIVERY,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    GenericWebhookSource,
    sign_generic_webhook_payload,
)
from zima.sources.registry import SourceRegistry

_SECRET = "generic-webhook-unit-secret"


class TestGenericWebhookSource:
    def test_discovered_via_entry_points_registry(self):
        registry = SourceRegistry()
        names = registry.list()
        assert "github" in names
        assert "generic-webhook" in names
        src = registry.get("generic-webhook")
        assert isinstance(src, GenericWebhookSource)
        assert src.name == "generic-webhook"

    def test_verify_hmac_signature_and_replay_window(self):
        now = 1_766_700_000.0
        src = GenericWebhookSource(replay_tolerance_seconds=300, clock=lambda: now)
        raw = json.dumps({"channel": "ops", "thread_id": "t1"}).encode("utf-8")

        valid_ts = int(now) - 10
        sig = sign_generic_webhook_payload(raw, _SECRET, valid_ts)
        headers = {
            HEADER_TIMESTAMP: str(valid_ts),
            HEADER_SIGNATURE: sig,
        }
        assert src.verify(raw, headers, secret=_SECRET) is True

        # Tampered body fails
        assert src.verify(raw + b" ", headers, secret=_SECRET) is False
        # Bad signature fails
        assert (
            src.verify(
                raw,
                {HEADER_TIMESTAMP: str(valid_ts), HEADER_SIGNATURE: "sha256=" + "0" * 64},
                secret=_SECRET,
            )
            is False
        )
        # Missing signature or timestamp fails closed
        assert src.verify(raw, {HEADER_TIMESTAMP: str(valid_ts)}, secret=_SECRET) is False
        assert src.verify(raw, {HEADER_SIGNATURE: sig}, secret=_SECRET) is False

        # Expired timestamp outside replay window fails closed
        old_ts = int(now) - 301
        old_sig = sign_generic_webhook_payload(raw, _SECRET, old_ts)
        assert (
            src.verify(
                raw,
                {HEADER_TIMESTAMP: str(old_ts), HEADER_SIGNATURE: old_sig},
                secret=_SECRET,
            )
            is False
        )

        # Far-future timestamp outside replay window fails closed
        future_ts = int(now) + 301
        future_sig = sign_generic_webhook_payload(raw, _SECRET, future_ts)
        assert (
            src.verify(
                raw,
                {HEADER_TIMESTAMP: str(future_ts), HEADER_SIGNATURE: future_sig},
                secret=_SECRET,
            )
            is False
        )

        # Malformed timestamp rejected
        assert (
            src.verify(
                raw,
                {HEADER_TIMESTAMP: "not-an-int", HEADER_SIGNATURE: sig},
                secret=_SECRET,
            )
            is False
        )

        # Non-ASCII signature header returns False (must NOT raise TypeError from compare_digest)
        assert (
            src.verify(
                raw,
                {
                    HEADER_TIMESTAMP: str(valid_ts),
                    HEADER_SIGNATURE: "sha256=" + "0" * 63 + "\xe9",
                },
                secret=_SECRET,
            )
            is False
        )

    def test_parse_and_normalize_heterogeneous_payload(self):
        now = 1_766_700_000.0
        src = GenericWebhookSource(clock=lambda: now)
        payload = {
            "channel": "ops-alerts",
            "thread_id": "inc-42",
            "event_type": "message.created",
            "sender": {"id": "alice", "name": "Alice Ops"},
            "message": {"text": "Disk usage 95% on db-1"},
            "occurred_at": "2026-12-26T02:00:00Z",
            "metadata": {"severity": "high"},
        }
        raw = json.dumps(payload).encode("utf-8")
        ts = int(now)
        headers = {
            HEADER_TIMESTAMP: str(ts),
            HEADER_SIGNATURE: sign_generic_webhook_payload(raw, _SECRET, ts),
            HEADER_DELIVERY: "dlv-001",
        }

        envelope = src.ingest(raw, headers, secret=_SECRET)
        assert envelope is not None
        assert envelope.source == "generic-webhook"
        assert envelope.event_type == "message.created"
        assert envelope.thread_key == "webhook:topic:ops-alerts:inc-42"
        assert envelope.actor == "alice"
        assert envelope.idempotency_key == "generic-webhook:ops-alerts:dlv-001"
        assert envelope.occurred_at == "2026-12-26T02:00:00.000000Z"
        assert envelope.payload["channel"] == "ops-alerts"
        assert envelope.payload["thread_id"] == "inc-42"
        assert envelope.payload["text"] == "Disk usage 95% on db-1"
        assert envelope.payload["sender_name"] == "Alice Ops"
        assert envelope.payload["metadata"] == {"severity": "high"}
        assert "repo" not in envelope.payload
        assert "pr_number" not in envelope.payload

    def test_ingest_rejects_bad_auth_bad_json_and_missing_fields(self):
        src = GenericWebhookSource()
        with pytest.raises(SourceAuthError):
            src.ingest(b"{}", {}, secret=_SECRET)
        with pytest.raises(SourcePayloadError):
            src.ingest(b"not-json", {}, secret=None)
        with pytest.raises(SourcePayloadError):
            src.ingest(b"[1, 2, 3]", {}, secret=None)

        # Missing required fields -> normalized as None (ignored safely)
        assert src.normalize({"channel": "ops", "thread_id": "t1"}) is None
        assert (
            src.normalize(
                {"channel": "bad/chan", "thread_id": "t1", "delivery_id": "d1", "actor": "a"}
            )
            is None
        )
