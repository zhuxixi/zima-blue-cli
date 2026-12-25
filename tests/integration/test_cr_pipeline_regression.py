"""Regression protection suite for the existing GitHub PR Code Review pipeline (#310).

Locks down the production CR contracts before cross-platform runtime changes
(#311-#314):
1. Live webhook HTTP server: HMAC-SHA256 verification, label/draft/state
   filtering, multi-repo routing isolation, and 60-second delivery dedup.
2. smee.io SSE forwarder -> local webhook server round-trip (both with rawBody
   preserving GitHub's HMAC and without rawBody triggering local re-signing).
3. Webhook-injected runtime variables -> PJobExecutor -> pinned-PR preExec
   verification -> workflow rendering -> postExec label transitions.
4. DaemonScheduler process-tree termination (real child + grandchild processes,
   including surviving grandchildren after direct child exit on POSIX).
"""

from __future__ import annotations

import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
from hashlib import sha256
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from zima.actions.base import ActionProvider
from zima.config.manager import ConfigManager
from zima.core import daemon_scheduler
from zima.core.daemon_scheduler import DaemonScheduler
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.execution.history import ExecutionHistory, _is_pid_alive
from zima.models.actions import ActionsConfig, PostExecAction, PreExecAction
from zima.models.agent import AgentConfig
from zima.models.pjob import Overrides, PJobConfig
from zima.models.schedule import ScheduleConfig
from zima.models.workflow import WorkflowConfig
from zima.webhook import server as wh_server
from zima.webhook import smee as wh_smee
from zima.webhook.server import PjobRoute, make_handler

pytestmark = pytest.mark.integration

_TEST_SECRET = "zima-regression-secret-123"


def _sign(payload_bytes: bytes, secret: str = _TEST_SECRET) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), payload_bytes, sha256).hexdigest()


def _make_pr_payload(
    *,
    repo: str = "zhuxixi/zima-blue-cli",
    pr_number: int = 310,
    head_sha: str = "abcdef1234567890",
    action: str = "labeled",
    label: str = "zima:needs-review",
    draft: bool = False,
    state: str = "open",
) -> dict:
    return {
        "action": action,
        "label": {"name": label},
        "pull_request": {
            "number": pr_number,
            "state": state,
            "draft": draft,
            "head": {"sha": head_sha},
            "base": {"repo": {"full_name": repo}},
        },
    }


class _FakeSpawnHandle:
    def __init__(self, poll_result: int | None = None):
        self._poll_result = poll_result

    def poll(self) -> int | None:
        return self._poll_result


@pytest.fixture(autouse=True)
def _reset_webhook_globals():
    """Keep module-global webhook dedup/process state isolated across tests."""
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()
    yield
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()


@pytest.fixture
def routed_webhook_server(isolated_zima_home):
    """Run a live ThreadingHTTPServer with HMAC verification and multi-repo routing."""
    handler = make_handler(
        routes=[
            PjobRoute(code="zima-cr", repo="zhuxixi/zima-blue-cli"),
            PjobRoute(code="jfox-cr", repo="zhuxixi/jfox"),
        ],
        secret=_TEST_SECRET,
        skip_draft=True,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address
    httpd.shutdown()
    httpd.server_close()


def _post_webhook(
    host: str, port: int, body: bytes, signature: str | None = None
) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["X-Hub-Signature-256"] = signature
    conn = HTTPConnection(host, port, timeout=5)
    try:
        conn.request("POST", "/webhook", body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        return resp.status, json.loads(raw)
    finally:
        conn.close()


class TestWebhookCrHttpRegression:
    """Live HTTP contract checks for HMAC, filtering, routing, and dedup."""

    def test_signed_labeled_event_triggers_only_bound_repo_pjob(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []

        def fake_popen(args, **kwargs):
            calls.append(args)
            return _FakeSpawnHandle()

        monkeypatch.setattr("zima.webhook.server.subprocess.Popen", fake_popen)

        host, port = routed_webhook_server
        body = json.dumps(_make_pr_payload(repo="zhuxixi/jfox", pr_number=42)).encode("utf-8")
        status, resp = _post_webhook(host, port, body, signature=_sign(body))

        assert status == 200
        assert resp["triggered"] == ["jfox-cr"]
        assert resp["statuses"] == {"jfox-cr": "ok"}
        assert len(calls) == 1
        argv = calls[0]
        assert argv[:6] == [sys.executable, "-m", "zima", "pjob", "run", "jfox-cr"]
        assert "--set-var=repo=zhuxixi/jfox" in argv
        assert "--set-var=pr_number=42" in argv
        assert "--set-var=pr=42" in argv
        assert "--set-var=head_sha=abcdef1234567890" in argv

    def test_missing_or_invalid_hmac_signature_rejected_with_400(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        body = json.dumps(_make_pr_payload()).encode("utf-8")

        status_missing, resp_missing = _post_webhook(host, port, body, signature=None)
        status_bad, resp_bad = _post_webhook(host, port, body, signature="sha256=" + "0" * 64)

        assert status_missing == 400
        assert resp_missing == {"error": "invalid signature"}
        assert status_bad == 400
        assert resp_bad == {"error": "invalid signature"}
        assert calls == []

    @pytest.mark.parametrize(
        "overrides",
        [
            {"label": "enhancement"},
            {"action": "opened"},
            {"draft": True},
            {"state": "closed"},
        ],
    )
    def test_filters_ignore_non_review_label_draft_and_closed_pr(
        self, routed_webhook_server, monkeypatch, overrides
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        body = json.dumps(_make_pr_payload(**overrides)).encode("utf-8")
        status, resp = _post_webhook(host, port, body, signature=_sign(body))

        assert status == 200
        assert resp.get("ignored") is True
        assert calls == []

    def test_unbound_repo_is_ignored_with_200_and_zero_spawns(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        body = json.dumps(_make_pr_payload(repo="other/unknown-repo")).encode("utf-8")
        status, resp = _post_webhook(host, port, body, signature=_sign(body))

        assert status == 200
        assert resp == {"triggered": []}
        assert calls == []

    def test_duplicate_delivery_within_window_is_deduplicated(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        body = json.dumps(_make_pr_payload(pr_number=77, head_sha="deadbeef01")).encode("utf-8")
        sig = _sign(body)

        status1, resp1 = _post_webhook(host, port, body, signature=sig)
        status2, resp2 = _post_webhook(host, port, body, signature=sig)

        assert status1 == 200 and resp1["statuses"] == {"zima-cr": "ok"}
        assert status2 == 200 and resp2["statuses"] == {"zima-cr": "duplicate"}
        assert len(calls) == 1


class TestSmeeToWebhookRegression:
    """Round-trip regression from smee SSE forwarder to live local webhook server."""

    def _run_one_smee_stream(self, monkeypatch, sse_events: list[dict], target_url: str) -> None:
        """Feed one controlled SSE stream into run_smee_client and stop on reconnect."""

        class _StopLoop(BaseException):
            pass

        class _FakeResponse:
            status_code = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                pass

            def close(self):
                pass

            def iter_lines(self):
                for ev in sse_events:
                    yield ("data: " + json.dumps(ev)).encode("utf-8")

        calls = 0

        def fake_get(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeResponse()
            raise _StopLoop()

        monkeypatch.setattr(wh_smee.requests, "get", fake_get)
        monkeypatch.setattr(wh_smee, "_start_watchdog", lambda *args, **kwargs: None)
        with pytest.raises(_StopLoop):
            wh_smee.run_smee_client("https://smee.io/test-channel", target_url, secret=_TEST_SECRET)

    def test_smee_raw_body_preserves_github_hmac_end_to_end(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        payload = _make_pr_payload(repo="zhuxixi/zima-blue-cli", pr_number=150, head_sha="1111aaaa")
        raw_body = json.dumps(payload, separators=(",", ":"))
        smee_event = {
            "body": payload,
            "rawBody": raw_body,
            "headers": {
                "x-hub-signature-256": _sign(raw_body.encode("utf-8")),
                "x-github-event": "pull_request",
            },
        }

        self._run_one_smee_stream(monkeypatch, [smee_event], f"http://{host}:{port}/webhook")

        assert len(calls) == 1
        assert calls[0][5] == "zima-cr"
        assert "--set-var=pr_number=150" in calls[0]

    def test_smee_missing_raw_body_resigns_and_triggers_end_to_end(
        self, routed_webhook_server, monkeypatch
    ):
        calls: list[list[str]] = []
        monkeypatch.setattr(
            "zima.webhook.server.subprocess.Popen",
            lambda args, **kwargs: (calls.append(args), _FakeSpawnHandle())[1],
        )

        host, port = routed_webhook_server
        payload = _make_pr_payload(repo="zhuxixi/jfox", pr_number=151, head_sha="2222bbbb")
        # No rawBody -> smee client re-signs locally using secret (#149/#150).
        smee_event = {
            "body": payload,
            "headers": {
                "x-hub-signature-256": "sha256=" + "f" * 64,
                "x-github-event": "pull_request",
            },
        }

        self._run_one_smee_stream(monkeypatch, [smee_event], f"http://{host}:{port}/webhook")

        assert len(calls) == 1
        assert calls[0][5] == "jfox-cr"
        assert "--set-var=pr_number=151" in calls[0]


class _InMemoryActionProvider(ActionProvider):
    """Offline ActionProvider recording label/comment actions for CR regression tests."""

    def __init__(self, verified_labels: set[tuple[str, str, str]]):
        self._verified_labels = verified_labels
        self.added_labels: list[tuple[str, str, str]] = []
        self.removed_labels: list[tuple[str, str, str]] = []
        self.comments: list[tuple[str, str, str]] = []
        self.verify_calls: list[tuple[str, str, str]] = []

    @property
    def name(self) -> str:
        return "github"

    def add_label(self, repo: str, issue: str, label: str) -> None:
        self.added_labels.append((repo, issue, label))

    def remove_label(self, repo: str, issue: str, label: str) -> None:
        self.removed_labels.append((repo, issue, label))

    def post_comment(self, repo: str, issue: str, body: str) -> None:
        self.comments.append((repo, issue, body))

    def fetch_diff(self, repo: str, issue: str) -> str:
        return "diff --git a/a.py b/a.py\n+ok\n"

    def scan_prs(self, repo: str, label: str) -> list[dict]:
        return []

    def verify_pr_label(self, repo: str, pr_number: str, label: str) -> bool:
        self.verify_calls.append((repo, pr_number, label))
        return (repo, pr_number, label) in self._verified_labels


class TestWebhookToExecutorPostExecRegression:
    """Verify webhook variables flow through PJobExecutor preExec, render, and postExec."""

    def test_webhook_vars_flow_through_pjob_executor_and_post_exec_actions(
        self, isolated_zima_home, tmp_path
    ):
        # Fake agent script that prints its prompt file so we can assert rendered variables.
        fake_agent = tmp_path / "echo_agent.py"
        fake_agent.write_text(
            "import sys\n"
            "prompt = sys.stdin.read()\n"
            "print('PROMPT_START')\n"
            "print(prompt)\n"
            "print('Status: PASS')\n",
            encoding="utf-8",
        )

        manager = ConfigManager()
        agent = AgentConfig.create(code="reg-agent", name="Reg Agent", agent_type="pi")
        agent_data = agent.to_dict()
        agent_data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(fake_agent)]
        manager.save_config("agent", "reg-agent", agent_data)

        workflow = WorkflowConfig.create(
            code="reg-wf",
            name="Reg WF",
            template=(
                "repo={{ repo }} pr_number={{ pr_number }} pr={{ pr }} head_sha={{ head_sha }}"
            ),
            variables=[
                {"name": "repo", "type": "string", "required": True},
                {"name": "pr_number", "type": "string", "required": True},
                {"name": "pr", "type": "string", "required": False},
                {"name": "head_sha", "type": "string", "required": False},
            ],
        )
        manager.save_config("workflow", "reg-wf", workflow.to_dict())

        pjob = PJobConfig.create(
            code="reg-cr-pjob",
            name="Reg CR PJob",
            agent="reg-agent",
            workflow="reg-wf",
        )
        pjob.spec.actions = ActionsConfig(
            provider="github",
            pre_exec=[
                PreExecAction(
                    type="scan_pr",
                    repo="{{repo}}",
                    label="zima:needs-review",
                )
            ],
            post_exec=[
                PostExecAction(
                    condition="success",
                    type="add_label",
                    add_labels=["zima:wait-human-merge"],
                    remove_labels=["zima:needs-review"],
                    repo="{{repo}}",
                    issue="{{pr_number}}",
                )
            ],
        )
        manager.save_config("pjob", "reg-cr-pjob", pjob.to_dict())

        provider = _InMemoryActionProvider(
            verified_labels={("zhuxixi/zima-blue-cli", "310", "zima:needs-review")}
        )
        executor = PJobExecutor()
        executor._actions_runner._registry = type(
            "_FakeRegistry", (), {"get": staticmethod(lambda name: provider)}
        )()

        # Exact runtime overrides produced by webhook-server's `--set-var` flags.
        overrides = Overrides(
            variable_values={
                "repo": "zhuxixi/zima-blue-cli",
                "pr_number": "310",
                "pr": "310",
                "head_sha": "abcdef1234567890",
            }
        )
        result = executor.execute("reg-cr-pjob", overrides=overrides)

        assert result.status == ExecutionStatus.SUCCESS
        assert provider.verify_calls == [("zhuxixi/zima-blue-cli", "310", "zima:needs-review")]
        assert (
            "repo=zhuxixi/zima-blue-cli pr_number=310 pr=310 head_sha=abcdef1234567890"
            in result.stdout
        )
        assert provider.added_labels == [("zhuxixi/zima-blue-cli", "310", "zima:wait-human-merge")]
        assert provider.removed_labels == [("zhuxixi/zima-blue-cli", "310", "zima:needs-review")]


def _wait_for_pid_file(path: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            text = path.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        time.sleep(0.05)
    raise AssertionError(f"PID file {path} did not appear within {timeout}s")


def _wait_dead(pid: int, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.05)
    assert not _is_pid_alive(pid), f"process {pid} survived termination"


def _force_cleanup_pid(pid: int | None) -> None:
    if pid is None or not _is_pid_alive(pid):
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            check=False,
            timeout=10,
        )
    else:
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


class TestDaemonSchedulerProcessTreeRegression:
    """Verify DaemonScheduler._kill_pjob cleans up same-pgid descendants (e.g.
    background shell hooks); agent subprocesses spawned in their own session
    rely on background_runner's SIGTERM handler."""

    def _spawn_session_process(self, script: Path) -> subprocess.Popen:
        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen([sys.executable, str(script)], **kwargs)

    def test_kill_pjob_terminates_child_and_grandchild_process_tree(
        self, isolated_zima_home, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(daemon_scheduler, "PJOB_KILL_GRACE_SECONDS", 0.5)
        grandchild_pid_file = tmp_path / "grandchild.pid"
        parent_script = tmp_path / "parent_tree.py"
        parent_script.write_text(
            "import subprocess, sys, time\n"
            "from pathlib import Path\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
            f"Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
            "time.sleep(300)\n",
            encoding="utf-8",
        )

        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path / "daemon")
        sched.current_cycle = 1
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "tree-pjob",
            "exec-tree",
            {
                "execution_id": "exec-tree",
                "pjob_code": "tree-pjob",
                "status": "running",
                "started_at": "2026-04-16T00:00:00+00:00",
            },
        )

        proc = self._spawn_session_process(parent_script)
        grandchild_pid: int | None = None
        try:
            grandchild_pid = _wait_for_pid_file(grandchild_pid_file)
            assert _is_pid_alive(proc.pid)
            assert _is_pid_alive(grandchild_pid)

            sched.active_pjobs["tree-pjob"] = proc
            sched._execution_ids["tree-pjob"] = "exec-tree"
            sched._kill_all_pjobs("rest")

            _wait_dead(proc.pid)
            _wait_dead(grandchild_pid)

            state = history.get_runtime_state("tree-pjob", "exec-tree")
            assert state["status"] == "cancelled"
        finally:
            _force_cleanup_pid(grandchild_pid)
            _force_cleanup_pid(proc.pid)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="POSIX process-group kill after direct child exit requires os.killpg",
    )
    def test_kill_pjob_cleans_surviving_grandchild_after_direct_child_exits(
        self, isolated_zima_home, tmp_path, monkeypatch
    ):
        """Verify same-pgid descendants (e.g. background shell hooks) are cleaned up even after
        the direct child exits into zombie state without an intervening ``proc.poll()``.

        Note: agent subprocesses spawned by ``PJobExecutor`` with their own
        ``start_new_session=True`` live in a separate process group and rely on
        ``background_runner``'s SIGTERM handler rather than this pgid signal.
        """
        monkeypatch.setattr(daemon_scheduler, "PJOB_KILL_GRACE_SECONDS", 0.5)
        grandchild_pid_file = tmp_path / "orphan_grandchild.pid"
        parent_script = tmp_path / "exiting_parent.py"
        parent_script.write_text(
            "import subprocess, sys\n"
            "from pathlib import Path\n"
            "gc = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
            f"Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
            # Direct child exits immediately while grandchild remains in the same PGID.
            "sys.exit(0)\n",
            encoding="utf-8",
        )

        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path / "daemon")
        sched.current_cycle = 1
        sched.current_stage = "work"

        proc = self._spawn_session_process(parent_script)
        grandchild_pid: int | None = None
        try:
            grandchild_pid = _wait_for_pid_file(grandchild_pid_file)
            # Wait briefly so the direct child has exited into zombie state,
            # WITHOUT calling proc.poll() (reaping it).
            time.sleep(0.2)
            assert _is_pid_alive(grandchild_pid)

            sched.active_pjobs["orphan-pjob"] = proc
            sched._kill_all_pjobs("rest")

            _wait_dead(grandchild_pid)
        finally:
            _force_cleanup_pid(grandchild_pid)
            _force_cleanup_pid(proc.pid)

    @pytest.mark.skipif(
        sys.platform == "win32",
        reason="SIG_IGN / custom SIGTERM handler escalation is POSIX-only",
    )
    def test_kill_pjob_escalates_sigkill_when_runner_ignores_sigterm(
        self, isolated_zima_home, tmp_path, monkeypatch
    ):
        """When a child traps SIGTERM past PJOB_KILL_GRACE_SECONDS, SIGKILL cleans the
        entire pgid and records cancelled state + terminated JSONL history."""
        monkeypatch.setattr(daemon_scheduler, "PJOB_KILL_GRACE_SECONDS", 0.3)
        grandchild_pid_file = tmp_path / "stubborn_gc.pid"
        parent_script = tmp_path / "stubborn_parent.py"
        parent_script.write_text(
            "import signal, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "gc = subprocess.Popen([\n"
            "    sys.executable, '-c',\n"
            "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(300)',\n"
            "])\n"
            f"Path({str(grandchild_pid_file)!r}).write_text(str(gc.pid), encoding='utf-8')\n"
            "time.sleep(300)\n",
            encoding="utf-8",
        )

        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path / "daemon")
        sched.current_cycle = 2
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "stubborn-pjob",
            "exec-stubborn",
            {
                "execution_id": "exec-stubborn",
                "pjob_code": "stubborn-pjob",
                "status": "running",
                "started_at": "2026-04-16T00:00:00+00:00",
            },
        )

        proc = self._spawn_session_process(parent_script)
        grandchild_pid: int | None = None
        try:
            grandchild_pid = _wait_for_pid_file(grandchild_pid_file)
            sched.active_pjobs["stubborn-pjob"] = proc
            sched._execution_ids["stubborn-pjob"] = "exec-stubborn"
            sched._kill_all_pjobs("rest")

            _wait_dead(proc.pid)
            _wait_dead(grandchild_pid)

            state = history.get_runtime_state("stubborn-pjob", "exec-stubborn")
            assert state["status"] == "cancelled"
            jsonl_files = list((tmp_path / "daemon" / "history").glob("*.jsonl"))
            assert len(jsonl_files) == 1
            record = json.loads(jsonl_files[0].read_text(encoding="utf-8").strip())
            assert record["pjobCode"] == "stubborn-pjob"
            assert record["status"] == "terminated"
        finally:
            _force_cleanup_pid(grandchild_pid)
            _force_cleanup_pid(proc.pid)
