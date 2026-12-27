"""End-to-end integration tests for cross-channel Ticket auto-correlation & projection (#351)."""

from __future__ import annotations

from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger, get_events_db_path
from zima.events.semantic import SEMANTIC_SCHEMA_VERSION
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.observe.service import ReadOnlyObserver
from zima.projection.projector import ThreadProjector
from zima.queue.dispatcher import DispatchWorker, LaunchedTask
from zima.queue.store import DispatchQueueStore, DispatchTask
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.tickets.store import TicketStore
from zima.tui.render import render_ticket_detail
from zima.webhook.server import ingest_normalized_envelope


class TestCrossChannelTicketCorrelationE2E:
    def test_github_and_external_plugin_aggregate_with_observe_fail_closed(
        self, tmp_path, monkeypatch
    ):
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        db_path = get_events_db_path(zima_home)

        ledger = EventLedger(db_path=db_path)
        audit_store = RouteAuditStore(db_path=db_path)
        ticket_store = TicketStore(db_path=db_path)
        qstore = DispatchQueueStore(db_path=db_path)
        dispatched: list[str] = []

        def _fake_launch(task: DispatchTask) -> LaunchedTask:
            dispatched.append(f"{task.pjob_code}:{task.thread_key}")
            return LaunchedTask(pid=None, poll=lambda: 0, terminate=lambda: None)

        dispatcher = DispatchWorker(qstore, launcher=_fake_launch, max_concurrency=2)

        # Only github route from alice is authorized; external jira-ops has no authorize route
        gh_route = RouteConfig.create(
            code="gh-cr",
            name="GitHub CR",
            pjob="cr-pjob",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["alice"], allow_any_actor=False),
            variables={"repo": "{{ payload.repo }}"},
        )
        engine = RouteEngine([gh_route])

        # 1. GitHub PR event arrives with correlation key
        ev_gh = EventEnvelope.create(
            event_id="evt_gh_1",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#348",
            actor="alice",
            idempotency_key="gh:348:1",
            occurred_at="2026-12-27T10:00:00Z",
            received_at="2026-12-27T10:00:01Z",
            payload={
                "repo": "owner/repo",
                "pr_number": 348,
                "semantic": {
                    "schema": SEMANTIC_SCHEMA_VERSION,
                    "title": "Add read-only TUI console",
                    "status": "open",
                    "url": "https://github.com/owner/repo/pull/348",
                    "correlation_keys": ["issue:owner/repo#348", "jira:OPS-348"],
                },
            },
        )
        out_gh = ingest_normalized_envelope(
            ev_gh,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_gh.statuses == {"cr-pjob": "queued"}
        assert len(out_gh.mandates) == 1
        assert len(out_gh.correlated_tickets) == 1
        ticket_id = out_gh.correlated_tickets[0]

        # 2. External enterprise plugin emits event with overlapping correlation_key
        ev_jira = EventEnvelope.create(
            event_id="evt_jira_1",
            source="jira-ops",
            event_type="issue.commented",
            thread_key="jira:OPS-348",
            actor="untrusted-ext-user",
            idempotency_key="jira:OPS-348:1",
            occurred_at="2026-12-27T10:05:00Z",
            received_at="2026-12-27T10:05:01Z",
            payload={
                "semantic": {
                    "schema": SEMANTIC_SCHEMA_VERSION,
                    "title": "OPS-348 QA Feedback",
                    "summary": "Confirmed SSH rendering works on Debian 12.",
                    "status": "in_review",
                    "priority": "medium",
                    "correlation_keys": ["jira:OPS-348", "spoofed:foreign-key"],
                }
            },
        )
        out_jira = ingest_normalized_envelope(
            ev_jira,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        # Zero privilege escalation: no PJob triggered, no Mandate issued
        assert out_jira.statuses == {}
        assert out_jira.mandates == []
        assert out_jira.correlated_tickets == (ticket_id,)

        # Both threads now live on the SAME Ticket, with strict observe vs authorize modes
        threads = {lk.thread_key: lk.mode for lk in ticket_store.list_ticket_threads(ticket_id)}
        assert threads == {
            "github:pr:owner/repo#348": "authorize",
            "jira:OPS-348": "observe",
        }
        # Spoofed foreign key must NOT pollute the existing Ticket
        assert ticket_store.list_ticket_correlations(ticket_id) == [
            "issue:owner/repo#348",
            "jira:OPS-348",
        ]

        # Subsequent event on jira:OPS-348 is strictly blocked as observe-only even if route matches
        permissive_engine = RouteEngine(
            [
                gh_route,
                RouteConfig.create(
                    code="jira-route",
                    name="Jira Route",
                    pjob="write-pjob",
                    match=RouteMatch(source="jira-ops"),
                    auth=RouteAuth(allowed_actors=["untrusted-ext-user"], allow_any_actor=False),
                ),
            ]
        )
        ev_jira_2 = EventEnvelope.create(
            event_id="evt_jira_2",
            source="jira-ops",
            event_type="issue.commented",
            thread_key="jira:OPS-348",
            actor="untrusted-ext-user",
            idempotency_key="jira:OPS-348:2",
            occurred_at="2026-12-27T10:06:00Z",
            received_at="2026-12-27T10:06:01Z",
            payload={"semantic": {"summary": "Second comment on observe thread"}},
        )
        out_jira_2 = ingest_normalized_envelope(
            ev_jira_2,
            event_ledger=ledger,
            route_engine=permissive_engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_jira_2.statuses == {}
        assert out_jira_2.observed_tickets == [ticket_id]

        # Aggregated projection contains BOTH channels chronologically with structured formatting
        proj = ThreadProjector(db_path=db_path).project_ticket(ticket_id)
        assert proj.total_events == 3
        assert "Add read-only TUI console" in proj.markdown
        assert "OPS-348 QA Feedback" in proj.markdown
        assert "`github:pr:owner/repo#348` (authorize)" in proj.markdown
        assert "`jira:OPS-348` (observe)" in proj.markdown

        # ReadOnlyObserver + TUI renderer surface correlation_keys & structured projection
        detail = ReadOnlyObserver(zima_home=zima_home).get_ticket_detail(ticket_id)
        assert detail is not None
        assert detail.correlation_keys == ("issue:owner/repo#348", "jira:OPS-348")
        rendered = render_ticket_detail(detail).plain
        assert "Correlation Keys: issue:owner/repo#348, jira:OPS-348" in rendered
        assert "[authorize]" in rendered
        assert "[observe]" in rendered
        assert "OPS-348 QA Feedback" in rendered

    def test_explicit_auto_correlate_authorize_joins_existing_observe_ticket(
        self, tmp_path, monkeypatch
    ):
        zima_home = tmp_path / "zima-auth-corr"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        db_path = get_events_db_path(zima_home)

        ledger = EventLedger(db_path=db_path)
        audit_store = RouteAuditStore(db_path=db_path)
        ticket_store = TicketStore(db_path=db_path)
        qstore = DispatchQueueStore(db_path=db_path)
        dispatcher = DispatchWorker(
            qstore,
            launcher=lambda t: LaunchedTask(pid=None, poll=lambda: 0, terminate=lambda: None),
            max_concurrency=2,
        )

        # Explicit allow-listed route opting into autoCorrelateMode='authorize'
        gh_route = RouteConfig.create(
            code="gh-auth-corr",
            name="GitHub Auto-Correlate Authorize",
            pjob="cr-pjob",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(
                allowed_actors=["alice"],
                allow_any_actor=False,
                auto_correlate_mode="authorize",
            ),
        )
        assert gh_route.validate() == []
        engine = RouteEngine([gh_route])

        # 1. External jira-ops event arrives FIRST -> creates observe-only Ticket
        ev_jira = EventEnvelope.create(
            event_id="evt_jira_first",
            source="jira-ops",
            event_type="issue.created",
            thread_key="jira:OPS-500",
            actor="ops-bot",
            idempotency_key="jira:OPS-500:1",
            occurred_at="2026-12-27T11:00:00Z",
            payload={
                "semantic": {
                    "title": "Incident OPS-500",
                    "correlation_keys": ["jira:OPS-500"],
                }
            },
        )
        out_jira = ingest_normalized_envelope(
            ev_jira,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_jira.statuses == {}
        assert len(out_jira.correlated_tickets) == 1
        existing_tid = out_jira.correlated_tickets[0]

        # 2. Authorized GitHub PR arrives SECOND -> joins existing_tid in authorize mode
        ev_gh = EventEnvelope.create(
            event_id="evt_gh_second",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#500",
            actor="alice",
            idempotency_key="gh:500:1",
            occurred_at="2026-12-27T11:05:00Z",
            payload={
                "repo": "owner/repo",
                "pr_number": 500,
                "semantic": {
                    "title": "Fix OPS-500",
                    "correlation_keys": ["jira:OPS-500"],
                },
            },
        )
        out_gh = ingest_normalized_envelope(
            ev_gh,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_gh.statuses == {"cr-pjob": "queued"}
        assert out_gh.correlated_tickets == (existing_tid,)
        threads = {lk.thread_key: lk.mode for lk in ticket_store.list_ticket_threads(existing_tid)}
        assert threads == {
            "jira:OPS-500": "observe",
            "github:pr:owner/repo#500": "authorize",
        }
