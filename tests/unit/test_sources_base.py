"""Unit tests for EventSource ABC, get_header, and ingest pipeline (#316)."""

from __future__ import annotations

import json
from typing import Any, Mapping, Optional

import pytest

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.sources.base import EventSource, get_header
from zima.sources.exceptions import SourceAuthError, SourcePayloadError


class _DummySource(EventSource):
    @property
    def name(self) -> str:
        return "dummy"

    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        secret: Optional[str] = None,
    ) -> bool:
        if not secret:
            return True
        return get_header(headers, "X-Token") == secret

    def parse(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        try:
            return json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SourcePayloadError("bad json") from exc

    def normalize(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[EventEnvelope]:
        if not isinstance(parsed, dict) or not parsed.get("id"):
            return None
        return EventEnvelope.create(
            source=self.name,
            event_type="message.created",
            thread_key=f"dummy:room:{parsed['id']}",
            actor="alice",
            idempotency_key=f"dummy:{parsed['id']}",
            occurred_at=now_utc_iso(),
            payload=parsed,
            raw_payload=parsed,
        )


class TestGetHeader:
    def test_case_insensitive_lookup(self):
        headers = {"X-Hub-Signature-256": "sha256=abc", "Content-Type": "application/json"}
        assert get_header(headers, "x-hub-signature-256") == "sha256=abc"
        assert get_header(headers, "X-HUB-SIGNATURE-256") == "sha256=abc"
        assert get_header(headers, "X-Missing", "fallback") == "fallback"

    def test_none_headers(self):
        assert get_header(None, "X-Test") == ""
        assert get_header(None, "X-Test", "d") == "d"


class TestEventSourceContract:
    def test_abstract_methods_enforced(self):
        with pytest.raises(TypeError):

            class IncompleteSource(EventSource):
                pass

            IncompleteSource()  # type: ignore[abstract]

    def test_ingest_success(self):
        source = _DummySource()
        env = source.ingest(
            b'{"id": "42"}',
            headers={"x-token": "s3cr3t"},
            secret="s3cr3t",
        )
        assert env is not None
        assert env.source == "dummy"
        assert env.thread_key == "dummy:room:42"
        assert env.idempotency_key == "dummy:42"

    def test_ingest_raises_auth_error_on_bad_secret(self):
        source = _DummySource()
        with pytest.raises(SourceAuthError, match="dummy"):
            source.ingest(b'{"id": "42"}', headers={"X-Token": "wrong"}, secret="s3cr3t")

    def test_ingest_raises_payload_error_on_invalid_json(self):
        source = _DummySource()
        with pytest.raises(SourcePayloadError):
            source.ingest(b"{not-json", headers={"X-Token": "s3cr3t"}, secret="s3cr3t")

    def test_ingest_returns_none_when_ignored(self):
        source = _DummySource()
        assert source.ingest(b'{"ignored": true}') is None
