"""Headless Textual Pilot integration tests for `ZimaObserveApp` (#348).

Uses Textual's built-in headless test driver (`app.run_test()`) via stdlib
`asyncio.run()` so no visible GUI window is ever opened.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import pytest
from rich.text import Text
from typer.testing import CliRunner

pytest.importorskip("textual")
from textual.widgets import DataTable, Static, TabbedContent  # noqa: E402

from zima.cli import app as cli_app  # noqa: E402
from zima.config.manager import ConfigManager  # noqa: E402
from zima.events.envelope import EventEnvelope, now_utc_iso  # noqa: E402
from zima.events.ledger import EventLedger, get_events_db_path  # noqa: E402
from zima.execution.history import ExecutionHistory  # noqa: E402
from zima.models.route import RouteAuth, RouteConfig, RouteMatch  # noqa: E402
from zima.observe.service import ReadOnlyObserver  # noqa: E402
from zima.queue.store import DispatchQueueStore  # noqa: E402
from zima.serve.process import GatewayStatus  # noqa: E402
from zima.tickets.store import TicketStore  # noqa: E402
from zima.tui.app import ZimaObserveApp  # noqa: E402

pytestmark = pytest.mark.integration
cli_runner = CliRunner()


def _static_plain(tui: ZimaObserveApp, selector: str) -> str:
    """Extract rendered plain text from a Textual Static widget."""
    widget = tui.query_one(selector, Static)
    rendered = widget.render()
    if isinstance(rendered, Text):
        return rendered.plain
    return str(rendered)


class TestTuiNavigationAndStates:
    def test_empty_zima_home_zero_side_effects_and_navigation(self, tmp_path):
        empty_home = tmp_path / "completely-empty-zima"
        empty_home.mkdir()

        observer = ReadOnlyObserver(
            zima_home=empty_home,
            port=19876,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=19876
            ),
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, refresh_interval=0, auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                status_text = _static_plain(tui, "#status-bar")
                assert "[READ-ONLY]" in status_text
                assert "OFFLINE" in status_text

                gw_text = _static_plain(tui, "#gateway-overview")
                assert "OFFLINE" in gw_text
                assert "zero-side-effect mode" in gw_text

                # Keyboard tab navigation: 2 -> Events, 3 -> Tickets, 4 -> Queue, 1 -> Gateway
                tabs = tui.query_one("#main-tabs", TabbedContent)
                await pilot.press("2")
                await pilot.pause()
                assert tabs.active == "tab-events"
                assert "No events.db found" in _static_plain(tui, "#route-debug-detail")

                await pilot.press("3")
                await pilot.pause()
                assert tabs.active == "tab-tickets"
                assert "No events.db found" in _static_plain(tui, "#ticket-detail")

                await pilot.press("4")
                await pilot.pause()
                assert tabs.active == "tab-queue"
                assert "pending=0" in _static_plain(tui, "#queue-summary-box")

                # Pause toggle & manual refresh
                await pilot.press("p")
                await pilot.pause()
                assert "PAUSED" in _static_plain(tui, "#status-bar")

                await pilot.press("r")
                await pilot.pause()

                await pilot.press("1")
                await pilot.pause()
                assert tabs.active == "tab-gateway"

                await pilot.press("q")

        asyncio.run(_scenario())

        # Strict zero-side-effect invariant: no events.db and no configs/routes created
        assert not (empty_home / "events.db").exists()
        assert not (empty_home / "configs" / "routes").exists()

    def test_gateway_online_and_unreachable_states(self, tmp_path):
        home = tmp_path / "gw-states"
        home.mkdir()

        def online_status(**_kw) -> GatewayStatus:
            return GatewayStatus(
                running=True,
                host="127.0.0.1",
                port=8765,
                pid=24680,
                health={
                    "status": "ok",
                    "service": "zima-serve",
                    "pid": 24680,
                    "version": "0.11.0",
                    "uptime_seconds": 7205,
                    "webhook_enabled": True,
                    "routes_count": 11,
                    "smee": {
                        "enabled": True,
                        "status": "connected",
                        "last_activity_age_seconds": 3,
                    },
                    "queue": {
                        "enabled": True,
                        "running": True,
                        "max_concurrency": 2,
                        "in_process_active": 1,
                    },
                },
            )

        async def _check_online() -> None:
            observer = ReadOnlyObserver(zima_home=home, gateway_status_fn=online_status)
            tui = ZimaObserveApp(observer, refresh_interval=2.0, auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()
                assert "ONLINE :8765 (PID 24680)" in _static_plain(tui, "#status-bar")
                gw_text = _static_plain(tui, "#gateway-overview")
                assert "11 active gateway route(s)" in gw_text
                assert "connected" in gw_text
                await pilot.press("q")

        async def _check_unreachable() -> None:
            observer = ReadOnlyObserver(
                zima_home=home,
                gateway_status_fn=lambda **_kw: GatewayStatus(
                    running=False, host="127.0.0.1", port=8765, unreachable_pid=55555
                ),
            )
            tui = ZimaObserveApp(observer, refresh_interval=0, auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()
                assert "UNREACHABLE :8765 (PID 55555)" in _static_plain(tui, "#status-bar")
                await pilot.press("q")

        asyncio.run(_check_online())
        asyncio.run(_check_unreachable())


class TestTuiRouteDebugger:
    def test_route_debugger_matches_zima_route_test_and_preserves_brackets(
        self, isolated_zima_home: Path
    ):
        db_path = get_events_db_path(isolated_zima_home)
        ledger = EventLedger(db_path=db_path)

        matched_ev = EventEnvelope.create(
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:zhuxixi/zima-blue-cli#348",
            actor="elling",
            idempotency_key="gh:348:ok",
            occurred_at=now_utc_iso(),
            payload={
                "repo": "zhuxixi/zima-blue-cli",
                "pr_number": 348,
                "note": "[red]literal-brackets[/red] ghp_1234567890abcdefghij123456",
            },
        )
        denied_ev = EventEnvelope.create(
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:zhuxixi/zima-blue-cli#349",
            actor="untrusted-bot",
            idempotency_key="gh:349:deny",
            occurred_at=now_utc_iso(),
            payload={"repo": "zhuxixi/zima-blue-cli", "pr_number": 349},
        )
        ledger.record(matched_ev)
        ledger.record(denied_ev)

        manager = ConfigManager()
        route = RouteConfig.create(
            code="cr-zima",
            name="CR Zima",
            pjob="zima-cr",
            priority=10,
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
            ),
            auth=RouteAuth(allowed_actors=["elling"]),
            variables={"repo": "{{ payload.repo }}", "pr_number": "{{ payload.pr_number }}"},
        )
        manager.save_config("route", "cr-zima", route.to_dict())

        # Ground truth from `zima route test <event_id> --json`
        cli_matched = cli_runner.invoke(cli_app, ["route", "test", matched_ev.event_id, "--json"])
        assert cli_matched.exit_code == 0
        expected_matched = json.loads(cli_matched.output)

        cli_denied = cli_runner.invoke(cli_app, ["route", "test", denied_ev.event_id, "--json"])
        assert cli_denied.exit_code == 0
        expected_denied = json.loads(cli_denied.output)

        observer = ReadOnlyObserver(
            zima_home=isolated_zima_home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, initial_tab="events", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                # Filter to the matched event via '/' interactive filter
                await pilot.press("slash")
                for ch in "actor:elling":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()

                assert tui._last_route_debug is not None
                assert tui._last_route_debug.outcome == expected_matched["outcome"] == "matched"
                assert [m.route_code for m in tui._last_route_debug.matched] == [
                    m["route_code"] for m in expected_matched["matched"]
                ]
                assert (
                    tui._last_route_debug.matched[0].variables
                    == expected_matched["matched"][0]["variables"]
                )

                detail_text = _static_plain(tui, "#route-debug-detail")
                assert "MATCHED" in detail_text
                assert "cr-zima" in detail_text
                assert "zima-cr" in detail_text
                # Markup safety & secret redaction
                assert "[red]literal-brackets[/red]" in detail_text
                assert "[REDACTED]" in detail_text
                assert "ghp_1234567890abcdefghij123456" not in detail_text

                # Clear filter and filter to denied event
                await pilot.press("c")
                await pilot.pause()
                await pilot.press("slash")
                for ch in "actor:untrusted-bot":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()

                assert tui._last_route_debug is not None
                assert tui._last_route_debug.outcome == expected_denied["outcome"] == "denied"
                denied_text = _static_plain(tui, "#route-debug-detail")
                assert "DENIED" in denied_text
                assert "not in allowedActors" in denied_text
                await pilot.press("q")

        asyncio.run(_scenario())


class TestTuiTicketsProjection:
    def test_tickets_projection_renders_literal_brackets_mandate_and_redacted_text(
        self, isolated_zima_home: Path
    ):
        db_path = get_events_db_path(isolated_zima_home)
        ledger = EventLedger(db_path=db_path)

        obs_thread = "webhook:topic:ops-alerts:inc-99"
        auth_thread = "github:pr:zhuxixi/zima-blue-cli#348"
        ev = EventEnvelope.create(
            source="generic-webhook",
            event_type="alert.created",
            thread_key=obs_thread,
            actor="ops-bot",
            idempotency_key="ops:inc-99:1",
            occurred_at=now_utc_iso(),
            payload={
                "text": "Alert with token ghp_1234567890abcdefghij123456 and api_key=supersecret999"
            },
        )
        ledger.record(ev)

        store = TicketStore(db_path=db_path)
        ticket = store.create_ticket("Prod Alert Triage [brackets]", ticket_id="tkt_tui99")
        store.link_thread(ticket.ticket_id, obs_thread, mode="observe", linked_by="cli")
        store.link_thread(ticket.ticket_id, auth_thread, mode="authorize", linked_by="elling")
        mandate = store.issue_mandate(
            ticket_id=ticket.ticket_id,
            granted_by="elling",
            trigger_event_id=ev.event_id,
            thread_key=auth_thread,
            route_code="cr-zima",
            target_pjob="zima-cr",
            scope={"access": "write"},
        )
        store.record_execution(
            mandate_id=mandate.mandate_id,
            pjob_code="zima-cr",
            execution_id="exec777",
            status="running",
        )
        store.record_execution(
            mandate_id=mandate.mandate_id,
            pjob_code="zima-cr",
            execution_id="exec777",
            status="success",
        )

        observer = ReadOnlyObserver(
            zima_home=isolated_zima_home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, initial_tab="tickets", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                text = _static_plain(tui, "#ticket-detail")
                # Literal [observe] / [authorize] badges must NEVER be swallowed by Rich markup!
                assert "[observe]" in text
                assert "[authorize]" in text
                assert "[brackets]" in text
                assert mandate.mandate_id in text
                assert "exec=exec777" in text
                assert "status=success" in text
                assert "status=running" not in text  # collapsed via latest_only=True
                assert "[REDACTED]" in text
                assert "ghp_1234567890abcdefghij123456" not in text
                assert "supersecret999" not in text

                # Toggle projection-only mode via 't' and toggle back
                await pilot.press("t")
                await pilot.pause()
                proj_only = _static_plain(tui, "#ticket-detail")
                assert "Projection Only" in proj_only
                assert "[REDACTED]" in proj_only
                assert "Immutable Mandates" not in proj_only

                await pilot.press("t")
                await pilot.pause()
                assert "Overview + Projection" in _static_plain(tui, "#ticket-detail")
                await pilot.press("q")

        asyncio.run(_scenario())


class TestTuiQueueAndPjobs:
    def test_queue_and_pjobs_panel_renders_counts_locks_and_redacted_logs(
        self, isolated_zima_home: Path
    ):
        db_path = get_events_db_path(isolated_zima_home)
        q_store = DispatchQueueStore(db_path=db_path)
        t_run = q_store.enqueue(thread_key="github:pr:owner/repo#10", pjob_code="zima-cr")
        q_store.claim_next_batch(max_concurrency=4)
        # Same thread stays pending due to per-thread serialization lock
        q_store.enqueue(thread_key="github:pr:owner/repo#10", pjob_code="zima-cr")
        t_dl = q_store.enqueue(
            thread_key="github:pr:owner/repo#12", pjob_code="zima-cr", max_attempts=1
        )
        q_store.claim_next_batch(max_concurrency=4)
        q_store.requeue_or_dead_letter(t_dl.task_id, error="spawn boom", backoff_seconds=0)

        log_file = isolated_zima_home / "logs" / "background" / "zima-cr-live0001.log"
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            "Starting review...\nAuthorization: Bearer top_secret_bearer_token_42\nDone!\n",
            encoding="utf-8",
        )

        hist = ExecutionHistory(zima_home=isolated_zima_home)
        hist.write_runtime_state(
            "zima-cr",
            "live0001",
            {
                "execution_id": "live0001",
                "pjob_code": "zima-cr",
                "status": "running",
                "pid": os.getpid(),
                "started_at": now_utc_iso(),
                "log_path": str(log_file),
                "agent": "kimi",
                "workflow": "cr-wf",
            },
        )

        def online_with_queue(**_kw) -> GatewayStatus:
            return GatewayStatus(
                running=True,
                host="127.0.0.1",
                port=8765,
                pid=os.getpid(),
                health={
                    "status": "ok",
                    "service": "zima-serve",
                    "pid": os.getpid(),
                    "version": "0.11.0",
                    "routes_count": 1,
                    "queue": {"enabled": True, "running": True, "max_concurrency": 4},
                },
            )

        observer = ReadOnlyObserver(
            zima_home=isolated_zima_home,
            gateway_status_fn=online_with_queue,
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, initial_tab="queue", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                summary = _static_plain(tui, "#queue-summary-box")
                assert "Slots: 1/4" in summary
                assert "pending=1" in summary
                assert "running=1" in summary
                assert "dead_letter=1" in summary
                assert t_run.thread_key in summary

                log_detail = _static_plain(tui, "#queue-log-detail")
                assert "zima-cr / live0001" in log_detail
                assert "Starting review..." in log_detail
                assert "Bearer [REDACTED]" in log_detail
                assert "top_secret_bearer_token_42" not in log_detail

                # Selecting a Queue Task must survive subsequent refreshes (no hijack back to PJob)
                tui._handle_table_selection("queue-tasks-table", t_run.task_id)
                await pilot.pause()
                assert "Dispatch Queue Task" in _static_plain(tui, "#queue-log-detail")
                assert t_run.task_id in _static_plain(tui, "#queue-log-detail")

                tui.refresh_all()
                await pilot.pause()
                assert "Dispatch Queue Task" in _static_plain(tui, "#queue-log-detail")
                assert t_run.task_id in _static_plain(tui, "#queue-log-detail")
                await pilot.press("q")

        asyncio.run(_scenario())

    def test_stale_background_bundle_does_not_overwrite_newer_filter_and_duplicate_pjobs_safe(
        self, isolated_zima_home: Path
    ):
        db_path = get_events_db_path(isolated_zima_home)
        ledger = EventLedger(db_path=db_path)
        for idx, actor in enumerate(("alice", "bob")):
            ledger.record(
                EventEnvelope.create(
                    source="github",
                    event_type="pull_request.labeled",
                    thread_key=f"github:pr:owner/repo#{idx + 1}",
                    actor=actor,
                    idempotency_key=f"gh:race:{idx}",
                    occurred_at=now_utc_iso(),
                    payload={"repo": "owner/repo", "pr_number": idx + 1},
                )
            )

        # Plant two JSON files with identical (pjob_code, execution_id) to ensure no DuplicateKey crash
        pdir = isolated_zima_home / "history" / "pjobs" / "dup-job"
        pdir.mkdir(parents=True, exist_ok=True)
        dup_rec = json.dumps(
            {
                "execution_id": "same-id",
                "pjob_code": "dup-job",
                "status": "success",
                "started_at": "2026-12-27T00:00:00Z",
            }
        )
        (pdir / "a.json").write_text(dup_rec, encoding="utf-8")
        (pdir / "b.json").write_text(dup_rec, encoding="utf-8")

        observer = ReadOnlyObserver(
            zima_home=isolated_zima_home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, initial_tab="events", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                # Capture a stale unfiltered background bundle BEFORE the user filters
                stale_bundle = tui._collect_refresh_bundle(tui._capture_filter_snapshot())
                assert len(stale_bundle.events) == 2

                await pilot.press("slash")
                for ch in "actor:alice":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()
                assert len(tui._events) == 1
                assert tui._events[0].actor == "alice"

                # Applying the stale background bundle must be silently ignored
                tui._apply_refresh_bundle(stale_bundle, from_background=True)
                await pilot.pause()
                assert len(tui._events) == 1
                assert tui._events[0].actor == "alice"

                # Duplicate PJob keys loaded cleanly without DuplicateKey
                assert tui.query_one("#pjobs-table", DataTable).row_count == 2
                await pilot.press("q")

        asyncio.run(_scenario())

    def test_keystroke_filtering_does_not_trigger_synchronous_observer_scans(
        self, isolated_zima_home: Path, monkeypatch
    ):
        db_path = get_events_db_path(isolated_zima_home)
        ledger = EventLedger(db_path=db_path)
        ledger.record(
            EventEnvelope.create(
                source="github",
                event_type="pull_request.labeled",
                thread_key="github:pr:owner/repo#50",
                actor="elling",
                idempotency_key="gh:keystroke:50",
                occurred_at=now_utc_iso(),
                payload={"repo": "owner/repo", "pr_number": 50},
            )
        )
        t_store = TicketStore(db_path=db_path)
        t_store.create_ticket("Alpha ticket", ticket_id="tkt_alpha")
        t_store.create_ticket("Beta ticket", ticket_id="tkt_beta")

        q_store = DispatchQueueStore(db_path=db_path)
        q_store.enqueue(thread_key="github:pr:owner/repo#50", pjob_code="alpha-job")
        q_store.enqueue(thread_key="github:pr:owner/repo#51", pjob_code="beta-job")

        hist = ExecutionHistory(zima_home=isolated_zima_home)
        hist.write_runtime_state(
            "alpha-job",
            "ex-a",
            {
                "execution_id": "ex-a",
                "pjob_code": "alpha-job",
                "status": "success",
                "started_at": now_utc_iso(),
            },
        )
        hist.write_runtime_state(
            "beta-job",
            "ex-b",
            {
                "execution_id": "ex-b",
                "pjob_code": "beta-job",
                "status": "success",
                "started_at": now_utc_iso(),
            },
        )

        observer = ReadOnlyObserver(
            zima_home=isolated_zima_home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        async def _scenario() -> None:
            tui = ZimaObserveApp(observer, initial_tab="queue", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()

                scan_calls: list[str] = []
                monkeypatch.setattr(
                    observer,
                    "get_queue_and_jobs_snapshot",
                    lambda **_kw: scan_calls.append("queue"),
                )
                monkeypatch.setattr(
                    observer,
                    "list_events",
                    lambda *_a, **_kw: scan_calls.append("events"),
                )
                monkeypatch.setattr(
                    observer,
                    "list_tickets",
                    lambda *_a, **_kw: scan_calls.append("tickets"),
                )

                # Type in Queue filter -> must filter cached snapshot with ZERO disk/SQLite scans
                await pilot.press("slash")
                for ch in "alpha":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()
                assert [t.pjob_code for t in tui._queue_tasks] == ["alpha-job"]
                assert [j.pjob_code for j in tui._pjobs] == ["alpha-job"]

                # Type in Tickets filter -> ZERO scans
                await pilot.press("3")
                await pilot.pause()
                await pilot.press("slash")
                for ch in "beta":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()
                assert [t.ticket_id for t in tui._tickets] == ["tkt_beta"]

                # Type in Events filter -> ZERO scans
                await pilot.press("2")
                await pilot.pause()
                await pilot.press("slash")
                for ch in "elling":
                    await pilot.press(ch)
                await pilot.press("enter")
                await pilot.pause()
                assert len(tui._events) == 1

                assert scan_calls == []
                await pilot.press("q")

        asyncio.run(_scenario())


class TestTuiInstalledPluginsDisplay:
    def test_gateway_panel_renders_installed_plugins_and_corrupt_registry_alert(
        self, tmp_path: Path
    ):
        import subprocess

        from zima.plugins.installer import install_plugin
        from zima.plugins.scaffold import init_plugin_repo

        home = tmp_path / "tui-plugins-home"
        repo = tmp_path / "repo-jira"
        init_plugin_repo("jira-ops", plugin_type="pull-cli", target_dir=repo, init_git=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        outcome = install_plugin(str(repo), plugins_dir=home / "plugins")

        observer = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        async def _scenario_valid() -> None:
            tui = ZimaObserveApp(observer, initial_tab="gateway", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()
                overview = _static_plain(tui, "#gateway-overview")
                assert "1 installed" in overview
                assert "jira-ops" in overview
                assert "pull-source" in overview
                assert outcome.record.short_sha in overview
                await pilot.press("q")

        asyncio.run(_scenario_valid())
        assert not get_events_db_path(home).exists()

        # Corrupt installed.json renders alert without crashing TUI
        (home / "plugins" / "installed.json").write_text("{broken", encoding="utf-8")

        async def _scenario_corrupt() -> None:
            tui = ZimaObserveApp(observer, initial_tab="gateway", auto_refresh=False)
            async with tui.run_test(size=(140, 42)) as pilot:
                await pilot.pause()
                overview = _static_plain(tui, "#gateway-overview")
                assert "registry error" in overview
                await pilot.press("q")

        asyncio.run(_scenario_corrupt())
