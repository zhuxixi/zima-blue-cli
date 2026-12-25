"""Integration tests for `zima route` CLI and webhook RouteEngine/audit integration (#319)."""

from __future__ import annotations

import json
import sys
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.events.ledger import EventLedger
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.webhook import server as wh_server
from zima.webhook.server import make_handler

pytestmark = pytest.mark.integration

_SHA = "abcdef1234567890abcdef1234567890abcdef12"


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


class TestRouteCliCommands:
    def test_route_list_show_validate_and_test_explanations(self, isolated_zima_home):
        manager = ConfigManager()
        r_cr = RouteConfig.create(
            code="zima-cr-route",
            name="Zima CR",
            pjob="zima-cr",
            priority=10,
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
                payload={"label": "zima:needs-review"},
            ),
            auth=RouteAuth(allowed_actors=["elling"]),
            variables={"repo": "{{ payload.repo }}", "pr_number": "{{ payload.pr_number }}"},
        )
        manager.save_config("route", "zima-cr-route", r_cr.to_dict())

        ledger = EventLedger()
        ev_ok = EventEnvelope.create(
            event_id="evt_ok",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:zhuxixi/zima-blue-cli#10",
            actor="elling",
            idempotency_key=f"github:pr_labeled:zhuxixi/zima-blue-cli#10@{_SHA}",
            occurred_at=now_utc_iso(),
            payload={
                "repo": "zhuxixi/zima-blue-cli",
                "pr_number": 10,
                "head_sha": _SHA,
                "label": "zima:needs-review",
            },
        )
        ev_denied = EventEnvelope.create(
            event_id="evt_denied",
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:zhuxixi/zima-blue-cli#11",
            actor="stranger",
            idempotency_key=f"github:pr_labeled:zhuxixi/zima-blue-cli#11@{_SHA}",
            occurred_at=now_utc_iso(),
            payload={
                "repo": "zhuxixi/zima-blue-cli",
                "pr_number": 11,
                "head_sha": _SHA,
                "label": "zima:needs-review",
            },
        )
        ledger.record(ev_ok)
        ledger.record(ev_denied)

        runner = CliRunner()
        assert runner.invoke(app, ["route", "list"]).exit_code == 0
        list_json = runner.invoke(app, ["route", "list", "--json"])
        assert list_json.exit_code == 0
        assert json.loads(list_json.output)[0]["metadata"]["code"] == "zima-cr-route"

        assert runner.invoke(app, ["route", "show", "zima-cr-route"]).exit_code == 0
        assert runner.invoke(app, ["route", "validate"]).exit_code == 0

        # Offline dry-run for authorized event -> MATCHED
        res_ok = runner.invoke(app, ["route", "test", "evt_ok", "--json"])
        assert res_ok.exit_code == 0, res_ok.output
        data_ok = json.loads(res_ok.output)
        assert data_ok["outcome"] == "matched"
        assert data_ok["matched"][0]["pjob_code"] == "zima-cr"
        assert data_ok["matched"][0]["variables"] == {
            "repo": "zhuxixi/zima-blue-cli",
            "pr_number": "10",
        }

        # Offline dry-run for unauthorized actor -> DENIED with clear explanation
        res_denied = runner.invoke(app, ["route", "test", "evt_denied", "--json"])
        assert res_denied.exit_code == 0, res_denied.output
        data_denied = json.loads(res_denied.output)
        assert data_denied["outcome"] == "denied"
        assert data_denied["matched"] == []
        assert "not in allowedActors" in data_denied["denied"][0]["reason"]

        # Human-readable output
        res_text = runner.invoke(app, ["route", "test", "evt_denied"])
        assert res_text.exit_code == 0
        normalized_text = " ".join(res_text.output.split())
        assert "DENIED" in normalized_text
        assert "not in allowedActors" in normalized_text

        # Human-readable matched + filtered --route output
        res_ok_text = runner.invoke(app, ["route", "test", "evt_ok", "--route", "zima-cr-route"])
        assert res_ok_text.exit_code == 0
        assert "MATCHED" in res_ok_text.output

        # Dry-run must NOT write to route_audits
        assert RouteAuditStore(read_only=True).list_audits() == []

        # Legacy CLI simulation via --pjob/--repo
        res_legacy = runner.invoke(
            app,
            [
                "route",
                "test",
                "evt_denied",
                "--pjob",
                "zima-cr",
                "--repo",
                "zhuxixi/zima-blue-cli",
                "--json",
            ],
        )
        assert res_legacy.exit_code == 0, res_legacy.output
        assert json.loads(res_legacy.output)["outcome"] == "matched"

        # Error handling for missing event, invalid route, and bad flag combos
        assert runner.invoke(app, ["route", "test", "evt_missing"]).exit_code == 1
        assert runner.invoke(app, ["route", "show", "missing"]).exit_code == 1
        assert runner.invoke(app, ["route", "validate", "missing"]).exit_code == 1
        assert (
            runner.invoke(
                app, ["route", "test", "evt_ok", "--route", "zima-cr-route", "--pjob", "a"]
            ).exit_code
            == 1
        )
        assert (
            runner.invoke(app, ["route", "test", "evt_ok", "--repo", "owner/repo"]).exit_code == 1
        )
        assert (
            runner.invoke(
                app,
                ["route", "test", "evt_ok", "--pjob", "a", "--pjob", "b", "--repo", "o/r"],
            ).exit_code
            == 1
        )

    def test_route_cli_handles_corrupt_and_malformed_yaml_gracefully(self, isolated_zima_home):
        manager = ConfigManager()
        routes_dir = manager.config_dir / "routes"
        routes_dir.mkdir(parents=True, exist_ok=True)

        # Case 1: Only corrupt / unparseable YAML exists -> validate MUST fail (not "No routes configured")
        bad_syntax = routes_dir / "broken-syntax.yaml"
        bad_syntax.write_text("apiVersion: zima.io/v1\nspec: [unclosed\n", encoding="utf-8")

        runner = CliRunner()
        res_val_only_bad = runner.invoke(app, ["route", "validate"])
        assert res_val_only_bad.exit_code == 1
        assert "broken-syntax" in res_val_only_bad.output
        assert "No routes configured" not in res_val_only_bad.output

        res_list_only_bad = runner.invoke(app, ["route", "list"])
        assert res_list_only_bad.exit_code == 0
        assert "broken-syntax" in res_list_only_bad.output
        assert "No valid routes loaded" in res_list_only_bad.output

        # Case 2: Add a structurally malformed YAML (`match: github` string -> TypeError in from_dict)
        # AND a valid route alongside both broken files.
        bad_struct = routes_dir / "broken-struct.yaml"
        bad_struct.write_text(
            "apiVersion: zima.io/v1\nkind: Route\nmetadata:\n  code: broken-struct\n"
            "  name: Broken Struct\nspec:\n  match: github\n",
            encoding="utf-8",
        )
        valid_route = RouteConfig.create(
            code="good-route",
            name="Good Route",
            pjob="zima-cr",
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        manager.save_config("route", "good-route", valid_route.to_dict())

        # `list` warns and skips broken files while still showing the valid route (no traceback)
        res_list = runner.invoke(app, ["route", "list"])
        assert res_list.exit_code == 0, res_list.output
        assert "good-route" in res_list.output
        assert "broken-syntax" in res_list.output
        assert "broken-struct" in res_list.output

        res_list_json = runner.invoke(app, ["route", "list", "--json"])
        assert res_list_json.exit_code == 0, res_list_json.output
        parsed_list = json.loads(res_list_json.stdout)
        assert [r["metadata"]["code"] for r in parsed_list] == ["good-route"]

        # `show` reports friendly error with exit code 1 (no traceback)
        for bad_code in ("broken-syntax", "broken-struct"):
            res_show = runner.invoke(app, ["route", "show", bad_code])
            assert res_show.exit_code == 1
            assert res_show.exception is None or isinstance(res_show.exception, SystemExit)
            assert f"Failed to load route '{bad_code}'" in res_show.output

        # `validate` (single & all) reports friendly failure with exit code 1 (no traceback)
        for bad_code in ("broken-syntax", "broken-struct"):
            res_val_one = runner.invoke(app, ["route", "validate", bad_code])
            assert res_val_one.exit_code == 1
            assert res_val_one.exception is None or isinstance(res_val_one.exception, SystemExit)
            assert bad_code in res_val_one.output

        res_val_all = runner.invoke(app, ["route", "validate"])
        assert res_val_all.exit_code == 1
        assert "broken-syntax" in res_val_all.output
        assert "broken-struct" in res_val_all.output
        assert "good-route" in res_val_all.output

        # `test` (all routes) warns/skips broken files and evaluates the valid route cleanly
        ledger = EventLedger()
        ledger.record(
            EventEnvelope.create(
                event_id="evt_mixed",
                source="github",
                event_type="pull_request.labeled",
                thread_key="github:pr:zhuxixi/zima-blue-cli#22",
                actor="elling",
                idempotency_key=f"github:pr_labeled:zhuxixi/zima-blue-cli#22@{_SHA}",
                occurred_at=now_utc_iso(),
                payload={"repo": "zhuxixi/zima-blue-cli", "pr_number": 22},
            )
        )
        res_test_all = runner.invoke(app, ["route", "test", "evt_mixed", "--json"])
        assert res_test_all.exit_code == 0, res_test_all.output
        data_mixed = json.loads(res_test_all.stdout)
        assert data_mixed["outcome"] == "matched"
        assert data_mixed["matched"][0]["route_code"] == "good-route"

        # `test --route broken-struct` explicitly requested -> friendly error with exit code 1
        res_test_bad = runner.invoke(
            app, ["route", "test", "evt_mixed", "--route", "broken-struct"]
        )
        assert res_test_bad.exit_code == 1
        assert res_test_bad.exception is None or isinstance(res_test_bad.exception, SystemExit)
        assert "Failed to load route 'broken-struct'" in res_test_bad.output


class TestWebhookWithRouteEngineAndAudit:
    def test_webhook_enforces_actor_allowlist_and_records_audit(
        self, isolated_zima_home, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeProc())[1],
        )

        route = RouteConfig.create(
            code="strict-cr",
            name="Strict CR",
            pjob="zima-cr",
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
                payload={"label": "zima:needs-review"},
            ),
            auth=RouteAuth(allowed_actors=["elling"]),
            variables={
                "repo": "{{ payload.repo }}",
                "pr_number": "{{ payload.pr_number }}",
                "pr": "{{ payload.pr_number }}",
                "head_sha": "{{ payload.head_sha }}",
            },
        )
        handler = make_handler(
            routes=[],
            secret=None,
            route_engine=RouteEngine([route]),
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            host, port = httpd.server_address

            def _send(sender_login: str, pr_num: int):
                body = json.dumps(
                    {
                        "action": "labeled",
                        "label": {"name": "zima:needs-review"},
                        "sender": {"login": sender_login},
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

            # Unauthorized actor -> fail-closed (0 spawns, denied reported, audited in events.db)
            status_bad, body_bad = _send("outsider", 100)
            assert status_bad == 200
            assert body_bad == {"triggered": [], "denied": ["strict-cr"]}
            assert calls == []

            # Authorized actor -> spawned with exact variables, audited as matched
            status_ok, body_ok = _send("elling", 101)
            assert status_ok == 200
            assert body_ok == {"triggered": ["zima-cr"], "statuses": {"zima-cr": "ok"}}
            assert len(calls) == 1
            assert calls[0][:6] == [sys.executable, "-m", "zima", "pjob", "run", "zima-cr"]
            assert "--set-var=repo=zhuxixi/zima-blue-cli" in calls[0]
            assert "--set-var=pr_number=101" in calls[0]
        finally:
            httpd.shutdown()
            httpd.server_close()

        audits = RouteAuditStore(read_only=True).list_audits()
        assert len(audits) == 2
        decisions = {a.actor: a.decision for a in audits}
        assert decisions == {"outsider": "denied_actor", "elling": "matched"}
