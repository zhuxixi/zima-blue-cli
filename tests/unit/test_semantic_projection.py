"""Unit tests for structured semantic Thread/Ticket projection and legacy fallback (#351)."""

from __future__ import annotations

from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger
from zima.events.semantic import SEMANTIC_SCHEMA_VERSION
from zima.projection.projector import ThreadProjector
from zima.tickets.store import TicketStore


class TestSemanticProjection:
    def test_structured_markdown_and_json_with_redaction_and_safe_urls(self, tmp_path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        ev = EventEnvelope.create(
            event_id="evt_sem_1",
            source="jira-ops",
            event_type="issue.updated",
            thread_key="jira:OPS-123",
            actor="alice",
            idempotency_key="jira-ops:123:1",
            occurred_at="2026-12-27T10:00:00Z",
            received_at="2026-12-27T10:00:01Z",
            payload={
                "semantic": {
                    "schema": SEMANTIC_SCHEMA_VERSION,
                    "title": "DB lag with token ghp_0123456789abcdef0123456789abcdef0123",
                    "summary": "Latency spike api_key=supersecret9999",
                    "body_markdown": "### Notes\nCheck Bearer sk-secret1234567890abcdef",
                    "status": "in_progress",
                    "priority": "high",
                    "labels": ["database", "sev-2"],
                    "url": "https://jira.example/browse/OPS-123?token=mysecrettoken1234",
                    "attachments": [
                        {
                            "name": "trace.log",
                            "mime_type": "text/plain",
                            "size_bytes": 2048,
                            "url": "https://jira.example/att/trace.log",
                        },
                        {
                            "name": "bad.js",
                            "url": "javascript:alert(1)",
                        },
                    ],
                    "correlation_keys": ["jira:OPS-123", "issue:owner/repo#348"],
                },
                "project_key": "OPS",
            },
        )
        ledger.record(ev)

        proj = ThreadProjector(db_path=db_path).project_thread("jira:OPS-123")
        md = proj.markdown
        assert "## DB lag with token [REDACTED] (`issue.updated` · `evt_sem_1`)" in md
        assert "**Status**: `in_progress` | **Priority**: `high`" in md
        assert "**Labels**: `database`, `sev-2`" in md
        assert "**URL**: https://jira.example/browse/OPS-123?token=[REDACTED]" in md
        assert "**Correlation Keys**: `jira:OPS-123`, `issue:owner/repo#348`" in md
        assert "**Summary**: Latency spike api_key=[REDACTED]" in md
        assert "### Notes" in md
        assert "`trace.log` (text/plain, 2.0 KiB) — https://jira.example/att/trace.log" in md
        assert "javascript:alert" not in md
        assert "ghp_0123456789abcdef0123456789abcdef0123" not in md
        assert "supersecret9999" not in md
        assert "sk-secret1234567890abcdef" not in md
        assert "mysecrettoken1234" not in md
        assert '"project_key": "OPS"' in md

        # JSON output includes redacted semantic object alongside original payload
        ev_json = proj.json_data["events"][0]
        assert "semantic" in ev_json
        assert ev_json["semantic"]["status"] == "in_progress"
        assert "supersecret9999" not in proj.json_text

    def test_oversized_multibyte_body_respects_utf8_max_bytes_cap(self, tmp_path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        ev = EventEnvelope.create(
            event_id="evt_big_cjk",
            source="jira-ops",
            event_type="issue.created",
            thread_key="jira:OPS-999",
            actor="alice",
            idempotency_key="jira-ops:999",
            occurred_at="2026-12-27T10:00:00Z",
            payload={
                "semantic": {
                    "title": "数据库主从延迟排查",
                    "body_markdown": "中文日志内容🚀排查步骤\n" * 300,
                }
            },
        )
        ledger.record(ev)

        cap = 700
        proj = ThreadProjector(db_path=db_path).project_thread("jira:OPS-999", max_bytes=cap)
        raw = proj.markdown.encode("utf-8")
        assert len(raw) <= cap
        assert raw.decode("utf-8") == proj.markdown
        assert proj.truncated is True

    def test_legacy_event_without_semantic_fields_falls_back_verbatim(self, tmp_path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        ev = EventEnvelope.create(
            event_id="evt_legacy_1",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#5",
            actor="alice",
            idempotency_key="gh:5",
            occurred_at="2026-12-27T10:00:00Z",
            payload={"repo": "owner/repo", "pr_number": 5, "label": "zima:needs-review"},
        )
        ledger.record(ev)

        proj = ThreadProjector(db_path=db_path).project_thread("github:pr:owner/repo#5")
        assert "## pull_request.labeled (`evt_legacy_1`) [LATEST/TRIGGER]" in proj.markdown
        assert "- **Payload**:" in proj.markdown
        assert "semantic" not in proj.json_data["events"][0]

    def test_ticket_projection_includes_ticket_correlation_keys(self, tmp_path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        tstore = TicketStore(db_path=db_path)

        t = tstore.create_ticket("Cross-channel incident", ticket_id="tkt_inc_1")
        tstore.add_correlation_keys(t.ticket_id, ["jira:OPS-1", "issue:owner/repo#1"])
        tstore.link_thread(t.ticket_id, "github:pr:owner/repo#1", mode="authorize")
        tstore.link_thread(t.ticket_id, "jira:OPS-1", mode="observe")

        ledger.record(
            EventEnvelope.create(
                event_id="evt_1",
                source="github",
                event_type="pull_request.labeled",
                thread_key="github:pr:owner/repo#1",
                actor="alice",
                idempotency_key="gh:1",
                occurred_at="2026-12-27T10:00:00Z",
                received_at="2026-12-27T10:00:01Z",
                payload={"repo": "owner/repo", "pr_number": 1},
            )
        )
        ledger.record(
            EventEnvelope.create(
                event_id="evt_2",
                source="jira-ops",
                event_type="issue.commented",
                thread_key="jira:OPS-1",
                actor="ops-bot",
                idempotency_key="jira:1",
                occurred_at="2026-12-27T10:01:00Z",
                received_at="2026-12-27T10:01:01Z",
                payload={
                    "semantic": {
                        "title": "OPS-1 Update",
                        "summary": "Customer impact mitigated",
                        "status": "mitigated",
                    }
                },
            )
        )

        proj = ThreadProjector(db_path=db_path).project_ticket(t.ticket_id)
        assert "- **Correlation Keys**: `issue:owner/repo#1`, `jira:OPS-1`" in proj.markdown
        assert proj.json_data["correlation_keys"] == ["issue:owner/repo#1", "jira:OPS-1"]
        # Both legacy GitHub event and structured Jira event appear chronologically
        assert "## pull_request.labeled (`evt_1`)" in proj.markdown
        assert "## OPS-1 Update (`issue.commented` · `evt_2`)" in proj.markdown
