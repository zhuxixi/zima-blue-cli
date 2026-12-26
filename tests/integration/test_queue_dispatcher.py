"""Integration tests for DispatchWorker concurrency, serialization, recovery, and CLI (#317)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.queue.dispatcher import DispatchWorker, LaunchedTask, TransientDispatchError
from zima.queue.store import DispatchQueueStore, DispatchTask
from zima.webhook import server as wh_server
from zima.webhook.server import PjobRoute, make_handler

pytestmark = pytest.mark.integration


def _wait_until(predicate, timeout: float = 10.0, interval: float = 0.02) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(interval)
    raise AssertionError(f"Condition not met within {timeout}s")


def _make_timed_thread_launcher(
    duration_seconds: float,
    records: list[tuple[str, str, float, float]],
    concurrency_state: dict[str, int],
    lock: threading.Lock,
    exit_code: int = 0,
):
    """Build a launcher running work on a real thread and recording [start, end] intervals."""

    def _launcher(task: DispatchTask) -> LaunchedTask:
        done_event = threading.Event()
        rc_holder: list[int | None] = [None]

        def _work() -> None:
            start = time.monotonic()
            with lock:
                concurrency_state["current"] += 1
                if concurrency_state["current"] > concurrency_state["peak"]:
                    concurrency_state["peak"] = concurrency_state["current"]
            try:
                time.sleep(duration_seconds)
            finally:
                end = time.monotonic()
                with lock:
                    concurrency_state["current"] -= 1
                    records.append((task.task_id, task.thread_key, start, end))
                rc_holder[0] = exit_code
                done_event.set()

        t = threading.Thread(target=_work, daemon=True)
        t.start()
        return LaunchedTask(
            pid=os.getpid(),
            poll=lambda: rc_holder[0] if done_event.is_set() else None,
        )

    return _launcher


class TestDispatchWorkerConcurrencyContracts:
    def test_same_thread_key_runs_strictly_serially(self, tmp_path):
        """AC1: 3 tasks on the same thread_key execute with strictly non-overlapping intervals."""
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        records: list[tuple[str, str, float, float]] = []
        conc = {"current": 0, "peak": 0}
        lock = threading.Lock()

        worker = DispatchWorker(
            store,
            max_concurrency=3,
            poll_interval=0.01,
            launcher=_make_timed_thread_launcher(0.08, records, conc, lock),
        )
        worker.start()
        try:
            t1 = worker.enqueue(
                thread_key="github:pr:owner/repo#42", pjob_code="cr", variables={"n": 1}
            )
            t2 = worker.enqueue(
                thread_key="github:pr:owner/repo#42", pjob_code="cr", variables={"n": 2}
            )
            t3 = worker.enqueue(
                thread_key="github:pr:owner/repo#42", pjob_code="cr", variables={"n": 3}
            )

            _wait_until(lambda: store.get_stats().done == 3, timeout=10.0)
        finally:
            worker.stop()

        assert conc["peak"] == 1
        assert [r[0] for r in records] == [t1.task_id, t2.task_id, t3.task_id]
        # Strictly non-overlapping monotonic timestamp intervals:
        assert records[0][3] <= records[1][2]
        assert records[1][3] <= records[2][2]

    def test_different_thread_keys_run_in_parallel_up_to_max_concurrency(self, tmp_path):
        """AC2: max_concurrency=2 with 4 distinct thread_keys peaks at 2 and finishes all 4."""
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        records: list[tuple[str, str, float, float]] = []
        conc = {"current": 0, "peak": 0}
        lock = threading.Lock()

        worker = DispatchWorker(
            store,
            max_concurrency=2,
            poll_interval=0.01,
            launcher=_make_timed_thread_launcher(0.15, records, conc, lock),
        )
        worker.start()
        try:
            for idx in range(1, 5):
                worker.enqueue(thread_key=f"github:pr:owner/repo#{idx}", pjob_code="cr")

            _wait_until(lambda: store.get_stats().done == 4, timeout=10.0)
        finally:
            worker.stop()

        assert conc["peak"] == 2
        assert len(records) == 4
        assert store.get_stats().running == 0

    def test_crash_recovery_reconciles_dead_pid_and_unblocks_same_thread(self, tmp_path):
        """AC3: stale running task with dead PID converges to failed and unblocks same thread."""
        db_path = tmp_path / "events.db"
        store = DispatchQueueStore(db_path=db_path)

        # Spawn and wait for a real short-lived subprocess so its PID is guaranteed dead.
        dead_proc = subprocess.Popen([sys.executable, "-c", "pass"])
        dead_proc.wait(timeout=5)
        dead_pid = dead_proc.pid

        stale = store.enqueue(thread_key="github:pr:owner/repo#99", pjob_code="cr")
        claimed = store.claim_next_batch(max_concurrency=1)
        assert len(claimed) == 1
        store.set_running_pid(stale.task_id, dead_pid)

        queued_after = store.enqueue(thread_key="github:pr:owner/repo#99", pjob_code="cr")
        # Before recovery, thread #99 is locked so queued_after cannot be claimed.
        assert store.claim_next_batch(max_concurrency=2) == []

        # Restart a new worker against the same SQLite DB.
        records: list[tuple[str, str, float, float]] = []
        conc = {"current": 0, "peak": 0}
        lock = threading.Lock()
        restarted_worker = DispatchWorker(
            DispatchQueueStore(db_path=db_path),
            max_concurrency=2,
            poll_interval=0.01,
            launcher=_make_timed_thread_launcher(0.03, records, conc, lock),
        )
        restarted_worker.start()
        try:
            _wait_until(
                lambda: store.get_task(queued_after.task_id).status == "done",  # type: ignore[union-attr]
                timeout=10.0,
            )
        finally:
            restarted_worker.stop()

        stale_after = store.get_task(stale.task_id)
        assert stale_after is not None
        assert stale_after.status == "failed"
        assert "not alive" in stale_after.last_error
        assert restarted_worker.recovered_on_start == 1
        assert [r[0] for r in records] == [queued_after.task_id]

    def test_transient_launch_failure_retries_to_dead_letter_while_nonzero_exit_fails_once(
        self, tmp_path
    ):
        """Transient launch errors retry up to max_attempts -> dead_letter; exit != 0 fails once."""
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        launch_counts: dict[str, int] = {}

        def _launcher(task: DispatchTask) -> LaunchedTask:
            launch_counts[task.task_id] = launch_counts.get(task.task_id, 0) + 1
            if task.pjob_code == "flaky-spawn":
                raise TransientDispatchError("temporary spawn error")
            return LaunchedTask(pid=os.getpid(), poll=lambda: 1)

        worker = DispatchWorker(
            store,
            max_concurrency=2,
            poll_interval=0.01,
            base_backoff_seconds=0.02,
            max_backoff_seconds=0.05,
            launcher=_launcher,
        )
        worker.start()
        try:
            flaky = worker.enqueue(thread_key="t:flaky", pjob_code="flaky-spawn", max_attempts=3)
            failing = worker.enqueue(thread_key="t:fail", pjob_code="real-fail", max_attempts=3)

            _wait_until(
                lambda: (
                    store.get_task(flaky.task_id).status == "dead_letter"  # type: ignore[union-attr]
                    and store.get_task(failing.task_id).status == "failed"  # type: ignore[union-attr]
                ),
                timeout=10.0,
            )
        finally:
            worker.stop()

        assert launch_counts[flaky.task_id] == 3
        assert launch_counts[failing.task_id] == 1  # non-zero exit must NOT retry (FailureGuard)

    def test_orphaned_alive_pid_reconciles_on_exit_and_stop_terminates_active(
        self, isolated_zima_home
    ):
        """Alive orphaned PID holds lock until exit; stop(terminate_active=True) cleans up."""
        from zima.execution.history import ExecutionHistory

        store = DispatchQueueStore()
        orphan = store.enqueue(thread_key="t:orphan", pjob_code="cr")
        store.claim_next_batch(max_concurrency=1)
        store.set_running_pid(orphan.task_id, 777777, execution_id="exec-ok")
        ExecutionHistory().write_runtime_state(
            "cr",
            "exec-ok",
            {"execution_id": "exec-ok", "pjob_code": "cr", "status": "success"},
        )

        alive_flag = {"alive": True}
        terminated: list[str] = []

        def _never_finish_launcher(task: DispatchTask) -> LaunchedTask:
            return LaunchedTask(
                pid=os.getpid(),
                poll=lambda: None,
                terminate=lambda tid=task.task_id: terminated.append(tid),
            )

        worker = DispatchWorker(
            store,
            max_concurrency=2,
            poll_interval=0.02,
            launcher=_never_finish_launcher,
            is_pid_alive=lambda pid: alive_flag["alive"] if pid == 777777 else False,
        )
        worker.start()
        try:
            snap = worker.snapshot()
            assert snap["enabled"] is True
            assert snap["orphaned_active"] == 1
            assert snap["max_concurrency"] == 2

            # Orphan exits -> reconciled to done via ExecutionHistory
            alive_flag["alive"] = False
            _wait_until(
                lambda: store.get_task(orphan.task_id).status == "done",  # type: ignore[union-attr]
                timeout=5.0,
            )

            # Enqueue a long-running task and terminate it via stop(terminate_active=True)
            stuck = worker.enqueue(thread_key="t:stuck", pjob_code="cr")
            _wait_until(
                lambda: store.get_task(stuck.task_id).status == "running",  # type: ignore[union-attr]
                timeout=5.0,
            )
        finally:
            worker.stop(terminate_active=True)

        assert terminated == [stuck.task_id]
        assert store.get_task(stuck.task_id).status == "failed"  # type: ignore[union-attr]

    def test_default_background_runner_launcher_spawns_and_closes_log_fd(
        self, isolated_zima_home, monkeypatch
    ):
        """launch_pjob_background_runner pre-writes runtime state and spawns background_runner."""
        from zima.config.manager import ConfigManager
        from zima.execution.history import ExecutionHistory
        from zima.models.pjob import PJobConfig
        from zima.queue.dispatcher import launch_pjob_background_runner

        pjob = PJobConfig.create(
            code="zima-cr",
            name="Zima CR",
            agent="pi-cr-agent",
            workflow="cr-workflow",
        )
        ConfigManager().save_config("pjob", "zima-cr", pjob.to_dict())

        captured: dict = {}

        class _FakePopen:
            pid = 54321

            def poll(self):
                return 0

        def _fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs
            return _FakePopen()

        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "queue-gw-secret")
        monkeypatch.setattr("zima.queue.dispatcher.subprocess.Popen", _fake_popen)
        store = DispatchQueueStore()
        task = store.enqueue(
            thread_key="github:pr:o/r#5",
            pjob_code="zima-cr",
            variables={"repo": "o/r", "pr_number": "5"},
        )
        launched = launch_pjob_background_runner(task)
        assert launched.pid == 54321
        assert launched.execution_id is not None
        assert captured["cmd"][:4] == [
            sys.executable,
            "-m",
            "zima.execution.background_runner",
            "zima-cr",
        ]
        assert "--overrides" in captured["cmd"]
        # Parent log file handle must already be closed (critical for Windows cleanup)
        assert captured["kwargs"]["stdout"].closed is True
        # Gateway-only webhook secret must be scrubbed from child worker env
        assert "ZIMA_WEBHOOK_SECRET" not in captured["kwargs"]["env"]

        # Pre-written runtime state carries log_path, agent, workflow, command, and pid
        state = ExecutionHistory().get_runtime_state("zima-cr", launched.execution_id)
        assert state is not None
        assert state["status"] == "running"
        assert state["pid"] == 54321
        assert state["agent"] == "pi-cr-agent"
        assert state["workflow"] == "cr-workflow"
        assert state["command"] == captured["cmd"]
        assert state["log_path"].endswith(f"zima-cr-{launched.execution_id}.log")

    def test_default_background_runner_launcher_marks_runtime_state_failed_on_spawn_error(
        self, isolated_zima_home, monkeypatch
    ):
        """Spawn OSError marks pre-written runtime state failed (no ghost running entry)."""
        from zima.execution.history import ExecutionHistory
        from zima.queue.dispatcher import launch_pjob_background_runner

        def _failing_popen(cmd, **kwargs):
            raise OSError("spawn failed")

        monkeypatch.setattr("zima.queue.dispatcher.subprocess.Popen", _failing_popen)
        store = DispatchQueueStore()
        task = store.enqueue(thread_key="github:pr:o/r#6", pjob_code="zima-cr")

        with pytest.raises(OSError, match="spawn failed"):
            launch_pjob_background_runner(task)

        history = ExecutionHistory()
        assert history.get_all_running() == []
        records = history.get_history("zima-cr", limit=5)
        assert len(records) == 1
        assert records[0].status == "failed"
        assert "spawn failed" in records[0].error_detail


class TestWebhookQueueIntegrationAndCli:
    @pytest.fixture(autouse=True)
    def _reset_webhook_globals(self):
        with wh_server._state_lock:
            wh_server._recent_events.clear()
            wh_server._spawned_processes.clear()
        yield
        with wh_server._state_lock:
            wh_server._recent_events.clear()
            wh_server._spawned_processes.clear()

    def test_webhook_enqueues_to_dispatcher_and_cli_inspects_queue(self, isolated_zima_home):
        store = DispatchQueueStore()
        records: list[tuple[str, str, float, float]] = []
        conc = {"current": 0, "peak": 0}
        lock = threading.Lock()
        worker = DispatchWorker(
            store,
            max_concurrency=2,
            poll_interval=0.01,
            launcher=_make_timed_thread_launcher(0.05, records, conc, lock),
        )
        worker.start()

        handler = make_handler(
            routes=[PjobRoute(code="zima-cr", repo="zhuxixi/zima-blue-cli")],
            secret=None,
            skip_draft=True,
            dispatcher=worker,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()

        try:
            payload = json.dumps(
                {
                    "action": "labeled",
                    "label": {"name": "zima:needs-review"},
                    "pull_request": {
                        "number": 317,
                        "state": "open",
                        "draft": False,
                        "head": {"sha": "abcdef1234567890"},
                        "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                    },
                }
            ).encode("utf-8")
            conn = HTTPConnection(*httpd.server_address, timeout=5)
            try:
                conn.request(
                    "POST", "/webhook", body=payload, headers={"Content-Type": "application/json"}
                )
                resp = conn.getresponse()
                body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                assert body == {"triggered": ["zima-cr"], "statuses": {"zima-cr": "queued"}}
            finally:
                conn.close()

            _wait_until(lambda: store.get_stats().done == 1, timeout=10.0)
        finally:
            httpd.shutdown()
            httpd.server_close()
            worker.stop()

        runner = CliRunner()
        status_res = runner.invoke(app, ["queue", "status", "--json"])
        assert status_res.exit_code == 0, status_res.output
        status_data = json.loads(status_res.output)
        assert status_data["done"] == 1
        assert status_data["running"] == 0
        assert status_data["total"] == 1

        list_res = runner.invoke(
            app,
            [
                "queue",
                "list",
                "--status",
                "done",
                "--thread",
                "github:pr:zhuxixi/zima-blue-cli#317",
                "--json",
            ],
        )
        assert list_res.exit_code == 0, list_res.output
        tasks = json.loads(list_res.output)
        assert len(tasks) == 1
        assert tasks[0]["pjob_code"] == "zima-cr"
        assert tasks[0]["variables"]["pr_number"] == "317"
        assert tasks[0]["variables"]["head_sha"] == "abcdef1234567890"

        # Table outputs and validation checks
        assert runner.invoke(app, ["queue", "status"]).exit_code == 0
        assert runner.invoke(app, ["queue", "list"]).exit_code == 0
        assert runner.invoke(app, ["queue", "list", "--status", "bogus"]).exit_code == 1
        assert runner.invoke(app, ["queue", "list", "--limit", "0"]).exit_code == 1

    def test_queue_cli_on_empty_zima_home_creates_no_db(self, isolated_zima_home):
        runner = CliRunner()
        res = runner.invoke(app, ["queue", "status", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.output)
        assert data["db_exists"] is False
        assert data["total"] == 0
        assert not (isolated_zima_home / "events.db").exists()

        list_res = runner.invoke(app, ["queue", "list"])
        assert list_res.exit_code == 0
        assert "No dispatch queue tasks found" in list_res.output
