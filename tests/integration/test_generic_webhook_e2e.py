"""End-to-end integration test for GenericWebhookSource multi-channel loop (#322).

Verifies:
1. Entry-point plugin discovery (`POST /webhook/generic-webhook`) with zero edits to
   queue, ledger, or PJobExecutor core code.
2. Signed HMAC + timestamp anti-replay enforcement & fail-closed actor allow-list.
3. Two consecutive messages on the same heterogeneous thread (`webhook:topic:ops-alerts:inc-42`):
   - normalized & persisted in `events.db`,
   - cross-restart deduplication on replay,
   - per-thread serial dispatch via `DispatchWorker`,
   - `PJobExecutor` materializing `thread-context.md` containing BOTH message 1 and message 2
     and executing the agent cleanly.
4. Example YAML configs under `examples/generic-webhook/` parse and validate cleanly.
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.agent import AgentConfig
from zima.models.base import Metadata
from zima.models.pjob import Overrides, PJobConfig, PJobSpec
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.models.workflow import WorkflowConfig
from zima.queue.dispatcher import DispatchWorker, LaunchedTask
from zima.queue.store import DispatchQueueStore
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.sources.generic_webhook import (
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    sign_generic_webhook_payload,
)
from zima.sources.registry import reset_source_registry
from zima.webhook import server as wh_server
from zima.webhook.server import make_handler

pytestmark = pytest.mark.integration

_SECRET = "e2e-generic-webhook-secret"
_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _reset_globals():
    reset_source_registry()
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()
    yield
    reset_source_registry()
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()


def _seed_generic_pjob(manager: ConfigManager) -> None:
    agent = AgentConfig(
        metadata=Metadata(code="ops-agent", name="Ops Agent"),
        type="kimi",
        parameters={"workDir": "."},
    )
    wf = WorkflowConfig(
        metadata=Metadata(code="ops-wf", name="Ops Workflow"),
        template=(
            "Channel={{ channel }}\n"
            "Thread={{ thread_key }}\n"
            "ContextFile={{ thread_context_file }}\n"
            "Text={{ message_text }}\n"
        ),
    )
    pjob = PJobConfig(
        metadata=Metadata(code="ops-triage-pjob", name="Ops Triage PJob"),
        spec=PJobSpec(agent="ops-agent", workflow="ops-wf"),
    )
    manager.save_config("agent", "ops-agent", agent.to_dict())
    manager.save_config("workflow", "ops-wf", wf.to_dict())
    manager.save_config("pjob", "ops-triage-pjob", pjob.to_dict())


def _post_signed(
    host: str, port: int, payload: dict, *, ts: int | None = None, sig: str | None = None
):
    raw = json.dumps(payload).encode("utf-8")
    use_ts = int(time.time()) if ts is None else ts
    use_sig = sign_generic_webhook_payload(raw, _SECRET, use_ts) if sig is None else sig
    conn = HTTPConnection(host, port, timeout=5)
    try:
        conn.request(
            "POST",
            "/webhook/generic-webhook",
            body=raw,
            headers={
                "Content-Type": "application/json",
                HEADER_TIMESTAMP: str(use_ts),
                HEADER_SIGNATURE: use_sig,
            },
        )
        resp = conn.getresponse()
        return resp.status, json.loads(resp.read().decode("utf-8"))
    finally:
        conn.close()


class TestGenericWebhookEndToEnd:
    def test_example_configs_parse_and_validate(self):
        ex_dir = _REPO_ROOT / "examples" / "generic-webhook"
        agent = AgentConfig.from_yaml((ex_dir / "agent.yaml").read_text(encoding="utf-8"))
        wf = WorkflowConfig.from_yaml((ex_dir / "workflow.yaml").read_text(encoding="utf-8"))
        pjob = PJobConfig.from_yaml((ex_dir / "pjob.yaml").read_text(encoding="utf-8"))
        route = RouteConfig.from_yaml((ex_dir / "route.yaml").read_text(encoding="utf-8"))

        assert agent.validate() == []
        assert wf.validate() == []
        assert pjob.validate() == []
        assert route.validate() == []
        assert route.match.source == "generic-webhook"
        assert route.auth.allow_any_actor is False

    def test_two_message_same_thread_e2e_dedup_serial_queue_and_thread_context(
        self, isolated_zima_home
    ):
        manager = ConfigManager()
        _seed_generic_pjob(manager)

        route = RouteConfig.create(
            code="ops-route",
            name="Ops Route",
            pjob="ops-triage-pjob",
            match=RouteMatch(
                source="generic-webhook",
                event_types=["message.created"],
                channels=["ops-alerts"],
            ),
            auth=RouteAuth(allowed_actors=["alice"]),
            variables={
                "channel": "{{ payload.channel }}",
                "thread_id": "{{ payload.thread_id }}",
                "thread_key": "{{ thread_key }}",
                "message_text": "{{ payload.text }}",
            },
        )
        engine = RouteEngine([route])

        # Track serial execution (never >1 concurrent run for same thread) and captured thread-context.md
        exec_lock = threading.Lock()
        active_on_thread = 0
        max_concurrent_on_thread = 0
        captured_runs: list[dict[str, str]] = []
        done_event = threading.Event()

        def fake_run_command(self_exec, command, env, work_dir, timeout, stdin_file=None):
            nonlocal active_on_thread, max_concurrent_on_thread
            with exec_lock:
                active_on_thread += 1
                max_concurrent_on_thread = max(max_concurrent_on_thread, active_on_thread)
            time.sleep(0.05)  # force overlap window if per-thread lock were broken
            ctx_md = Path(env["ZIMA_THREAD_CONTEXT_FILE"]).read_text(encoding="utf-8")
            with exec_lock:
                captured_runs.append(
                    {
                        "thread_key": env["ZIMA_THREAD_KEY"],
                        "context_md": ctx_md,
                    }
                )
                active_on_thread -= 1
                if len(captured_runs) >= 2:
                    done_event.set()
            return (0, f"handled run #{len(captured_runs)}", "", 9000 + len(captured_runs))

        def real_executor_launcher(task):
            rc_holder: dict[str, int | None] = {"rc": None}

            def _run_in_thread() -> None:
                with patch.object(PJobExecutor, "_run_command", fake_run_command):
                    res = PJobExecutor().execute(
                        task.pjob_code,
                        overrides=Overrides(variable_values=dict(task.variables)),
                        dry_run=False,
                        keep_temp=False,
                        dedup_off=True,
                    )
                rc_holder["rc"] = 0 if res.status == ExecutionStatus.SUCCESS else 1

            threading.Thread(target=_run_in_thread, daemon=True).start()
            return LaunchedTask(pid=os.getpid(), poll=lambda: rc_holder["rc"])

        queue_store = DispatchQueueStore()
        worker = DispatchWorker(
            queue_store,
            max_concurrency=2,
            poll_interval=0.02,
            launcher=real_executor_launcher,
        )

        # --- Phase 1: Server 1 receives bad sig, unauthorized actor, and 2 valid messages ---
        handler1 = make_handler(
            routes=[],
            secret=_SECRET,
            route_engine=engine,
            dispatcher=worker,
        )
        httpd1 = ThreadingHTTPServer(("127.0.0.1", 0), handler1)
        t1 = threading.Thread(target=httpd1.serve_forever, daemon=True)
        t1.start()

        msg1 = {
            "channel": "ops-alerts",
            "thread_id": "inc-42",
            "event_type": "message.created",
            "delivery_id": "dlv-001",
            "sender": {"id": "alice"},
            "message": {"text": "First alert: CPU 98% on api-1"},
            "occurred_at": "2026-12-26T02:00:01Z",
        }
        msg2 = {
            "channel": "ops-alerts",
            "thread_id": "inc-42",
            "event_type": "message.created",
            "delivery_id": "dlv-002",
            "sender": {"id": "alice"},
            "message": {"text": "Second update: OOM killer triggered"},
            "occurred_at": "2026-12-26T02:00:02Z",
        }
        msg_unauth = {
            "channel": "ops-alerts",
            "thread_id": "inc-42",
            "event_type": "message.created",
            "delivery_id": "dlv-unauth",
            "sender": {"id": "stranger"},
            "message": {"text": "Unauthorized noise"},
            "occurred_at": "2026-12-26T02:00:00Z",
        }

        try:
            host1, port1 = httpd1.server_address

            # Unknown source -> 404
            conn = HTTPConnection(host1, port1, timeout=5)
            try:
                conn.request(
                    "POST", "/webhook/no-such-source", body=b"{}", headers={"Content-Length": "2"}
                )
                assert conn.getresponse().status == 404
            finally:
                conn.close()

            # Invalid signature -> 400 fail-closed
            st_bad, _ = _post_signed(host1, port1, msg1, sig="sha256=" + "f" * 64)
            assert st_bad == 400

            # Expired timestamp -> 400 fail-closed
            st_old, _ = _post_signed(host1, port1, msg1, ts=int(time.time()) - 600)
            assert st_old == 400

            # Unauthorized actor -> 200 denied, 0 queued
            st_unauth, body_unauth = _post_signed(host1, port1, msg_unauth)
            assert st_unauth == 200
            assert body_unauth["triggered"] == []
            assert body_unauth["denied"] == ["ops-route"]

            # Enqueue message 1 and message 2 on the same thread before starting worker
            # so both messages are persisted in events.db and queued for per-thread serial execution
            st1, body1 = _post_signed(host1, port1, msg1)
            assert st1 == 200
            assert body1 == {
                "triggered": ["ops-triage-pjob"],
                "statuses": {"ops-triage-pjob": "queued"},
            }

            st2, body2 = _post_signed(host1, port1, msg2)
            assert st2 == 200
            assert body2 == {
                "triggered": ["ops-triage-pjob"],
                "statuses": {"ops-triage-pjob": "queued"},
            }

            worker.start()
            assert done_event.wait(timeout=10.0), "Timed out waiting for both queued runs to finish"
        finally:
            worker.stop(timeout=5.0)
            httpd1.shutdown()
            httpd1.server_close()

        # Verify serial per-thread execution (max concurrency on same thread_key == 1)
        assert max_concurrent_on_thread == 1
        assert len(captured_runs) == 2
        for run in captured_runs:
            assert run["thread_key"] == "webhook:topic:ops-alerts:inc-42"
        # Second run's thread-context.md contains BOTH prior message 1 and current message 2
        assert "First alert: CPU 98% on api-1" in captured_runs[-1]["context_md"]
        assert "Second update: OOM killer triggered" in captured_runs[-1]["context_md"]

        # Verify normalized ledger entries persisted in events.db (3 distinct events: unauth, msg1, msg2)
        ledger = EventLedger(db_path=get_events_db_path(), read_only=True)
        stored = ledger.list_events(
            source="generic-webhook", thread_key="webhook:topic:ops-alerts:inc-42"
        )
        assert len(stored) == 3

        # Verify denied actor recorded in route_audits
        denied_audits = RouteAuditStore(read_only=True).list_audits(decision="denied_actor")
        assert len(denied_audits) == 1
        assert denied_audits[0].actor == "stranger"

        # --- Phase 2: Simulated full server restart (clear in-memory dedup, fresh server & store) ---
        with wh_server._state_lock:
            wh_server._recent_events.clear()

        restarted_queue = DispatchQueueStore()
        restarted_worker = DispatchWorker(restarted_queue, max_concurrency=2)
        handler2 = make_handler(
            routes=[],
            secret=_SECRET,
            route_engine=engine,
            dispatcher=restarted_worker,
        )
        httpd2 = ThreadingHTTPServer(("127.0.0.1", 0), handler2)
        t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        t2.start()
        try:
            host2, port2 = httpd2.server_address
            # Replaying msg1 with fresh timestamp/signature after restart MUST deduplicate via SQLite ledger
            st_replay, body_replay = _post_signed(host2, port2, msg1)
            assert st_replay == 200
            assert body_replay["statuses"] == {"ops-triage-pjob": "duplicate"}
            # Queue has NO new pending tasks enqueued
            assert restarted_queue.list_tasks(status="pending") == []
        finally:
            httpd2.shutdown()
            httpd2.server_close()

    def test_partial_enqueue_failure_is_retryable_after_restart_and_non_ascii_sig_returns_400(
        self, isolated_zima_home
    ):
        r_ok = RouteConfig.create(
            code="route-a",
            name="Route A",
            pjob="pjob-a",
            priority=10,
            match=RouteMatch(source="generic-webhook", channels=["ops-alerts"]),
            auth=RouteAuth(allowed_actors=["alice"]),
        )
        r_flaky = RouteConfig.create(
            code="route-b",
            name="Route B",
            pjob="pjob-b",
            priority=20,
            match=RouteMatch(source="generic-webhook", channels=["ops-alerts"]),
            auth=RouteAuth(allowed_actors=["alice"]),
        )
        engine = RouteEngine([r_ok, r_flaky])

        enqueued_calls: list[str] = []
        fail_b = True

        class _FlakyDispatcher:
            def enqueue(self, *, thread_key, pjob_code, variables=None, event_id=None):
                if pjob_code == "pjob-b" and fail_b:
                    raise RuntimeError("transient queue error")
                enqueued_calls.append(pjob_code)

        msg = {
            "channel": "ops-alerts",
            "thread_id": "inc-99",
            "event_type": "message.created",
            "delivery_id": "dlv-partial-1",
            "sender": {"id": "alice"},
            "message": {"text": "Partial failure test"},
        }

        handler = make_handler(
            routes=[],
            secret=_SECRET,
            route_engine=engine,
            dispatcher=_FlakyDispatcher(),  # type: ignore[arg-type]
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            host, port = httpd.server_address

            # Non-ASCII signature returns HTTP 400 cleanly (never drops connection with TypeError)
            st_non_ascii, body_non_ascii = _post_signed(
                host, port, msg, sig="sha256=" + "a" * 63 + "\xe9"
            )
            assert st_non_ascii == 400
            assert body_non_ascii == {"error": "invalid signature"}

            # Delivery 1: pjob-a queues, pjob-b raises -> only pjob-a recorded as dispatched
            st1, body1 = _post_signed(host, port, msg)
            assert st1 == 200
            assert body1["statuses"]["pjob-a"] == "queued"
            assert body1["statuses"]["pjob-b"].startswith("error:")
            assert enqueued_calls == ["pjob-a"]

            # Simulate restart (clear in-memory dedup) and recover pjob-b
            with wh_server._state_lock:
                wh_server._recent_events.clear()
            fail_b = False

            # Redelivery: pjob-a is deduplicated via SQLite, while pjob-b RETRIES and succeeds!
            st2, body2 = _post_signed(host, port, msg)
            assert st2 == 200
            assert body2["statuses"] == {"pjob-a": "duplicate", "pjob-b": "queued"}
            assert enqueued_calls == ["pjob-a", "pjob-b"]

            # Simulate another restart -> third delivery deduplicates BOTH pjob-a and pjob-b
            with wh_server._state_lock:
                wh_server._recent_events.clear()
            st3, body3 = _post_signed(host, port, msg)
            assert st3 == 200
            assert body3["statuses"] == {"pjob-a": "duplicate", "pjob-b": "duplicate"}
            assert enqueued_calls == ["pjob-a", "pjob-b"]
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_github_route_engine_relabel_after_dedup_window_remains_enabled(
        self, isolated_zima_home
    ):
        gh_route = RouteConfig.create(
            code="gh-cr",
            name="GH CR",
            pjob="zima-cr",
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
            ),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        enqueued: list[str] = []

        class _RecDispatcher:
            def enqueue(self, *, thread_key, pjob_code, variables=None, event_id=None):
                enqueued.append(pjob_code)

        handler = make_handler(
            routes=[],
            secret=None,
            route_engine=RouteEngine([gh_route]),
            dispatcher=_RecDispatcher(),  # type: ignore[arg-type]
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        gh_body = json.dumps(
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "sender": {"login": "elling"},
                "pull_request": {
                    "number": 500,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": "a" * 40},
                    "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                },
            }
        ).encode("utf-8")
        try:
            host, port = httpd.server_address

            def _send_gh():
                conn = HTTPConnection(host, port, timeout=5)
                try:
                    conn.request(
                        "POST",
                        "/webhook",
                        body=gh_body,
                        headers={"Content-Type": "application/json"},
                    )
                    resp = conn.getresponse()
                    return resp.status, json.loads(resp.read().decode("utf-8"))
                finally:
                    conn.close()

            st1, b1 = _send_gh()
            assert st1 == 200 and b1["statuses"] == {"zima-cr": "queued"}

            # After 60s window expires (simulated by clearing _recent_events), re-labeling
            # the same PR head SHA MUST still trigger cleanly (legacy GitHub semantics intact).
            with wh_server._state_lock:
                wh_server._recent_events.clear()
            st2, b2 = _send_gh()
            assert st2 == 200 and b2["statuses"] == {"zima-cr": "queued"}
            assert enqueued == ["zima-cr", "zima-cr"]
        finally:
            httpd.shutdown()
            httpd.server_close()
