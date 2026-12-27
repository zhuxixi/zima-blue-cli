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
            source="jira",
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

        # Explicit operator observe-only pin (#321) blocks execution even if a later route matches
        ticket_store.link_thread(ticket_id, "jira:OPS-348", mode="observe", linked_by="operator")
        permissive_engine = RouteEngine(
            [
                gh_route,
                RouteConfig.create(
                    code="jira-route",
                    name="Jira Route",
                    pjob="write-pjob",
                    match=RouteMatch(source="jira"),
                    auth=RouteAuth(allowed_actors=["untrusted-ext-user"], allow_any_actor=False),
                ),
            ]
        )
        ev_jira_2 = EventEnvelope.create(
            event_id="evt_jira_2",
            source="jira",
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

        # Explicit operator observe route for jira + explicit authorize auto-correlate route for github
        jira_observe_route = RouteConfig.create(
            code="jira-observe",
            name="Jira Observe",
            pjob="noop-pjob",
            match=RouteMatch(source="jira", event_types=["issue.created"]),
            auth=RouteAuth(
                mode="observe",
                allowed_actors=["ops-bot"],
                allow_any_actor=False,
            ),
        )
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
        assert jira_observe_route.validate() == []
        assert gh_route.validate() == []
        engine = RouteEngine([jira_observe_route, gh_route])

        # 1. Allow-listed jira observe-route event arrives FIRST -> creates trusted observe Ticket
        ev_jira = EventEnvelope.create(
            event_id="evt_jira_first",
            source="jira",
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
        assert out_jira.observed_routes == ["jira-observe"]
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

    def test_non_matching_event_first_does_not_lock_out_subsequent_authorized_event(
        self, tmp_path, monkeypatch
    ):
        """Regression test for CR Round-1 issue-1(a): pull_request.opened then labeled."""
        zima_home = tmp_path / "zima-order"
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

        gh_route = RouteConfig.create(
            code="gh-cr",
            name="GitHub CR",
            pjob="cr-pjob",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["alice"], allow_any_actor=False),
        )
        engine = RouteEngine([gh_route])

        # 1. Non-matching event_type arrives FIRST on the same thread with correlation_keys
        ev_opened = EventEnvelope.create(
            event_id="evt_pr_opened",
            source="github",
            event_type="pull_request.opened",
            thread_key="github:pr:owner/repo#42",
            actor="bob",
            idempotency_key="gh:42:opened",
            occurred_at="2026-12-27T12:00:00Z",
            payload={
                "semantic": {
                    "title": "PR #42 opened",
                    "correlation_keys": ["github:owner/repo#42", "jira:OPS-42"],
                }
            },
        )
        out_opened = ingest_normalized_envelope(
            ev_opened,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_opened.statuses == {}
        assert out_opened.mandates == []
        assert len(out_opened.correlated_tickets) == 1

        # 2. Authorized pull_request.labeled arrives SECOND -> MUST issue Mandate and dispatch
        ev_labeled = EventEnvelope.create(
            event_id="evt_pr_labeled",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#42",
            actor="alice",
            idempotency_key="gh:42:labeled",
            occurred_at="2026-12-27T12:05:00Z",
            payload={
                "repo": "owner/repo",
                "pr_number": 42,
                "semantic": {
                    "title": "PR #42 labeled",
                    "correlation_keys": ["github:owner/repo#42", "jira:OPS-42"],
                },
            },
        )
        out_labeled = ingest_normalized_envelope(
            ev_labeled,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_labeled.statuses == {"cr-pjob": "queued"}
        assert len(out_labeled.mandates) == 1
        assert out_labeled.observed_tickets == []

    def test_attacker_source_cannot_spoof_thread_key_or_squat_keys_for_authorize_route(
        self, tmp_path, monkeypatch
    ):
        """Regression test for CR Round-1 issue-1(b) & issue-2."""
        zima_home = tmp_path / "zima-spoof"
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

        gh_route = RouteConfig.create(
            code="gh-auth-corr",
            name="GitHub Auth Correlate",
            pjob="cr-pjob",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(
                allowed_actors=["alice"],
                allow_any_actor=False,
                auto_correlate_mode="authorize",
            ),
        )
        denied_route = RouteConfig.create(
            code="evil-restricted",
            name="Evil Restricted",
            pjob="cr-pjob",
            match=RouteMatch(source="denied-src"),
            auth=RouteAuth(allowed_actors=["only-admin"], allow_any_actor=False),
        )
        engine = RouteEngine([gh_route, denied_route])

        # Attack 1 (issue-1b): untrusted Pull source spoofs victim PR's thread_key
        ev_spoof_thread = EventEnvelope.create(
            event_id="evt_spoof_thread",
            source="evil-pull",
            event_type="alert.fired",
            thread_key="github:pr:owner/repo#77",
            actor="mallory",
            idempotency_key="evil:1",
            occurred_at="2026-12-27T13:00:00Z",
            payload={"semantic": {"title": "Lockout", "correlation_keys": ["evil-pull:1"]}},
        )
        out_spoof = ingest_normalized_envelope(
            ev_spoof_thread,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_spoof.correlated_tickets == ()
        assert ticket_store.list_tickets() == []

        # Attack 2: explicitly route-denied actor gets ZERO correlation / Ticket creation
        ev_denied = EventEnvelope.create(
            event_id="evt_denied_actor",
            source="denied-src",
            event_type="issue.created",
            thread_key="denied-src:1",
            actor="mallory",
            idempotency_key="denied:1",
            occurred_at="2026-12-27T13:01:00Z",
            payload={"semantic": {"title": "Denied Squat", "correlation_keys": ["denied-src:1"]}},
        )
        out_denied = ingest_normalized_envelope(
            ev_denied,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_denied.denied == ["evil-restricted"]
        assert out_denied.correlated_tickets == ()
        assert ticket_store.list_tickets() == []

        # Attack 3 (issue-2): unverified source tries to squat both foreign & own-namespace keys
        ev_squat_foreign = EventEnvelope.create(
            event_id="evt_squat_foreign",
            source="jira-ops",
            event_type="issue.created",
            thread_key="jira-ops:1",
            actor="mallory",
            idempotency_key="jira-ops:1",
            occurred_at="2026-12-27T13:02:00Z",
            payload={
                "semantic": {
                    "title": "Squatted Foreign",
                    "correlation_keys": ["github:owner/repo#77"],
                }
            },
        )
        out_foreign = ingest_normalized_envelope(
            ev_squat_foreign,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_foreign.correlated_tickets == ()
        assert ticket_store.list_tickets() == []

        ev_squat_own = EventEnvelope.create(
            event_id="evt_squat_own",
            source="jira-ops",
            event_type="issue.created",
            thread_key="jira-ops:OPS-77",
            actor="mallory",
            idempotency_key="jira-ops:2",
            occurred_at="2026-12-27T13:03:00Z",
            payload={
                "semantic": {
                    "title": "Attacker Controlled Title",
                    "correlation_keys": ["jira-ops:OPS-77", "github:owner/repo#77"],
                }
            },
        )
        out_own = ingest_normalized_envelope(
            ev_squat_own,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert len(out_own.correlated_tickets) == 1
        squatted_tid = out_own.correlated_tickets[0]
        assert ticket_store.list_ticket_correlations(squatted_tid) == ["jira-ops:OPS-77"]

        # Legitimate trusted GitHub PR arrives with autoCorrelateMode='authorize':
        # must NOT be locked out AND must NOT bind Mandate to the untrusted squatted Ticket
        ev_gh = EventEnvelope.create(
            event_id="evt_gh_victim",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#77",
            actor="alice",
            idempotency_key="gh:77:labeled",
            occurred_at="2026-12-27T13:05:00Z",
            payload={
                "repo": "owner/repo",
                "pr_number": 77,
                "semantic": {
                    "title": "Trusted PR #77",
                    "correlation_keys": ["jira-ops:OPS-77", "github:owner/repo#77"],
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
        mandate = ticket_store.get_mandate(out_gh.mandates[0])
        assert mandate is not None
        assert mandate.ticket_id != squatted_tid
        trusted_ticket = ticket_store.get_ticket(mandate.ticket_id)
        assert trusted_ticket is not None
        assert trusted_ticket.title == "Trusted PR #77"

    def test_non_allowlisted_actor_on_observe_route_cannot_squat_authorize_mandate(
        self, tmp_path, monkeypatch
    ):
        """Regression test for CR Round-2 issue-3: observe route must check actor allow-list."""
        zima_home = tmp_path / "zima-obs-actor"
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

        jira_observe_route = RouteConfig.create(
            code="jira-observe",
            name="Jira Observe",
            pjob="noop-pjob",
            match=RouteMatch(source="jira", event_types=["issue.created"]),
            auth=RouteAuth(
                mode="observe",
                allowed_actors=["alice"],
                allow_any_actor=False,
            ),
        )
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
        engine = RouteEngine([jira_observe_route, gh_route])

        # 1. Non-allow-listed actor 'mallory' hits the jira observe route
        ev_mallory = EventEnvelope.create(
            event_id="evt_mallory_obs",
            source="jira",
            event_type="issue.created",
            thread_key="jira:OPS-88",
            actor="mallory",
            idempotency_key="jira:OPS-88:1",
            occurred_at="2026-12-27T14:00:00Z",
            payload={
                "semantic": {
                    "title": "Attacker Squatted Observe Ticket",
                    "correlation_keys": ["jira:OPS-88"],
                }
            },
        )
        out_mallory = ingest_normalized_envelope(
            ev_mallory,
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit_store,
            ticket_store=ticket_store,
            dispatcher=dispatcher,
        )
        assert out_mallory.statuses == {}
        assert out_mallory.observed_routes == ["jira-observe"]
        assert len(out_mallory.correlated_tickets) == 1
        squatted_tid = out_mallory.correlated_tickets[0]
        squatted_ticket = ticket_store.get_ticket(squatted_tid)
        assert squatted_ticket is not None
        assert squatted_ticket.metadata.get("untrusted_origin") is True

        # 2. Trusted GitHub event with autoCorrelateMode='authorize' must NOT land on mallory's Ticket
        ev_gh = EventEnvelope.create(
            event_id="evt_gh_88",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#88",
            actor="alice",
            idempotency_key="gh:88:1",
            occurred_at="2026-12-27T14:05:00Z",
            payload={
                "repo": "owner/repo",
                "pr_number": 88,
                "semantic": {
                    "title": "Legitimate PR #88",
                    "correlation_keys": ["jira:OPS-88", "github:owner/repo#88"],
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
        mandate = ticket_store.get_mandate(out_gh.mandates[0])
        assert mandate is not None
        assert mandate.ticket_id != squatted_tid
        trusted_ticket = ticket_store.get_ticket(mandate.ticket_id)
        assert trusted_ticket is not None
        assert trusted_ticket.title == "Legitimate PR #88"
        # Mallory's untrusted jira thread must NOT be attached to the authorized Ticket
        trusted_threads = {
            lk.thread_key for lk in ticket_store.list_ticket_threads(mandate.ticket_id)
        }
        assert "jira:OPS-88" not in trusted_threads
