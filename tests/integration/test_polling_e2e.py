"""End-to-end integration tests for Pull polling inside `zima serve` (#350).

Verifies the full closed loop in an isolated ZIMA_HOME:
timed polling (Python file-jsonl + cross-language CLI) -> EventLedger persistence ->
RouteEngine fail-closed actor auth & Mandate issuance -> DispatchWorker per-thread
serialized execution -> restart cursor resume & idempotent deduplication ->
single-source failure backoff isolation without blocking healthy sources or /health / /shutdown ->
ReadOnlyObserver integration.
"""

from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Any

from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.models.source import SourceConfig
from zima.observe.service import ReadOnlyObserver
from zima.queue.dispatcher import DispatchWorker, LaunchedTask
from zima.queue.store import DispatchQueueStore, DispatchTask
from zima.router.audit import RouteAuditStore
from zima.serve.process import http_health_check, http_shutdown
from zima.serve.runtime import GatewayConfig, run_gateway
from zima.sources.cursor_store import SourceCursorStore
from zima.tickets.store import TicketStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_until(predicate, *, timeout: float = 10.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class _FakeSpawnController:
    """In-process fake PJob spawner tracking serialized execution and invocation counts."""

    def __init__(self, *, run_duration: float = 0.08) -> None:
        self._lock = threading.Lock()
        self._run_duration = run_duration
        self.calls: list[dict[str, Any]] = []
        self.active_by_thread: dict[str, int] = {}
        self.max_concurrency_per_thread: dict[str, int] = {}

    def launch(self, task: DispatchTask) -> LaunchedTask:
        done = threading.Event()
        thread_key = task.thread_key
        with self._lock:
            self.calls.append(
                {
                    "pjob_code": task.pjob_code,
                    "variables": dict(task.variables),
                    "task_id": task.task_id,
                    "thread_key": thread_key,
                    "event_id": task.event_id,
                }
            )
            cur = self.active_by_thread.get(thread_key, 0) + 1
            self.active_by_thread[thread_key] = cur
            prev_max = self.max_concurrency_per_thread.get(thread_key, 0)
            self.max_concurrency_per_thread[thread_key] = max(prev_max, cur)

        def _finish() -> None:
            time.sleep(self._run_duration)
            with self._lock:
                self.active_by_thread[thread_key] = max(
                    0, self.active_by_thread.get(thread_key, 1) - 1
                )
            done.set()

        threading.Thread(target=_finish, daemon=True).start()
        return LaunchedTask(
            pid=None,
            poll=lambda: 0 if done.is_set() else None,
            terminate=lambda: done.set(),
        )


class TestPollingGatewayE2E:
    def test_full_loop_restart_dedup_fault_isolation_and_observer(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))

        store = ConfigManager(zima_home / "configs")
        feed_jsonl = tmp_path / "tickets.jsonl"
        cli_feed = tmp_path / "cli-feed.json"
        bad_script = tmp_path / "always_fail.py"
        bad_script.write_text(
            'import sys; sys.stderr.write("upstream 503\\n"); sys.exit(2)\n',
            encoding="utf-8",
        )
        cli_script = (
            Path(__file__).resolve().parents[2] / "examples" / "polling-source" / "poll-tickets.py"
        )

        # Initial data: 2 allowed events on SAME thread_key + 1 denied actor
        feed_jsonl.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "event_type": "ticket.created",
                            "thread_key": "local-tickets:thread-1",
                            "actor": "alice",
                            "idempotency_key": "local-tickets:evt-1",
                            "payload": {"title": "First item"},
                        }
                    ),
                    json.dumps(
                        {
                            "event_type": "ticket.created",
                            "thread_key": "local-tickets:thread-1",
                            "actor": "alice",
                            "idempotency_key": "local-tickets:evt-2",
                            "payload": {"title": "Second item same thread"},
                        }
                    ),
                    json.dumps(
                        {
                            "event_type": "ticket.created",
                            "thread_key": "local-tickets:thread-2",
                            "actor": "mallory",
                            "idempotency_key": "local-tickets:evt-3",
                            "payload": {"title": "Unauthorized actor"},
                        }
                    ),
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        cli_feed.write_text(
            json.dumps(
                [
                    {
                        "id": 1,
                        "key": "CLI-1",
                        "title": "CLI alert",
                        "severity": "high",
                        "actor": "alice",
                        "occurred_at": "2026-12-27T08:00:00Z",
                    }
                ]
            ),
            encoding="utf-8",
        )

        # Configure 3 Pull sources: healthy file-jsonl, healthy CLI, and broken CLI
        src_file = SourceConfig.create(
            code="local-tickets",
            name="Local JSONL Tickets",
            driver="plugin",
            plugin="file-jsonl",
            interval_seconds=0.15,
            config={"path": str(feed_jsonl)},
        )
        src_cli = SourceConfig.create(
            code="cli-tickets",
            name="CLI Ticket Feed",
            driver="cli",
            command=[sys.executable, str(cli_script)],
            interval_seconds=0.15,
            timeout_seconds=10.0,
            config={"feed_file": str(cli_feed)},
        )
        src_broken = SourceConfig.create(
            code="broken-poller",
            name="Broken Poller",
            driver="cli",
            command=[sys.executable, str(bad_script)],
            interval_seconds=0.15,
            timeout_seconds=5.0,
            backoff_base_seconds=5.0,
            backoff_max_seconds=30.0,
        )
        for src in (src_file, src_cli, src_broken):
            store.save_config("source", src.metadata.code, src.to_dict())

        # Declarative routes (fail-closed: only alice allowed)
        r_file = RouteConfig.create(
            code="route-local-tickets",
            name="Route Local Tickets",
            pjob="triage-pjob",
            match=RouteMatch(source="local-tickets", event_types=["ticket.created"]),
            auth=RouteAuth(allowed_actors=["alice"], allow_any_actor=False),
            variables={"title": "{{ payload.title }}"},
        )
        r_cli = RouteConfig.create(
            code="route-cli-tickets",
            name="Route CLI Tickets",
            pjob="cli-triage-pjob",
            match=RouteMatch(source="cli-tickets", event_types=["ticket.created"]),
            auth=RouteAuth(allowed_actors=["alice"], allow_any_actor=False),
            variables={"ticket_key": "{{ payload.ticket_key }}"},
        )
        store.save_config("route", r_file.metadata.code, r_file.to_dict())
        store.save_config("route", r_cli.metadata.code, r_cli.to_dict())

        spawner = _FakeSpawnController(run_duration=0.08)
        real_dispatch_worker = DispatchWorker

        def _patched_worker(qstore: DispatchQueueStore, **kwargs):
            return real_dispatch_worker(
                qstore,
                launcher=spawner.launch,
                poll_interval=0.05,
                **kwargs,
            )

        monkeypatch.setattr("zima.serve.runtime.DispatchWorker", _patched_worker)

        port1 = _free_port()
        ready1 = threading.Event()
        cfg1 = GatewayConfig(
            port=port1,
            route_codes=["route-local-tickets", "route-cli-tickets"],
            poll_sources=["local-tickets", "cli-tickets", "broken-poller"],
            allow_no_secret=True,
            max_concurrency=2,
        )
        t1 = threading.Thread(
            target=run_gateway,
            args=(cfg1,),
            kwargs={"config_store": store, "on_ready": ready1.set},
            daemon=True,
        )
        t1.start()
        assert ready1.wait(timeout=10.0)

        db_path = get_events_db_path(zima_home)
        ledger = EventLedger(db_path=db_path, read_only=True)
        cursors = SourceCursorStore(db_path=db_path, read_only=True)
        qstore = DispatchQueueStore(db_path=db_path, read_only=True)

        # Wait for all 3 authorized tasks (2 file + 1 cli) to finish & broken-poller to record error
        assert _wait_until(
            lambda: (
                len(spawner.calls) == 3
                and qstore.get_stats().done == 3
                and (cursors.get("broken-poller") is not None)
                and (cursors.get("broken-poller").consecutive_errors >= 1)
            ),
            timeout=10.0,
        )

        # Verify per-thread serialization: thread-1 had 2 events but max concurrency was 1
        assert spawner.max_concurrency_per_thread["local-tickets:thread-1"] == 1
        # Verify Mandates issued and injected into dispatched PJob variables
        for call in spawner.calls:
            assert call["variables"].get("mandate_id")
            assert call["variables"].get("ticket_id")
            assert call["variables"].get("trigger_event_id")

        # Verify unauthorized actor 'mallory' was recorded in ledger but denied in route_audits
        assert ledger.count(source="local-tickets") == 3
        assert ledger.count(source="cli-tickets") == 1
        audits = RouteAuditStore(db_path=db_path, read_only=True).list_audits(limit=20)
        assert any(a.decision == "denied_actor" and a.actor == "mallory" for a in audits)
        assert len(TicketStore(db_path=db_path, read_only=True).list_mandates(limit=20)) == 3

        # Verify /health exposes all 3 pollers cleanly even while broken-poller is failing
        health = http_health_check("127.0.0.1", port1, timeout=3.0)
        assert health is not None
        assert health["poll_sources_enabled"] is True
        pollers = health["pollers"]
        assert set(pollers.keys()) == {"local-tickets", "cli-tickets", "broken-poller"}
        assert pollers["local-tickets"]["status"] == "active"
        assert pollers["local-tickets"]["cursor"] is not None
        assert pollers["broken-poller"]["consecutive_errors"] >= 1
        assert "upstream 503" in pollers["broken-poller"]["last_error"]

        # Verify ReadOnlyObserver integrates seamlessly with /health + source_cursors
        observer = ReadOnlyObserver(zima_home=zima_home, port=port1)
        snap = observer.get_gateway_snapshot()
        by_name = {s.name: s for s in snap.sources}
        assert by_name["local-tickets"].mode == "pull"
        assert by_name["local-tickets"].status == "active"
        assert by_name["local-tickets"].cursor is not None
        assert by_name["local-tickets"].event_count == 3
        assert by_name["broken-poller"].mode == "pull"
        assert by_name["broken-poller"].status in {"degraded", "error"}
        assert "upstream 503" in by_name["broken-poller"].last_error

        # Graceful shutdown via POST /shutdown
        assert http_shutdown("127.0.0.1", port1, timeout=3.0) is True
        t1.join(timeout=8.0)
        assert not t1.is_alive()

        # --- Restart Phase: resume from cursor + verify re-fetched old events never re-trigger ---
        # Append 1 new event to tickets.jsonl AND manually rewind cli-tickets cursor to None
        # to simulate a crash-before-cursor-commit re-fetch of old event CLI-1.
        with feed_jsonl.open("a", encoding="utf-8") as fh:
            fh.write(
                json.dumps(
                    {
                        "event_type": "ticket.created",
                        "thread_key": "local-tickets:thread-3",
                        "actor": "alice",
                        "idempotency_key": "local-tickets:evt-4",
                        "payload": {"title": "After restart"},
                    }
                )
                + "\n"
            )
        SourceCursorStore(db_path=db_path).set_cursor("cli-tickets", None)

        port2 = _free_port()
        ready2 = threading.Event()
        cfg2 = GatewayConfig(
            port=port2,
            route_codes=["route-local-tickets", "route-cli-tickets"],
            poll_sources=["local-tickets", "cli-tickets"],
            allow_no_secret=True,
            max_concurrency=2,
        )
        t2 = threading.Thread(
            target=run_gateway,
            args=(cfg2,),
            kwargs={"config_store": store, "on_ready": ready2.set},
            daemon=True,
        )
        t2.start()
        assert ready2.wait(timeout=10.0)

        try:
            # Wait for new event evt-4 to complete AND cli-tickets cursor to re-advance to "1"
            assert _wait_until(
                lambda: (
                    qstore.get_stats().done == 4
                    and (cursors.get("cli-tickets") is not None)
                    and cursors.get("cli-tickets").cursor == "1"
                ),
                timeout=10.0,
            )
            # Wait one extra poll cycle to confirm zero duplicate re-triggers
            time.sleep(0.35)
            assert len(spawner.calls) == 4
            assert ledger.count(source="local-tickets") == 4
            assert ledger.count(source="cli-tickets") == 1
        finally:
            assert http_shutdown("127.0.0.1", port2, timeout=3.0) is True
            t2.join(timeout=8.0)
            assert not t2.is_alive()

    def test_poll_once_does_not_advance_cursor_when_route_dispatch_fails(
        self, tmp_path, monkeypatch
    ):
        from zima.events.envelope import EventEnvelope, now_utc_iso
        from zima.serve.poller import PollingManager
        from zima.sources.polling import PollBatch, PollingSource
        from zima.sources.registry import PollingSourceRegistry
        from zima.webhook.server import IngestOutcome

        class _StaticSource(PollingSource):
            @property
            def name(self) -> str:
                return "static-test"

            def poll(self, cursor, config, *, max_events=200, stop_event=None):
                ev = EventEnvelope.create(
                    source="retry-src",
                    event_type="ticket.created",
                    thread_key="retry:1",
                    actor="alice",
                    idempotency_key="retry-src:1",
                    occurred_at=now_utc_iso(),
                )
                return PollBatch(events=[ev], next_cursor="c2", cursor_provided=True)

        zima_home = tmp_path / "retry-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        db_path = get_events_db_path(zima_home)

        reg = PollingSourceRegistry()
        reg.register(_StaticSource())
        cfg = SourceConfig.create(
            code="retry-src",
            name="Retry Source",
            driver="plugin",
            plugin="static-test",
        )
        manager = PollingManager([cfg], db_path=db_path, polling_registry=reg)

        # Simulate transient dispatch failure (status starts with "error:")
        monkeypatch.setattr(
            "zima.serve.poller.ingest_normalized_envelope",
            lambda *args, **kwargs: IngestOutcome(
                event_id="evt_fail_1",
                ledger_duplicate=False,
                statuses={"pjob-a": "error: database is locked"},
                denied=[],
                observed_routes=[],
                observed_tickets=[],
                mandates=[],
                mandate_failed_routes=[],
            ),
        )
        res_fail = manager.poll_once(cfg, dry_run=False)
        assert res_fail.ok is False
        assert res_fail.cursor_advanced is False
        assert res_fail.next_cursor is None
        assert "database is locked" in res_fail.error

        rec_fail = SourceCursorStore(db_path=db_path, read_only=True).get("retry-src")
        assert rec_fail is not None
        assert rec_fail.cursor is None
        assert rec_fail.consecutive_errors == 1
        assert "database is locked" in rec_fail.last_error

        # Once dispatch succeeds on retry, cursor advances and error counter resets
        monkeypatch.setattr(
            "zima.serve.poller.ingest_normalized_envelope",
            lambda *args, **kwargs: IngestOutcome(
                event_id="evt_fail_1",
                ledger_duplicate=True,
                statuses={"pjob-a": "queued"},
                denied=[],
                observed_routes=[],
                observed_tickets=[],
                mandates=["mnd_1"],
                mandate_failed_routes=[],
            ),
        )
        res_ok = manager.poll_once(cfg, dry_run=False)
        assert res_ok.ok is True
        assert res_ok.cursor_advanced is True
        assert res_ok.next_cursor == "c2"

        rec_ok = SourceCursorStore(db_path=db_path, read_only=True).get("retry-src")
        assert rec_ok is not None
        assert rec_ok.cursor == "c2"
        assert rec_ok.consecutive_errors == 0
        assert rec_ok.last_error == ""
