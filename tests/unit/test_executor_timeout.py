"""Unit tests for execute()'s timeout/cancel paths and partial_reason plumbing (#244)."""

from __future__ import annotations

import subprocess
from unittest.mock import Mock, patch

import pytest

from zima.config.manager import ConfigManager
from zima.execution.executor import ExecutionStatus, PJobExecutor, _partial_reason
from zima.models.actions import ActionsConfig, PostExecAction, PreExecAction
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig


class FakeProcess:
    def __init__(self, pid=777, *, alive=True):
        self.pid = pid
        self.alive = alive

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def pi_pjob(isolated_zima_home):
    """A minimal pi-type PJob so execute() injects --session-dir and collects usage."""
    manager = ConfigManager()
    agent = AgentConfig.create(code="pi-agent", name="Pi Agent", agent_type="pi", parameters={})
    manager.save_config("agent", "pi-agent", agent.to_dict())
    workflow = WorkflowConfig.create(code="wf", name="WF", template="say hi")
    manager.save_config("workflow", "wf", workflow.to_dict())
    pjob = PJobConfig.create(code="pi-pjob", name="Pi PJob", agent="pi-agent", workflow="wf")
    manager.save_config("pjob", "pi-pjob", pjob.to_dict())
    return "pi-pjob"


# Output that carries a complete review verdict; captured on a TIMEOUT it is
# diagnostic evidence only, never a review signal (#244 spec §2 non-goal).
REVIEW_SIGNAL_OUTPUT = (
    "<zima-review><verdict>needs_fix</verdict></zima-review>\nStatus: needs_fix\n"
)


@pytest.fixture
def pi_review_pjob(isolated_zima_home):
    """A pi PJob with scan_pr preExec and a requireReview failure action.

    Pins that timeout-captured output never acts as a review signal for the
    postExec requireReview gate or the failure guard.
    """
    manager = ConfigManager()
    agent = AgentConfig.create(code="pi-agent", name="Pi Agent", agent_type="pi", parameters={})
    manager.save_config("agent", "pi-agent", agent.to_dict())
    workflow = WorkflowConfig.create(code="wf", name="WF", template="say hi")
    manager.save_config("workflow", "wf", workflow.to_dict())
    pjob = PJobConfig.create(code="pi-pjob", name="Pi PJob", agent="pi-agent", workflow="wf")
    pjob.spec.actions = ActionsConfig(
        provider="github",
        pre_exec=[PreExecAction(type="scan_pr", repo="o/r", label="zima:needs-review")],
        post_exec=[
            PostExecAction(
                condition="failure",
                type="add_label",
                add_labels=["zima:needs-fix"],
                require_review=True,
            )
        ],
    )
    manager.save_config("pjob", "pi-pjob", pjob.to_dict())
    return "pi-pjob"


class _UsageSpy:
    """Wraps collect_usage to record kwargs; returns a canned payload."""

    def __init__(self):
        self.calls = []

    def __call__(self, session_dir, agent_type="pi", *, partial_reason=None):
        self.calls.append(
            {"session_dir": session_dir, "agent_type": agent_type, "partial_reason": partial_reason}
        )
        return {"collected": False, "reason": "empty"}


def test_partial_reason_mapping():
    assert _partial_reason(ExecutionStatus.TIMEOUT) == "timeout"
    assert _partial_reason(ExecutionStatus.CANCELLED) == "cancelled"
    assert _partial_reason(ExecutionStatus.FAILED, cancelled=True) == "cancelled"
    assert _partial_reason(ExecutionStatus.SUCCESS, cancelled=True) == "cancelled"
    for status in (
        ExecutionStatus.SUCCESS,
        ExecutionStatus.FAILED,
        ExecutionStatus.SKIPPED,
        ExecutionStatus.PENDING,
    ):
        assert _partial_reason(status) is None
    # timeout wins over the cancel flag (cannot both happen, but the mapping is total)
    assert _partial_reason(ExecutionStatus.TIMEOUT, cancelled=True) == "timeout"


def test_timeout_maps_status_and_preserves_output(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    exc = subprocess.TimeoutExpired(
        cmd=["pi"], timeout=1, output="partial out", stderr="partial err"
    )
    with (
        patch.object(executor, "_run_command", side_effect=exc),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="exited") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.returncode == 124
    assert result.stdout == "partial out"
    assert result.stderr == "partial err"
    assert "Timeout after" in result.error_detail
    assert term.call_count == 0  # no process was ever started
    assert spy.calls[-1]["partial_reason"] == "timeout"
    assert result.temp_dir is None


def test_timeout_stderr_falls_back_to_message(pi_pjob):
    executor = PJobExecutor()
    with (
        patch.object(executor, "_run_command", side_effect=subprocess.TimeoutExpired(["pi"], 1)),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.stdout == ""
    assert result.stderr == "Execution timed out"


def test_timeout_terminate_is_defensive_and_idempotent(pi_pjob):
    executor = PJobExecutor()
    alive = FakeProcess()

    def raise_with_process(*args, **kwargs):
        executor._current_process = alive  # as _run_command would have set it
        raise subprocess.TimeoutExpired(["pi"], 1)

    with (
        patch.object(executor, "_run_command", side_effect=raise_with_process),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
        patch("zima.execution.executor.terminate_process", return_value="exited") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert term.call_count == 1 and term.call_args.args[0] is alive
    assert executor._current_process is None  # reset in finally


def test_keyboard_interrupt_terminates_process_and_marks_cancelled(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    alive = FakeProcess()

    def interrupt(*args, **kwargs):
        executor._current_process = alive
        raise KeyboardInterrupt

    with (
        patch.object(executor, "_run_command", side_effect=interrupt),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="terminated") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.CANCELLED
    assert result.returncode == 130
    assert term.call_count == 1 and term.call_args.args[0] is alive
    assert spy.calls[-1]["partial_reason"] == "cancelled"


def test_keyboard_interrupt_before_popen_does_not_explode(pi_pjob):
    executor = PJobExecutor()
    with (
        patch.object(executor, "_run_command", side_effect=KeyboardInterrupt),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
        patch("zima.execution.executor.terminate_process") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.CANCELLED
    assert result.returncode == 130
    assert term.call_count == 0


def test_cancel_sets_flag_and_uses_helper():
    executor = PJobExecutor()
    assert executor.cancel() is False
    assert executor._cancel_requested is False
    alive = FakeProcess()
    executor._current_process = alive
    with patch("zima.execution.executor.terminate_process", return_value="terminated") as term:
        assert executor.cancel() is True
    assert executor._cancel_requested is True
    assert term.call_count == 1 and term.call_args.args[0] is alive
    executor._current_process = FakeProcess(alive=False)
    assert executor.cancel() is False


def test_external_cancel_path_marks_ledger_cancelled(pi_pjob):
    """pjob cancel -> SIGTERM -> executor.cancel() -> rc=-15 -> FAILED, but partial."""
    executor = PJobExecutor()
    spy = _UsageSpy()

    def run_then_cancelled(*args, **kwargs):
        executor._current_process = FakeProcess()
        assert executor.cancel() is True  # what the SIGTERM handler does
        return -15, "", "", 777

    with (
        patch.object(executor, "_run_command", side_effect=run_then_cancelled),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="terminated"),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.FAILED
    assert result.returncode == -15
    assert spy.calls[-1]["partial_reason"] == "cancelled"


def test_success_has_no_partial_reason(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    with (
        patch.object(executor, "_run_command", return_value=(0, "ok", "", 1)),
        patch("zima.execution.executor.collect_usage", spy),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.SUCCESS
    assert spy.calls[-1]["partial_reason"] is None


def test_cancel_flag_is_reset_per_execution(pi_pjob):
    executor = PJobExecutor()
    executor._cancel_requested = True  # left over from a previous run on the same executor
    spy = _UsageSpy()
    with (
        patch.object(executor, "_run_command", return_value=(0, "ok", "", 1)),
        patch("zima.execution.executor.collect_usage", spy),
    ):
        executor.execute("pi-pjob")
    assert spy.calls[-1]["partial_reason"] is None


def _timeout_with_review_output() -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd=["pi"], timeout=1, output=REVIEW_SIGNAL_OUTPUT, stderr="")


def _actions_runner_stub() -> Mock:
    """ActionsRunner stand-in: scan returns a target, run records its kwargs."""
    runner = Mock()
    runner.run_pre.return_value = {"repo": "o/r", "pr_number": "1"}
    runner.run.return_value = []
    return runner


def test_timeout_output_is_not_a_review_signal_for_postexec(pi_review_pjob):
    """Spec §2 non-goal: postExec trigger conditions stay unchanged, so output
    captured on a TIMEOUT must not open the requireReview gate."""
    executor = PJobExecutor()
    runner = _actions_runner_stub()
    with (
        patch.object(executor, "_actions_runner", runner),
        patch.object(executor, "_run_command", side_effect=_timeout_with_review_output()),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.stdout == REVIEW_SIGNAL_OUTPUT  # kept as diagnostic evidence
    assert runner.run.call_count == 1
    assert runner.run.call_args.kwargs["has_review_signal"] is False


def test_timeout_output_is_not_a_review_signal_for_failure_guard(pi_review_pjob):
    """Spec §2 non-goal: the failure-guard mapping stays unchanged, so output
    captured on a TIMEOUT must not classify as a valid review."""
    from zima.execution.failure_guard import GuardOutcome

    executor = PJobExecutor()
    runner = _actions_runner_stub()
    recorder = Mock(
        return_value=GuardOutcome("invalid_timeout", countable_failure=True, clears_streak=False)
    )
    with (
        patch.object(executor, "_actions_runner", runner),
        patch.object(executor, "_run_command", side_effect=_timeout_with_review_output()),
        patch("zima.execution.executor.classify_execution_result", recorder),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert recorder.call_count == 1
    assert recorder.call_args.kwargs["status"] == "timeout"
    assert recorder.call_args.kwargs["stdout"] == ""
