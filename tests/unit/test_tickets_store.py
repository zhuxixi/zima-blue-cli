"""Unit tests for Ticket, immutable Mandate, many-to-many ticket_threads, and cross-thread projection (#321)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger
from zima.projection.projector import ThreadProjector
from zima.tickets.store import TicketStore


def _make_event(
    *,
    event_id: str,
    thread_key: str,
    source: str = "github",
    event_type: str = "issue.comment",
    actor: str = "elling",
    occurred_at: str = "2026-12-26T01:00:00.000000Z",
    received_at: str = "2026-12-26T01:00:01.000000Z",
    payload: dict | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        source=source,
        event_type=event_type,
        thread_key=thread_key,
        actor=actor,
        idempotency_key=f"idem:{event_id}",
        occurred_at=occurred_at,
        received_at=received_at,
        payload=payload if payload is not None else {"text": f"body-{event_id}"},
        raw_payload={"raw": event_id},
    )


class TestTicketStoreAndImmutability:
    def test_readonly_missing_db_does_not_create_file(self, tmp_path: Path):
        db_path = tmp_path / "absent" / "events.db"
        store = TicketStore(db_path=db_path, read_only=True)
        assert store.list_tickets() == []
        assert store.get_ticket("tkt_none") is None
        assert store.get_mandate("mnd_none") is None
        assert store.classify_thread_subscription("github:pr:o/r#1") == ([], [])
        assert store.get_execution_audit("exec-1") is None
        assert not db_path.exists()
        with pytest.raises(RuntimeError, match="read-only"):
            store.create_ticket("Cannot write")

    def test_many_to_many_ticket_threads_and_subscription_classification(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        store = TicketStore(db_path=db_path)

        t1 = store.create_ticket("Epic 309 rollout", ticket_id="tkt_rollout")
        t2 = store.create_ticket("Parallel security watch", ticket_id="tkt_sec")

        issue_thread = "github:issue:owner/repo#293"
        pr_thread = "github:pr:owner/repo#302"
        feishu_thread = "feishu:thread:oc_1:om_9"

        # t1 subscribes to 3 threads (2 observe, 1 authorize)
        store.link_thread(t1.ticket_id, issue_thread, mode="observe", linked_by="elling")
        store.link_thread(t1.ticket_id, feishu_thread, mode="observe", linked_by="elling")
        store.link_thread(t1.ticket_id, pr_thread, mode="authorize", linked_by="elling")

        # t2 ALSO subscribes to pr_thread in observe mode (true many-to-many)
        store.link_thread(t2.ticket_id, pr_thread, mode="observe", linked_by="alice")

        t1_links = store.list_ticket_threads(t1.ticket_id)
        assert [(lk.thread_key, lk.mode) for lk in t1_links] == [
            (issue_thread, "observe"),
            (feishu_thread, "observe"),
            (pr_thread, "authorize"),
        ]

        # issue_thread is observe-only
        assert store.classify_thread_subscription(issue_thread) == ([], ["tkt_rollout"])
        # pr_thread has both authorize (t1) and observe (t2)
        assert store.classify_thread_subscription(pr_thread) == (["tkt_rollout"], ["tkt_sec"])

        # Closing t1 removes it from active classification
        store.update_ticket_status(t1.ticket_id, "closed")
        assert store.classify_thread_subscription(pr_thread) == ([], ["tkt_sec"])

    def test_mandates_are_strictly_immutable_at_python_and_sqlite_levels(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        store = TicketStore(db_path=db_path)
        ticket = store.create_ticket("Fix bug #321", ticket_id="tkt_imm")

        mandate = store.issue_mandate(
            ticket_id=ticket.ticket_id,
            granted_by="elling",
            trigger_event_id="evt_auth_1",
            thread_key="github:pr:owner/repo#302",
            route_code="strict-cr",
            target_pjob="zima-cr",
            scope={"repos": ["owner/repo"], "access": "write", "actions": ["review"]},
        )

        # Frozen dataclass prevents Python mutation
        with pytest.raises(Exception):
            mandate.granted_by = "attacker"  # type: ignore[misc]

        # SQLite triggers block UPDATE and DELETE even via raw SQL
        with closing(sqlite3.connect(db_path)) as conn:
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(
                    "UPDATE mandates SET granted_by = 'attacker' WHERE mandate_id = ?",
                    (mandate.mandate_id,),
                )
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                conn.execute(
                    "DELETE FROM mandates WHERE mandate_id = ?",
                    (mandate.mandate_id,),
                )

        # Reverse-lookup execution audit maps execution_id -> trigger_event_id + granted_by
        audit = store.record_execution(
            mandate_id=mandate.mandate_id,
            pjob_code="zima-cr",
            execution_id="exec_abc123",
            status="success",
        )
        assert audit.trigger_event_id == "evt_auth_1"
        assert audit.granted_by == "elling"
        assert audit.ticket_id == "tkt_imm"
        assert audit.scope["repos"] == ["owner/repo"]

        looked_up = store.get_execution_audit("exec_abc123")
        assert looked_up is not None
        assert looked_up.mandate_id == mandate.mandate_id
        assert looked_up.trigger_event_id == "evt_auth_1"
        assert looked_up.granted_by == "elling"


class TestCrossThreadTicketProjection:
    def test_project_ticket_aggregates_multiple_threads_chronologically_with_redaction_and_cap(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        store = TicketStore(db_path=db_path)

        issue_thread = "github:issue:owner/repo#293"
        pr_thread = "github:pr:owner/repo#302"
        unrelated_thread = "github:pr:owner/repo#999"

        ticket = store.create_ticket("Cross-thread feature", ticket_id="tkt_cross")
        store.link_thread(ticket.ticket_id, issue_thread, mode="observe", linked_by="elling")
        store.link_thread(ticket.ticket_id, pr_thread, mode="authorize", linked_by="elling")

        ledger.record(
            _make_event(
                event_id="evt_issue_1",
                thread_key=issue_thread,
                event_type="issue.opened",
                received_at="2026-12-26T01:01:00.000000Z",
                payload={"summary": "Requirement from issue", "api_key": "secret-issue-val"},
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_unrelated",
                thread_key=unrelated_thread,
                received_at="2026-12-26T01:01:30.000000Z",
                payload={"summary": "Must NOT appear"},
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_pr_2",
                thread_key=pr_thread,
                event_type="pull_request.labeled",
                received_at="2026-12-26T01:02:00.000000Z",
                payload={"pr_number": 302, "note": "token ghp_abcdefghijklmnopqrstuvwxyz1234"},
            )
        )
        ledger.record(
            _make_event(
                event_id="evt_issue_3",
                thread_key=issue_thread,
                event_type="issue.comment",
                received_at="2026-12-26T01:03:00.000000Z",
                payload={"comment": "Follow-up constraint 中文🚀"},
            )
        )

        projector = ThreadProjector(db_path=db_path)
        p1 = projector.project_ticket(ticket.ticket_id, trigger_event_id="evt_pr_2")
        p2 = projector.project_ticket(ticket.ticket_id, trigger_event_id="evt_pr_2")

        assert p1.markdown == p2.markdown
        assert p1.json_text == p2.json_text
        assert p1.total_events == 3
        assert p1.included_events == 3
        assert p1.latest_event_id == "evt_pr_2"
        assert [e["event_id"] for e in p1.json_data["events"]] == [
            "evt_issue_1",
            "evt_pr_2",
            "evt_issue_3",
        ]
        assert [e["subscription_mode"] for e in p1.json_data["events"]] == [
            "observe",
            "authorize",
            "observe",
        ]
        assert "evt_unrelated" not in p1.markdown
        assert "secret-issue-val" not in p1.markdown
        assert "ghp_" not in p1.markdown
        assert f"`{issue_thread}` (observe)" in p1.markdown
        assert f"`{pr_thread}` (authorize)" in p1.markdown
        assert "## pull_request.labeled (`evt_pr_2`) [LATEST/TRIGGER]" in p1.markdown

        # Byte cap still enforces valid UTF-8 and preserves explicit trigger event
        capped = projector.project_ticket(
            ticket.ticket_id, max_bytes=650, trigger_event_id="evt_pr_2"
        )
        assert len(capped.markdown.encode("utf-8")) <= 650
        assert capped.markdown.encode("utf-8").decode("utf-8") == capped.markdown
        assert capped.truncated is True
        assert "evt_pr_2" in capped.markdown
        parsed_json = json.loads(capped.json_text)
        assert parsed_json["trigger_event_id"] == "evt_pr_2"
