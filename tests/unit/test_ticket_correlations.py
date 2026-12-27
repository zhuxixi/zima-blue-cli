"""Unit tests for SQLite ticket_correlations and fail-closed cross-channel linking (#351)."""

from __future__ import annotations

import sqlite3

import pytest

from zima.tickets.store import TicketStore


class TestTicketCorrelations:
    def test_read_only_missing_db_and_legacy_db_without_correlations_table(self, tmp_path):
        db_path = tmp_path / "events.db"
        ro = TicketStore(db_path=db_path, read_only=True)
        assert ro.list_ticket_correlations("tkt_1") == []
        assert ro.find_tickets_by_correlation_keys(["jira:OPS-1"]) == []
        assert not db_path.exists()

        # Legacy DB with tickets table only (no ticket_correlations table)
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("""
                CREATE TABLE tickets (
                    ticket_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}'
                )
                """)
        ro_legacy = TicketStore(db_path=db_path, read_only=True)
        assert ro_legacy.list_ticket_correlations("tkt_1") == []
        assert ro_legacy.find_tickets_by_correlation_keys(["jira:OPS-1"]) == []

    def test_correlate_defaults_to_observe_and_never_downgrades_or_pollutes(self, tmp_path):
        db_path = tmp_path / "events.db"
        store = TicketStore(db_path=db_path)

        # Authorized ticket created for github thread with correlation key
        t1, _ = store.ensure_authorized_ticket_and_mandate(
            thread_key="github:pr:owner/repo#42",
            granted_by="alice",
            trigger_event_id="evt_gh_1",
            route_code="gh-route",
            target_pjob="cr-job",
            default_title="Fix #348",
            correlation_keys=["issue:owner/repo#348"],
        )
        assert store.list_ticket_correlations(t1.ticket_id) == ["issue:owner/repo#348"]

        # External channel correlates using the shared key + attempts to attach a foreign key
        res = store.correlate_thread_by_keys(
            "jira:OPS-99",
            ["issue:owner/repo#348", "secret:other-ticket"],
            actor="external-bot",
            title="Spoofed title",
        )
        assert res.ticket_ids == (t1.ticket_id,)
        assert res.created_ticket_id is None
        assert res.linked_mode == "observe"

        # Verify external thread is strictly observe-only
        auth_ids, obs_ids = store.classify_thread_subscription("jira:OPS-99")
        assert auth_ids == []
        assert obs_ids == [t1.ticket_id]

        # Verify foreign correlation key was NOT written onto existing t1 (anti-pollution)
        assert store.list_ticket_correlations(t1.ticket_id) == ["issue:owner/repo#348"]

        # Correlating the already-authorized github thread in observe mode must NOT downgrade it
        store.correlate_thread_by_keys(
            "github:pr:owner/repo#42",
            ["issue:owner/repo#348"],
            actor="someone",
            mode="observe",
        )
        gh_auth, gh_obs = store.classify_thread_subscription("github:pr:owner/repo#42")
        assert gh_auth == [t1.ticket_id]
        assert gh_obs == []

    def test_auto_create_ticket_and_closed_ticket_isolation(self, tmp_path):
        db_path = tmp_path / "events.db"
        store = TicketStore(db_path=db_path)

        created = store.correlate_thread_by_keys(
            "im:room-1:msg-1",
            ["jira:OPS-77"],
            actor="bob",
            title="Production latency",
        )
        assert created.created_ticket_id is not None
        t1 = store.get_ticket(created.created_ticket_id)
        assert t1 is not None and t1.title == "Production latency"
        assert store.list_ticket_correlations(t1.ticket_id) == ["jira:OPS-77"]

        # Closing t1 prevents new events from attaching to closed ticket; creates fresh open ticket
        store.update_ticket_status(t1.ticket_id, "closed")
        created2 = store.correlate_thread_by_keys(
            "im:room-2:msg-2",
            ["jira:OPS-77"],
            actor="bob",
            title="Re-opened latency",
        )
        assert created2.created_ticket_id is not None
        assert created2.created_ticket_id != t1.ticket_id

    def test_ensure_authorized_only_attaches_to_correlated_when_explicitly_allowed(self, tmp_path):
        db_path = tmp_path / "events.db"
        store = TicketStore(db_path=db_path)

        # Observe-only ticket created first by external channel
        obs_res = store.correlate_thread_by_keys(
            "jira:OPS-50",
            ["jira:OPS-50"],
            actor="jira-bot",
            title="OPS-50",
        )
        t_obs_id = obs_res.ticket_ids[0]

        # Default allow_correlated_authorize=False must NOT escalate into t_obs_id
        t_sep, _ = store.ensure_authorized_ticket_and_mandate(
            thread_key="github:pr:owner/repo#10",
            granted_by="alice",
            trigger_event_id="evt_1",
            correlation_keys=["jira:OPS-50"],
            allow_correlated_authorize=False,
        )
        assert t_sep.ticket_id != t_obs_id

        # Explicit allow_correlated_authorize=True attaches new authorized thread into t_obs_id
        t_joined, m_joined = store.ensure_authorized_ticket_and_mandate(
            thread_key="github:pr:owner/repo#11",
            granted_by="alice",
            trigger_event_id="evt_2",
            correlation_keys=["jira:OPS-50"],
            allow_correlated_authorize=True,
        )
        assert t_joined.ticket_id == t_obs_id
        assert m_joined.ticket_id == t_obs_id
        auth_ids, _ = store.classify_thread_subscription("github:pr:owner/repo#11")
        assert auth_ids == [t_obs_id]

        with pytest.raises(ValueError, match="Invalid subscription mode"):
            store.correlate_thread_by_keys("t:1", ["jira:OPS-1"], mode="admin")
