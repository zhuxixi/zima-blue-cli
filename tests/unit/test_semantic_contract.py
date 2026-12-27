"""Unit tests for the standardized EventEnvelope semantic contract (#351)."""

from __future__ import annotations

import pytest

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.events.semantic import (
    SEMANTIC_SCHEMA_VERSION,
    extract_semantic_fields,
    get_semantic_json_schema,
    is_safe_http_url,
    normalize_correlation_key,
    validate_semantic_envelope,
)


class TestUrlAndCorrelationValidation:
    def test_is_safe_http_url_allows_only_http_and_https(self):
        assert is_safe_http_url("https://jira.internal.example/browse/OPS-123") is True
        assert is_safe_http_url("http://127.0.0.1:8080/ticket/1") is True
        assert is_safe_http_url("javascript:alert(1)") is False
        assert is_safe_http_url("data:text/html,<script>") is False
        assert is_safe_http_url("file:///etc/passwd") is False
        assert is_safe_http_url("https://bad host/path") is False
        assert is_safe_http_url("https://ok.example/a\nb") is False
        assert is_safe_http_url("") is False
        assert is_safe_http_url(123) is False

    def test_normalize_correlation_key(self):
        assert normalize_correlation_key("JIRA:OPS-123") == "jira:OPS-123"
        assert (
            normalize_correlation_key("Issue:zhuxixi/zima-blue-cli#348")
            == "issue:zhuxixi/zima-blue-cli#348"
        )
        for bad in (
            "",
            "no-colon",
            ":missing-ns",
            "ns:",
            "123:bad-ns",
            "jira:has space",
            "jira:a\nb",
        ):
            with pytest.raises(ValueError):
                normalize_correlation_key(bad)


class TestExtractSemanticFields:
    def test_extracts_nested_semantic_block_and_filters_unsafe_values(self):
        env = EventEnvelope.create(
            source="jira-ops",
            event_type="issue.updated",
            thread_key="jira:OPS-123",
            actor="alice",
            idempotency_key="jira:OPS-123:1",
            occurred_at=now_utc_iso(),
            payload={
                "semantic": {
                    "schema": SEMANTIC_SCHEMA_VERSION,
                    "title": "Replica lag alert",
                    "summary": "Lag crossed 45s",
                    "body_markdown": "### Impact\nRead replicas lagging.",
                    "status": "in_progress",
                    "priority": "high",
                    "labels": ["db", "sev-2", "db"],
                    "url": "https://jira.example/browse/OPS-123",
                    "attachments": [
                        {
                            "name": "graph.png",
                            "mime_type": "image/png",
                            "size_bytes": 2048,
                            "url": "https://jira.example/att/1",
                        },
                        {
                            "name": "evil.html",
                            "url": "javascript:alert(1)",
                        },
                    ],
                    "correlation_keys": [
                        "JIRA:OPS-123",
                        "issue:zhuxixi/zima-blue-cli#348",
                        "bad key",
                    ],
                },
                "extra_business_field": 42,
            },
        )
        sem = extract_semantic_fields(env)
        assert sem.has_content is True
        assert sem.from_semantic_block is True
        assert sem.title == "Replica lag alert"
        assert sem.labels == ("db", "sev-2")
        assert sem.url == "https://jira.example/browse/OPS-123"
        assert len(sem.attachments) == 2
        assert sem.attachments[0].size_bytes == 2048
        assert sem.attachments[1].url is None
        assert sem.correlation_keys == ("jira:OPS-123", "issue:zhuxixi/zima-blue-cli#348")

    def test_extracts_flat_top_level_semantic_fields_and_legacy_returns_empty(self):
        flat = extract_semantic_fields(
            {
                "title": "Flat ticket",
                "status": "open",
                "correlation_keys": ["ticket:T-9"],
            }
        )
        assert flat.has_content is True
        assert flat.from_semantic_block is False
        assert flat.title == "Flat ticket"
        assert flat.correlation_keys == ("ticket:T-9",)

        legacy = extract_semantic_fields({"repo": "owner/repo", "pr_number": 42, "label": "ci"})
        assert legacy.has_content is False


class TestOfflineContractValidatorAndSchema:
    def test_validate_semantic_envelope_accepts_valid_and_rejects_malformed(self):
        good = {
            "source": "jira-ops",
            "event_type": "issue.created",
            "thread_key": "jira:OPS-1",
            "actor": "alice",
            "idempotency_key": "jira-ops:1",
            "occurred_at": "2026-12-27T10:00:00Z",
            "payload": {
                "semantic": {
                    "schema": SEMANTIC_SCHEMA_VERSION,
                    "title": "Disk alert",
                    "url": "https://jira.example/OPS-1",
                    "correlation_keys": ["jira:OPS-1"],
                }
            },
        }
        rep = validate_semantic_envelope(good)
        assert rep.valid is True
        assert rep.has_semantic_fields is True
        assert rep.errors == ()
        assert rep.envelope is not None

        bad = {
            **good,
            "payload": {
                "semantic": {
                    "schema": "wrong/v99",
                    "url": "javascript:evil()",
                    "correlation_keys": ["invalid key"],
                    "attachments": [{"name": "", "size_bytes": -5, "url": "file:///etc/passwd"}],
                }
            },
        }
        rep_bad = validate_semantic_envelope(bad)
        assert rep_bad.valid is False
        joined = "\n".join(rep_bad.errors)
        assert "schema" in joined
        assert "http://" in joined
        assert "correlation_keys" in joined
        assert "attachments[0].name" in joined
        assert "size_bytes" in joined

    def test_json_schema_structure(self):
        schema = get_semantic_json_schema()
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        sem_props = schema["properties"]["payload"]["properties"]["semantic"]["properties"]
        for key in (
            "title",
            "summary",
            "body_markdown",
            "status",
            "priority",
            "labels",
            "url",
            "attachments",
            "correlation_keys",
        ):
            assert key in sem_props
