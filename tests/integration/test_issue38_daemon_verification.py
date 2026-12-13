"""Integration tests for issue #38 -- automated daemon/PJob verification."""

from __future__ import annotations

import ctypes
import json
import os
import sys
import time
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.base import TestIsolator
from zima.cli import app
from zima.config.manager import ConfigManager
from zima.models.agent import AgentConfig
from zima.models.schedule import ScheduleConfig, ScheduleCycleType, ScheduleStage
from zima.models.workflow import WorkflowConfig
from zima.utils import get_zima_home

runner = CliRunner()

# --- Utility functions (module level for reuse across test classes) ---


def _wait_for_file(path: Path, timeout: float = 15.0, interval: float = 0.5) -> bool:
    """Poll until file exists and has content, or timeout."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(interval)
    return False


def _process_alive(pid: int) -> bool:
    """Check if a process is still running. Returns False if exited."""
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            # Process exists but we don't have permission to signal it
            return True
        # On Linux, a zombie (defunct) process still responds to signal 0
        # but is effectively dead. Check /proc/{pid}/status to filter zombies.
        try:
            status_path = Path(f"/proc/{pid}/status")
            if status_path.exists():
                status_text = status_path.read_text()
                for line in status_text.splitlines():
                    if line.startswith("State:") and "Z" in line:
                        return False  # Zombie/defunct
        except (OSError, PermissionError):
            pass
        return True
    # Windows: OpenProcess + GetExitCodeProcess to check if still running
    kernel32 = ctypes.windll.kernel32
    SYNCHRONIZE = 0x100000
    handle = kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return False  # process has exited
    # Check exit code — STILL_ACTIVE (259) means the process is running
    exit_code = ctypes.c_ulong()
    kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
    kernel32.CloseHandle(handle)
    return exit_code.value == 259  # STILL_ACTIVE


def _mock_script_path() -> Path:
    """Return absolute path to mock_agent.py."""
    return Path(__file__).parent.parent / "fixtures" / "mock_agent.py"


class TestIssue38MockVerification(TestIsolator):
    """Mock-based verification of daemon and PJob execution (CI-friendly)."""

    def _ensure_dirs(self, *kinds: str):
        """Create config subdirectories that TestIsolator doesn't create by default."""
        zima_home = get_zima_home()
        for kind in kinds:
            (zima_home / "configs" / kind).mkdir(parents=True, exist_ok=True)

    def _create_mock_agent(self, code: str = "mock-agent") -> str:
        """Create an agent config with mockCommand pointing to mock_agent.py."""
        manager = ConfigManager()
        mock_script = _mock_script_path()
        config = AgentConfig.create(
            code=code,
            name="Mock Agent",
            agent_type="kimi",
            defaults={},
        )
        data = config.to_dict()
        # Use mockCommand parameter -- get_cli_command_template() returns this
        # instead of "kimi" when building the command.
        # mockCommand replaces the base CLI (e.g. "kimi") with a custom command.
        # Pass as a list to handle paths with spaces correctly.
        data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(mock_script)]
        manager.save_config("agent", code, data)
        return code

    def _create_simple_workflow(self, code: str = "test-wf") -> str:
        """Create a simple workflow."""
        manager = ConfigManager()
        config = WorkflowConfig.create(
            code=code,
            name="Test Workflow",
            template="# Test Task\n\nPlease confirm you received this prompt.",
        )
        manager.save_config("workflow", code, config.to_dict())
        return code

    def _create_verify_pjob(
        self, agent_code: str, workflow_code: str, pjob_code: str = "verify-pjob"
    ) -> str:
        """Create a PJob using mock agent and simple workflow."""
        result = runner.invoke(
            app,
            [
                "pjob",
                "create",
                "--name",
                "Verify PJob",
                "--code",
                pjob_code,
                "--agent",
                agent_code,
                "--workflow",
                workflow_code,
            ],
        )
        assert result.exit_code == 0, f"PJob create failed: {result.output}"
        return pjob_code

    def _create_fast_schedule(self, pjob_code: str, schedule_code: str = "verify-sched") -> str:
        """Create a 1-minute cycle schedule with the PJob in work stage."""
        manager = ConfigManager()
        schedule = ScheduleConfig.create(code=schedule_code, name="Verify Schedule")
        schedule.cycle_minutes = 1
        schedule.daily_cycles = 32
        schedule.stages = [
            ScheduleStage(name="work", offset_minutes=0, duration_minutes=1),
        ]
        schedule.cycle_types = [
            ScheduleCycleType(type_id="verify", work=[pjob_code]),
        ]
        schedule.cycle_mapping = ["verify"] * 32
        manager.save_config("schedule", schedule_code, schedule.to_dict())
        return schedule_code

    def _setup_all(self) -> tuple[str, str, str, str]:
        """Create all configs needed for daemon tests.

        Returns (agent, wf, pjob, schedule) codes.
        """
        self._ensure_dirs("pjobs", "schedules")
        agent_code = self._create_mock_agent()
        wf_code = self._create_simple_workflow()
        pjob_code = self._create_verify_pjob(agent_code, wf_code)
        schedule_code = self._create_fast_schedule(pjob_code)
        return agent_code, wf_code, pjob_code, schedule_code

    # --- Test methods ---

    def test_pjob_run_mock_agent(self):
        """AC #1 + #3: Single PJob execution with mock agent."""
        self._ensure_dirs("pjobs")
        agent_code = self._create_mock_agent()
        wf_code = self._create_simple_workflow()
        pjob_code = self._create_verify_pjob(agent_code, wf_code)

        # Run the PJob (background by default)
        result = runner.invoke(app, ["pjob", "run", pjob_code])
        assert result.exit_code == 0, f"PJob run failed: {result.output}"
        assert "started" in result.output.lower()
        assert "Execution ID" in result.output
        assert "PID" in result.output

        zima_home = get_zima_home()
        history_dir = zima_home / "history" / "pjobs" / pjob_code

        # Wait for background process to complete (state file should show success)
        deadline = time.monotonic() + 15.0
        found_success = False
        final_state = None
        while time.monotonic() < deadline:
            json_files = list(history_dir.glob("*.json"))
            if json_files:
                latest_file = sorted(json_files)[-1]
                try:
                    state = json.loads(latest_file.read_text(encoding="utf-8"))
                    if state.get("status") == "success":
                        found_success = True
                        final_state = state
                        break
                except (json.JSONDecodeError, IOError):
                    pass
            time.sleep(0.5)

        assert found_success, (
            f"PJob should complete with success within 15s. " f"history_dir={history_dir}"
        )
        assert final_state["returncode"] == 0
        assert final_state["pjob_code"] == pjob_code

        # The status file is written just before the background runner exits;
        # wait for that process so the isolator teardown cannot race a still
        # held log handle on Windows (#244 CI).
        from zima.execution.history import _is_pid_alive

        runner_pid = final_state.get("pid")
        wait_deadline = time.monotonic() + 10.0
        while (
            runner_pid is not None
            and _is_pid_alive(runner_pid)
            and time.monotonic() < wait_deadline
        ):
            time.sleep(0.1)

    def test_daemon_start_and_state(self):
        """AC #2 + #4: Start daemon with schedule, verify PID and state."""
        agent_code, wf_code, pjob_code, schedule_code = self._setup_all()

        zima_home = get_zima_home()
        pid_file = zima_home / "daemon" / "daemon.pid"
        state_file = zima_home / "daemon" / "state.json"

        # Start daemon
        result = runner.invoke(app, ["daemon", "start", "--schedule", schedule_code])
        assert result.exit_code == 0, f"Daemon start failed: {result.output}"

        try:
            # Wait for PID file
            found = _wait_for_file(pid_file, timeout=10.0)
            assert found, "PID file should appear within timeout"

            # Wait for state.json
            found = _wait_for_file(state_file, timeout=10.0)
            assert found, "state.json should appear within timeout"

            # Verify state content
            state = json.loads(state_file.read_text(encoding="utf-8"))
            assert state.get("running") is True, "State should show running=true"
            assert "currentCycle" in state, "State should contain currentCycle"
        finally:
            # Always stop daemon
            runner.invoke(app, ["daemon", "stop"])

    def test_daemon_logs_written(self):
        """AC #3: Daemon writes log entries to daemon.log."""
        agent_code, wf_code, pjob_code, schedule_code = self._setup_all()

        zima_home = get_zima_home()
        log_file = zima_home / "daemon" / "daemon.log"

        # Start daemon
        result = runner.invoke(app, ["daemon", "start", "--schedule", schedule_code])
        assert result.exit_code == 0, f"Daemon start failed: {result.output}"

        try:
            # Wait for log file
            found = _wait_for_file(log_file, timeout=10.0)
            assert found, "daemon.log should appear within timeout"

            # Read log and check for expected content
            log_content = log_file.read_text(encoding="utf-8")
            assert (
                "DaemonScheduler started" in log_content
            ), "Log should contain 'DaemonScheduler started'"
        finally:
            runner.invoke(app, ["daemon", "stop"])

    def test_daemon_history_jsonl(self):
        """AC #5: Daemon records PJob execution in JSONL history files."""
        agent_code, wf_code, pjob_code, schedule_code = self._setup_all()

        zima_home = get_zima_home()
        log_dir = zima_home / "logs" / "background"

        # Start daemon
        result = runner.invoke(app, ["daemon", "start", "--schedule", schedule_code])
        assert result.exit_code == 0, f"Daemon start failed: {result.output}"

        try:
            # Poll for background log files containing the pjob code.
            deadline = time.monotonic() + 15.0
            found_log_files = []
            while time.monotonic() < deadline:
                if log_dir.exists():
                    for log_file in log_dir.glob("*.log"):
                        if pjob_code in log_file.name and log_file.stat().st_size > 0:
                            found_log_files.append(log_file)
                if found_log_files:
                    break
                time.sleep(1.0)

            assert len(found_log_files) > 0, (
                f"Expected background log files for {pjob_code} within 15s, "
                f"log_dir={log_dir}, exists={log_dir.exists()}"
            )

            # Verify log content shows the PJob ran (background_runner output)
            log_content = found_log_files[0].read_text(encoding="utf-8")
            assert (
                "success" in log_content or "status" in log_content
            ), f"PJob log should contain execution output: {log_content[:300]}"
        finally:
            runner.invoke(app, ["daemon", "stop"])

    def test_daemon_stop_graceful(self):
        """AC #6: Daemon stops gracefully and cleans up PID file."""
        agent_code, wf_code, pjob_code, schedule_code = self._setup_all()

        zima_home = get_zima_home()
        pid_file = zima_home / "daemon" / "daemon.pid"

        # Start daemon
        result = runner.invoke(app, ["daemon", "start", "--schedule", schedule_code])
        assert result.exit_code == 0, f"Daemon start failed: {result.output}"

        # Wait for PID file
        found = _wait_for_file(pid_file, timeout=10.0)
        assert found, "PID file should appear within timeout"

        # Record PID
        pid = int(pid_file.read_text(encoding="utf-8").strip())

        # Stop daemon
        result = runner.invoke(app, ["daemon", "stop"])
        assert result.exit_code == 0, f"Daemon stop failed: {result.output}"

        # Verify PID file removed
        assert not pid_file.exists(), "PID file should be removed after stop"

        # Poll until process is dead (CI containers can be slow to reap)
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if not _process_alive(pid):
                break
            time.sleep(0.5)
        else:
            pytest.fail(f"Daemon process {pid} still alive 10s after stop")


# --- Real-call test class ---


@pytest.mark.real_agent
class TestIssue38RealCall(TestIsolator):
    """Real-agent verification -- requires Kimi CLI installed and authenticated."""

    @pytest.fixture(autouse=True)
    def skip_if_no_real_agent(self, request):
        if not request.config.getoption("--run-real-agent", default=False):
            pytest.skip("Use --run-real-agent to run real-call verification tests")

    def _ensure_dirs(self, *kinds: str):
        zima_home = get_zima_home()
        for kind in kinds:
            (zima_home / "configs" / kind).mkdir(parents=True, exist_ok=True)

    def test_real_pjob_run(self):
        """AC #1 real: Run a lightweight PJob against real Kimi CLI."""
        self._ensure_dirs("pjobs")
        manager = ConfigManager()

        # Create lightweight real agent (no mockCommand -- uses real kimi CLI)
        agent = AgentConfig.create(
            code="verify-agent",
            name="Verify Agent",
            agent_type="kimi",
            defaults={},
        )
        agent_data = agent.to_dict()
        agent_data["spec"]["parameters"]["maxStepsPerTurn"] = 10
        agent_data["spec"]["parameters"]["workDir"] = str(Path.cwd())
        manager.save_config("agent", "verify-agent", agent_data)

        wf = WorkflowConfig.create(
            code="verify-wf",
            name="Verify Workflow",
            template="Read README.md and tell me the project name in one sentence.",
        )
        manager.save_config("workflow", "verify-wf", wf.to_dict())

        result = runner.invoke(
            app,
            [
                "pjob",
                "create",
                "--name",
                "Verify PJob",
                "--code",
                "verify-pjob",
                "--agent",
                "verify-agent",
                "--workflow",
                "verify-wf",
            ],
        )
        assert result.exit_code == 0

        result = runner.invoke(app, ["pjob", "run", "verify-pjob"])
        assert "Execution" in result.output or "completed" in result.output.lower()
