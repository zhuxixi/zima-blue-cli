"""E2E for #244: a hanging agent is killed at ``execution.timeout`` and its
usage ledger is marked partial — through the real ``execute()`` path with a
fake pi agent plugged in via ``mockCommand``."""

from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path

import pytest

from zima.config.manager import ConfigManager
from zima.execution import process_control
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.execution.history import _is_pid_alive
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig
from zima.utils import get_zima_home

FIXTURE = Path(__file__).parent.parent / "fixtures" / "hanging_agent.py"

pytestmark = pytest.mark.integration


def _setup(timeout: int = 1) -> str:
    manager = ConfigManager()
    agent = AgentConfig.create(code="hang-pi", name="Hanging Pi", agent_type="pi", parameters={})
    data = agent.to_dict()
    data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(FIXTURE)]
    manager.save_config("agent", "hang-pi", data)
    workflow = WorkflowConfig.create(code="hang-wf", name="Hang WF", template="hang")
    manager.save_config("workflow", "hang-wf", workflow.to_dict())
    pjob = PJobConfig.create(
        code="hang-pjob", name="Hang PJob", agent="hang-pi", workflow="hang-wf"
    )
    pjob.spec.execution.timeout = timeout
    manager.save_config("pjob", "hang-pjob", pjob.to_dict())
    return "hang-pjob"


def _pid_from_stdout(stdout: str) -> int:
    for line in stdout.splitlines():
        if line.startswith("FAKE_AGENT_PID "):
            return int(line.split()[1])
    raise AssertionError(f"no FAKE_AGENT_PID line in stdout: {stdout[:200]!r}")


def _wait_dead(pid: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.05)
    assert not _is_pid_alive(pid), f"agent pid {pid} survived"


@pytest.mark.parametrize("mode", ["stream", "silent"])
def test_hanging_agent_killed_at_timeout_with_partial_ledger(isolated_zima_home, monkeypatch, mode):
    code = _setup(timeout=1)
    monkeypatch.setattr(process_control, "TERMINATE_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("ZIMA_FAKE_AGENT_MODE", mode)

    executor = PJobExecutor()
    start = time.monotonic()
    result = executor.execute(code)
    elapsed = time.monotonic() - start

    assert result.status == ExecutionStatus.TIMEOUT
    assert result.returncode == 124
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    agent_pid = _pid_from_stdout(result.stdout)
    try:
        _wait_dead(agent_pid)
        assert result.usage is not None and result.usage.get("collected") is True
        assert result.usage.get("partial") is True
        assert result.usage.get("partial_reason") == "timeout"
        assert result.temp_dir is None
        assert not (
            get_zima_home() / "temp" / "pjobs" / f"hang-pjob-{result.execution_id}"
        ).exists()
        assert result.execution_id  # an execution id was assigned
    finally:
        # A failed kill must not leave a 3600-s sleeper behind (POSIX + Windows).
        if _is_pid_alive(agent_pid):
            os.kill(agent_pid, signal.SIGTERM)


@pytest.mark.skipif(sys.platform == "win32", reason="SIG_IGN on SIGTERM is POSIX-only")
def test_stubborn_agent_is_force_killed(isolated_zima_home, monkeypatch):
    code = _setup(timeout=1)
    monkeypatch.setattr(process_control, "TERMINATE_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("ZIMA_FAKE_AGENT_MODE", "stream-stubborn")

    outcomes: list[str] = []
    real_terminate = process_control.terminate_process

    def spy(process, **kwargs):
        outcome = real_terminate(process, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr("zima.execution.executor.terminate_process", spy)

    executor = PJobExecutor()
    start = time.monotonic()
    result = executor.execute(code)
    elapsed = time.monotonic() - start

    assert result.status == ExecutionStatus.TIMEOUT
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    assert "killed" in outcomes  # SIGTERM ignored -> SIGKILL escalation happened
    agent_pid = _pid_from_stdout(result.stdout)
    try:
        _wait_dead(agent_pid)
        assert result.usage is not None and result.usage.get("partial") is True
    finally:
        # A failed kill must not leave a 3600-s sleeper behind (POSIX: SIG_IGN
        # only blocks SIGTERM, so escalate to SIGKILL).
        if _is_pid_alive(agent_pid):
            os.kill(agent_pid, signal.SIGKILL)
