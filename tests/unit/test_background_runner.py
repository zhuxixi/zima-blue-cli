"""Tests for background_runner signal handling."""

import signal
from unittest.mock import MagicMock

from zima.execution.background_runner import _create_sigterm_handler


class TestSigtermHandler:
    def test_handler_cancels_executor(self):
        """SIGTERM handler should call executor.cancel() to terminate agent subprocess."""
        mock_executor = MagicMock()
        handler = _create_sigterm_handler(mock_executor)

        handler(signal.SIGTERM, None)

        mock_executor.cancel.assert_called_once()


class TestDedupOffForwarding:
    def _fake_result(self):
        from types import SimpleNamespace

        return SimpleNamespace(
            stdout="",
            stderr="",
            status=SimpleNamespace(value="success"),
            returncode=0,
            duration_seconds=0.0,
            scan_pr_result=None,
            error_detail="",
        )

    def test_run_pjob_in_background_forwards_dedup_off(self, isolated_zima_home):
        from unittest.mock import patch

        from zima.execution.background_runner import run_pjob_in_background

        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            mock_executor = MagicMock()
            mock_executor.execute.return_value = self._fake_result()
            MockExecutor.return_value = mock_executor
            run_pjob_in_background(
                pjob_code="test-pjob",
                execution_id="abc00001",
                overrides_json="{}",
                dedup_off=True,
            )
            kwargs = mock_executor.execute.call_args.kwargs
            assert kwargs["dedup_off"] is True

    def test_run_pjob_in_background_forwards_execution_id(self, isolated_zima_home):
        from unittest.mock import MagicMock, patch

        from zima.execution.background_runner import run_pjob_in_background

        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            mock_executor = MagicMock()
            mock_executor.execute.return_value = self._fake_result()
            MockExecutor.return_value = mock_executor
            run_pjob_in_background(
                pjob_code="test-pjob",
                execution_id="cli00001",
                overrides_json="{}",
            )
            kwargs = mock_executor.execute.call_args.kwargs
            assert kwargs["execution_id"] == "cli00001"

    def test_main_parses_dedup_off_flag(self, isolated_zima_home):
        from unittest.mock import patch

        import zima.execution.background_runner as br

        with patch.object(br, "run_pjob_in_background", return_value=0) as mock_run:
            with patch.object(
                br.sys,
                "argv",
                ["background_runner", "test-pjob", "--execution-id", "x", "--dedup-off"],
            ):
                assert br.main() == 0
            kwargs = mock_run.call_args.kwargs
            assert kwargs["dedup_off"] is True

    def test_run_pjob_in_background_backfills_pid(self, isolated_zima_home):
        """The runner must record its own pid so a crash ages the running
        record out (pid-less running records are never auto-marked dead;
        #181 CR round-1 finding)."""
        import os
        from unittest.mock import patch

        from zima.execution.background_runner import run_pjob_in_background
        from zima.execution.history import ExecutionHistory

        history = ExecutionHistory()
        history.write_runtime_state(
            "test-pjob",
            "cli00001",
            {
                "execution_id": "cli00001",
                "pjob_code": "test-pjob",
                "status": "running",
                "pid": None,
                "started_at": "2026-08-22T10:00:00+00:00",
            },
        )
        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            mock_executor = MagicMock()
            mock_executor.execute.return_value = self._fake_result()
            MockExecutor.return_value = mock_executor
            run_pjob_in_background(
                pjob_code="test-pjob",
                execution_id="cli00001",
                overrides_json="{}",
            )
        state = history.get_runtime_state("test-pjob", "cli00001")
        assert state is not None
        assert state["pid"] == os.getpid()


class TestUsageForwarding:
    def _fake_result(self, usage):
        from types import SimpleNamespace

        return SimpleNamespace(
            stdout="",
            stderr="",
            status=SimpleNamespace(value="success"),
            returncode=0,
            duration_seconds=0.0,
            scan_pr_result=None,
            error_detail="",
            usage=usage,
        )

    def test_terminal_state_includes_usage(self, isolated_zima_home):
        """The terminal history record must carry the usage ledger (#213)."""
        from unittest.mock import patch

        from zima.execution.background_runner import run_pjob_in_background
        from zima.execution.history import ExecutionHistory

        pjob_code = "br-usage-pjob"
        execution_id = "b1b2b3b4"
        history = ExecutionHistory()
        history.write_runtime_state(
            pjob_code,
            execution_id,
            {
                "execution_id": execution_id,
                "pjob_code": pjob_code,
                "status": "running",
                "pid": None,
                "started_at": "2026-09-14T10:00:00+08:00",
                "log_path": "/tmp/br.log",
                "agent": "br-agent",
                "workflow": "br-wf",
            },
        )

        usage = {"collected": True, "totals": {"total_tokens": 42, "cost_usd": 0.001}}

        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            MockExecutor.return_value.execute.return_value = self._fake_result(usage)

            rc = run_pjob_in_background(pjob_code, execution_id)

        assert rc == 0
        state = history.get_runtime_state(pjob_code, execution_id)
        assert state["usage"] == usage


class TestBackgroundRunnerExitCodes:
    def _make_result(self, status_value: str, returncode: int = 0):
        from types import SimpleNamespace

        return SimpleNamespace(
            stdout="",
            stderr="skipped reason" if status_value == "skipped" else "boom",
            status=SimpleNamespace(value=status_value),
            returncode=returncode,
            duration_seconds=0.0,
            scan_pr_result=None,
            error_detail="",
            usage=None,
        )

    def test_skipped_exits_zero_and_persists_skipped_status(self, isolated_zima_home):
        """A cleanly skipped PJob must exit 0 so DispatchWorker does not mark it failed."""
        from unittest.mock import patch

        from zima.execution.background_runner import run_pjob_in_background
        from zima.execution.history import ExecutionHistory

        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            MockExecutor.return_value.execute.return_value = self._make_result("skipped", 0)
            rc = run_pjob_in_background("skip-pjob", "sk000001")

        assert rc == 0
        state = ExecutionHistory().get_runtime_state("skip-pjob", "sk000001")
        assert state is not None
        assert state["status"] == "skipped"

    def test_failed_exits_one(self, isolated_zima_home):
        from unittest.mock import patch

        from zima.execution.background_runner import run_pjob_in_background

        with patch("zima.execution.executor.PJobExecutor") as MockExecutor:
            MockExecutor.return_value.execute.return_value = self._make_result("failed", 1)
            rc = run_pjob_in_background("fail-pjob", "fl000001")

        assert rc == 1
