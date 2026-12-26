"""Integration tests for observe vs authorize isolation, Mandate injection, audit trail, and `zima ticket` CLI (#321)."""

from __future__ import annotations

import json
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.agent import AgentConfig
from zima.models.base import Metadata
from zima.models.pjob import Overrides, PJobConfig, PJobSpec
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.models.workflow import WorkflowConfig
from zima.projection.projector import ThreadProjector
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.tickets.store import TicketStore
from zima.webhook import server as wh_server
from zima.webhook.server import make_handler

pytestmark = pytest.mark.integration

_SHA = "1234567890abcdef1234567890abcdef12345678"
runner = CliRunner()


class _FakeProc:
    def poll(self):
        return None


@pytest.fixture(autouse=True)
def _reset_webhook_globals():
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()
    yield
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()


def _seed_pjob(manager: ConfigManager, pjob_code: str = "mandate-pjob") -> None:
    agent = AgentConfig(
        metadata=Metadata(code="mandate-agent", name="Mandate Agent"),
        type="kimi",
        parameters={"workDir": "."},
    )
    wf = WorkflowConfig(
        metadata=Metadata(code="mandate-wf", name="Mandate Workflow"),
        template=(
            "Mandate={{ mandate_id }}\n"
            "GrantedBy={{ mandate_granted_by }}\n"
            "TriggerEvt={{ mandate_trigger_event_id }}\n"
            "Summary={{ mandate_summary_file }}\n"
            "Ticket={{ ticket_id }}\n"
            "TicketCtx={{ ticket_context_file }}\n"
        ),
    )
    pjob = PJobConfig(
        metadata=Metadata(code=pjob_code, name="Mandate PJob"),
        spec=PJobSpec(agent="mandate-agent", workflow="mandate-wf"),
    )
    manager.save_config("agent", "mandate-agent", agent.to_dict())
    manager.save_config("workflow", "mandate-wf", wf.to_dict())
    manager.save_config("pjob", pjob_code, pjob.to_dict())


class TestObserveVsAuthorizePermissionIsolation:
    def test_observe_only_thread_records_context_without_triggering_while_authorized_issues_mandate(
        self, isolated_zima_home, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeProc())[1],
        )

        store = TicketStore()
        ticket = store.create_ticket("Cross-PR authorization isolation", ticket_id="tkt_iso")
        # PR #201 is observe-only; PR #202 is authorize
        observe_thread = "github:pr:zhuxixi/zima-blue-cli#201"
        authorize_thread = "github:pr:zhuxixi/zima-blue-cli#202"
        store.link_thread(ticket.ticket_id, observe_thread, mode="observe", linked_by="elling")
        store.link_thread(ticket.ticket_id, authorize_thread, mode="authorize", linked_by="elling")

        route = RouteConfig.create(
            code="cr-route",
            name="CR Route",
            pjob="zima-cr",
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
                payload={"label": "zima:needs-review"},
            ),
            auth=RouteAuth(
                allowed_actors=["elling"],
                scope={"access": "write", "actions": ["code_review"]},
            ),
            variables={
                "repo": "{{ payload.repo }}",
                "pr_number": "{{ payload.pr_number }}",
            },
        )

        handler = make_handler(
            routes=[],
            secret=None,
            route_engine=RouteEngine([route]),
            ticket_store=store,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            host, port = httpd.server_address

            def _send(pr_num: int, actor: str = "elling"):
                body = json.dumps(
                    {
                        "action": "labeled",
                        "label": {"name": "zima:needs-review"},
                        "sender": {"login": actor},
                        "pull_request": {
                            "number": pr_num,
                            "state": "open",
                            "draft": False,
                            "head": {"sha": _SHA},
                            "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                        },
                    }
                ).encode("utf-8")
                conn = HTTPConnection(host, port, timeout=5)
                try:
                    conn.request(
                        "POST", "/webhook", body=body, headers={"Content-Type": "application/json"}
                    )
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            # 1) Event on observe-only thread: recorded in ledger + Ticket context, 0 PJobs, 0 Mandates
            st_obs, body_obs = _send(201, actor="elling")
            assert st_obs == 200
            assert body_obs["triggered"] == []
            assert body_obs["observed_tickets"] == ["tkt_iso"]
            assert calls == []
            assert store.list_mandates(ticket_id="tkt_iso") == []

            # Event IS visible in Ticket cross-thread projection
            proj_after_obs = ThreadProjector().project_ticket("tkt_iso")
            assert proj_after_obs.total_events == 1
            assert proj_after_obs.json_data["events"][0]["thread_key"] == observe_thread

            # Route audit logged observed_only
            obs_audits = RouteAuditStore(read_only=True).list_audits(decision="observed_only")
            assert len(obs_audits) == 1

            # 2) Event on authorize thread: issues immutable Mandate & dispatches PJob with mandate_id/ticket_id
            st_auth, body_auth = _send(202, actor="elling")
            assert st_auth == 200
            assert body_auth["triggered"] == ["zima-cr"]
            assert len(body_auth["mandates"]) == 1
            assert len(calls) == 1

            mandate_id = body_auth["mandates"][0]
            assert f"--set-var=mandate_id={mandate_id}" in calls[0]
            assert "--set-var=ticket_id=tkt_iso" in calls[0]

            mandate = store.get_mandate(mandate_id)
            assert mandate is not None
            assert mandate.ticket_id == "tkt_iso"
            assert mandate.granted_by == "elling"
            assert mandate.thread_key == authorize_thread
            assert mandate.scope["actions"] == ["code_review"]
            assert mandate.scope["repos"] == ["zhuxixi/zima-blue-cli"]
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_observe_mode_route_records_audit_without_dispatching(self, isolated_zima_home):
        obs_route = RouteConfig.create(
            code="obs-only-route",
            name="Observe Only Route",
            pjob="zima-cr",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["elling"], mode="observe"),
        )
        assert obs_route.validate() == []

        ev = EventEnvelope.create(
            event_id="evt_obs_route",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#55",
            actor="elling",
            idempotency_key="idem:obs-route:55",
            occurred_at=now_utc_iso(),
            payload={"repo": "owner/repo", "pr_number": 55},
        )
        evaluation = RouteEngine([obs_route]).evaluate(ev)
        assert evaluation.outcome == "observed"
        assert evaluation.matched == ()
        assert len(evaluation.observed) == 1

        audit_store = RouteAuditStore()
        written = audit_store.record_evaluation(evaluation)
        assert len(written) == 1
        assert written[0].decision == "observed_only"

    def test_ticket_classification_and_mandate_issuance_errors_fail_closed(
        self, isolated_zima_home, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeProc())[1],
        )

        store = TicketStore()
        r1 = RouteConfig.create(
            code="route-one",
            name="Route One",
            pjob="pjob-one",
            priority=10,
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        r2 = RouteConfig.create(
            code="route-two",
            name="Route Two",
            pjob="pjob-two",
            priority=20,
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["elling"]),
        )

        handler = make_handler(
            routes=[],
            secret=None,
            route_engine=RouteEngine([r1, r2]),
            ticket_store=store,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()

        def _send(pr_num: int):
            body = json.dumps(
                {
                    "action": "labeled",
                    "label": {"name": "zima:needs-review"},
                    "sender": {"login": "elling"},
                    "pull_request": {
                        "number": pr_num,
                        "state": "open",
                        "draft": False,
                        "head": {"sha": _SHA},
                        "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                    },
                }
            ).encode("utf-8")
            host, port = httpd.server_address
            conn = HTTPConnection(host, port, timeout=5)
            try:
                conn.request(
                    "POST", "/webhook", body=body, headers={"Content-Type": "application/json"}
                )
                resp = conn.getresponse()
                return resp.status, json.loads(resp.read().decode("utf-8"))
            finally:
                conn.close()

        try:
            # Case 1: classify_thread_subscription raises -> fail closed, 0 dispatches
            with patch.object(
                store,
                "classify_thread_subscription",
                side_effect=RuntimeError("db locked"),
            ):
                st1, body1 = _send(301)
            assert st1 == 200
            assert body1 == {"triggered": [], "error": "ticket_classification_failed"}
            assert calls == []

            # Case 2: ensure_authorized_ticket_and_mandate raises on second route only ->
            # first route mandated + dispatched; second route skipped (never dispatched unmandated)
            orig_ensure = store.ensure_authorized_ticket_and_mandate

            def _fail_second(**kwargs):
                if kwargs.get("route_code") == "route-two":
                    raise RuntimeError("write contention")
                return orig_ensure(**kwargs)

            with patch.object(
                store,
                "ensure_authorized_ticket_and_mandate",
                side_effect=_fail_second,
            ):
                st2, body2 = _send(302)
            assert st2 == 200
            assert body2["triggered"] == ["pjob-one"]
            assert body2["skipped"] == ["route-two"]
            assert body2["reason"] == "mandate_issuance_failed"
            assert len(body2["mandates"]) == 1
            assert len(calls) == 1
            assert f"--set-var=mandate_id={body2['mandates'][0]}" in calls[0]

            # Case 3: list_mandates raises (store unavailable) -> all matched routes skipped
            with patch.object(store, "list_mandates", side_effect=RuntimeError("io error")):
                st3, body3 = _send(303)
            assert st3 == 200
            assert body3["triggered"] == []
            assert body3["skipped"] == ["route-one", "route-two"]
            assert body3["reason"] == "mandate_issuance_failed"
            assert len(calls) == 1
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestExecutorMandateInjectionAndAudit:
    def test_executor_injects_mandate_and_cross_thread_ticket_context_and_records_audit(
        self, isolated_zima_home, monkeypatch
    ):
        manager = ConfigManager()
        _seed_pjob(manager)

        ledger = EventLedger(db_path=get_events_db_path())
        issue_thread = "github:issue:owner/repo#293"
        pr_thread = "github:pr:owner/repo#302"

        ev_issue = EventEnvelope.create(
            event_id="evt_issue_obs",
            source="github",
            event_type="issue.comment",
            thread_key=issue_thread,
            actor="alice",
            idempotency_key="idem:issue:293",
            occurred_at=now_utc_iso(),
            payload={"comment": "Design note from issue #293"},
        )
        ev_pr = EventEnvelope.create(
            event_id="evt_pr_auth",
            source="github",
            event_type="pull_request.labeled",
            thread_key=pr_thread,
            actor="elling",
            idempotency_key="idem:pr:302",
            occurred_at=now_utc_iso(),
            payload={"repo": "owner/repo", "pr_number": 302},
        )
        ledger.record(ev_issue)
        ledger.record(ev_pr)

        store = TicketStore()
        ticket = store.create_ticket("Implement feature #321", ticket_id="tkt_exec")
        store.link_thread(ticket.ticket_id, issue_thread, mode="observe", linked_by="elling")
        store.link_thread(ticket.ticket_id, pr_thread, mode="authorize", linked_by="elling")
        mandate = store.issue_mandate(
            ticket_id=ticket.ticket_id,
            granted_by="elling",
            trigger_event_id="evt_pr_auth",
            thread_key=pr_thread,
            route_code="auth-route",
            target_pjob="mandate-pjob",
            scope={"repos": ["owner/repo"], "access": "write"},
        )

        # Seed stale parent env vars to verify early-return/fresh scrubbing
        monkeypatch.setenv("ZIMA_MANDATE_ID", "mnd_stale_parent")
        monkeypatch.setenv("ZIMA_TICKET_ID", "tkt_stale_parent")

        seen: dict[str, str] = {}

        def fake_run_command(self, command, env, work_dir, timeout, stdin_file=None):
            seen["mandate_id"] = env["ZIMA_MANDATE_ID"]
            seen["ticket_id"] = env["ZIMA_TICKET_ID"]
            seen["mandate_md"] = Path(env["ZIMA_MANDATE_SUMMARY_FILE"]).read_text(encoding="utf-8")
            seen["ticket_md"] = Path(env["ZIMA_TICKET_CONTEXT_FILE"]).read_text(encoding="utf-8")
            seen["prompt"] = stdin_file.read_text(encoding="utf-8") if stdin_file else ""
            return (0, "done", "", 4321)

        executor = PJobExecutor()
        with patch.object(PJobExecutor, "_run_command", fake_run_command):
            result = executor.execute(
                "mandate-pjob",
                overrides=Overrides(
                    variable_values={"mandate_id": mandate.mandate_id, "thread_key": pr_thread}
                ),
                dry_run=False,
                keep_temp=False,
                dedup_off=True,
                execution_id="exec_mnd_01",
            )

        assert result.status == ExecutionStatus.SUCCESS
        assert result.mandate_id == mandate.mandate_id
        assert result.ticket_id == "tkt_exec"
        assert seen["mandate_id"] == mandate.mandate_id
        assert seen["ticket_id"] == "tkt_exec"
        assert "elling" in seen["mandate_md"]
        assert "evt_pr_auth" in seen["mandate_md"]
        # Cross-thread context includes BOTH observe issue thread AND authorize PR thread
        assert "Design note from issue #293" in seen["ticket_md"]
        assert "evt_pr_auth" in seen["ticket_md"]

        # Temp artifacts cleaned up
        assert result.mandate_summary_file is None
        assert result.ticket_context_file is None
        assert result.ticket_context_json_file is None

        # Audit reverse lookup by execution_id resolves trigger_event_id and granted_by
        audit = TicketStore(read_only=True).get_execution_audit("exec_mnd_01")
        assert audit is not None
        assert audit.mandate_id == mandate.mandate_id
        assert audit.ticket_id == "tkt_exec"
        assert audit.trigger_event_id == "evt_pr_auth"
        assert audit.granted_by == "elling"
        assert audit.status == "success"

        # Unrelated run without mandate/ticket must scrub inherited parent ZIMA_MANDATE_*/ZIMA_TICKET_*
        res_clean = executor.execute("mandate-pjob", dry_run=True, keep_temp=True)
        assert "ZIMA_MANDATE_ID" not in res_clean.env
        assert "ZIMA_TICKET_ID" not in res_clean.env


class TestTicketCLI:
    def test_ticket_create_link_list_and_show_cli(self, isolated_zima_home):
        # Read-only empty DB list creates no DB file
        db_path = get_events_db_path()
        res_empty = runner.invoke(app, ["ticket", "list", "--json"])
        assert res_empty.exit_code == 0, res_empty.output
        assert json.loads(res_empty.output) == []
        assert not db_path.exists()

        # Create ticket with initial observe thread
        res_create = runner.invoke(
            app,
            [
                "ticket",
                "create",
                "Ship Epic 309",
                "--id",
                "tkt_cli_1",
                "--thread",
                "github:issue:owner/repo#293",
                "--mode",
                "observe",
                "--json",
            ],
        )
        assert res_create.exit_code == 0, res_create.output
        created = json.loads(res_create.output)
        assert created["ticket_id"] == "tkt_cli_1"
        assert created["threads"][0]["mode"] == "observe"

        # Link second thread in authorize mode
        res_link = runner.invoke(
            app,
            [
                "ticket",
                "link-thread",
                "tkt_cli_1",
                "github:pr:owner/repo#302",
                "--mode",
                "authorize",
                "--by",
                "elling",
                "--json",
            ],
        )
        assert res_link.exit_code == 0, res_link.output
        linked = json.loads(res_link.output)
        assert linked["mode"] == "authorize"
        assert linked["linked_by"] == "elling"

        # List & Show (human + json + --context)
        res_list = runner.invoke(app, ["ticket", "list"])
        assert res_list.exit_code == 0
        assert "tkt_cli_1" in res_list.output

        res_show_json = runner.invoke(app, ["ticket", "show", "tkt_cli_1", "--json"])
        assert res_show_json.exit_code == 0, res_show_json.output
        shown = json.loads(res_show_json.output)
        assert len(shown["threads"]) == 2

        # Record a Mandate + running->success lifecycle transitions for one execution_id
        store = TicketStore()
        mandate = store.issue_mandate(
            ticket_id="tkt_cli_1",
            granted_by="elling",
            trigger_event_id="evt_cli_1",
            thread_key="github:pr:owner/repo#302",
            route_code="auth-route",
            target_pjob="cli-pjob",
        )
        store.record_execution(
            mandate_id=mandate.mandate_id,
            pjob_code="cli-pjob",
            execution_id="exec_cli_01",
            status="running",
        )
        store.record_execution(
            mandate_id=mandate.mandate_id,
            pjob_code="cli-pjob",
            execution_id="exec_cli_01",
            status="success",
        )

        # Full append-only trail still available by default; latest_only collapses per execution
        assert len(store.list_execution_audits(ticket_id="tkt_cli_1")) == 2
        collapsed = store.list_execution_audits(ticket_id="tkt_cli_1", latest_only=True)
        assert len(collapsed) == 1
        assert collapsed[0].status == "success"

        # Human `ticket show` renders literal [observe]/[authorize] and 1 collapsed execution
        res_show_human = runner.invoke(app, ["ticket", "show", "tkt_cli_1"])
        assert res_show_human.exit_code == 0, res_show_human.output
        assert "[observe]" in res_show_human.output
        assert "[authorize]" in res_show_human.output
        assert "Mandate Executions (1):" in res_show_human.output
        assert "status=success" in res_show_human.output
        assert "status=running" not in res_show_human.output

        res_ctx = runner.invoke(app, ["ticket", "show", "tkt_cli_1", "--context", "--format", "md"])
        assert res_ctx.exit_code == 0, res_ctx.output
        assert "# Ticket Context: `tkt_cli_1`" in res_ctx.output

        # Invalid options fail cleanly
        assert runner.invoke(app, ["ticket", "show", "tkt_missing"]).exit_code == 1
        assert (
            runner.invoke(
                app, ["ticket", "link-thread", "tkt_cli_1", "t1", "--mode", "invalid"]
            ).exit_code
            == 1
        )
