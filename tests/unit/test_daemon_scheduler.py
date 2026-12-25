import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from zima.core.daemon_scheduler import PJOB_KILL_GRACE_SECONDS, DaemonScheduler
from zima.execution.history import ExecutionHistory
from zima.execution.process_control import OUTCOME_EXITED, OUTCOME_KILLED, OUTCOME_TERMINATED
from zima.models.schedule import ScheduleConfig


class TestCycleMath:
    def test_current_cycle_num_at_midnight(self):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, Path("/tmp/daemon"))
        dt = datetime(2026, 4, 16, 0, 0, 0)
        assert sched._current_cycle_num(dt) == 0

    def test_current_cycle_num_at_45_min(self):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, Path("/tmp/daemon"))
        dt = datetime(2026, 4, 16, 0, 45, 0)
        assert sched._current_cycle_num(dt) == 1

    def test_current_cycle_num_at_22_30(self):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, Path("/tmp/daemon"))
        dt = datetime(2026, 4, 16, 22, 30, 0)
        assert sched._current_cycle_num(dt) == 30

    def test_cycle_start_time(self):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, Path("/tmp/daemon"))
        # 10:15 is in the cycle that started at 9:45 (13th cycle: 13*45=585min=9h45m)
        dt = datetime(2026, 4, 16, 10, 15, 0)
        start = sched._cycle_start_time(dt)
        assert start == datetime(2026, 4, 16, 9, 45, 0)


class TestStageTransitions:
    def test_kill_all_pjobs_records_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 5
        sched.current_stage = "work"

        mock_proc = MagicMock()
        mock_proc.pid = 4321
        mock_log = MagicMock()
        sched.active_pjobs["p1"] = mock_proc
        sched._pjob_log_handles["p1"] = mock_log

        with patch(
            "zima.core.daemon_scheduler.terminate_process",
            return_value=OUTCOME_TERMINATED,
        ) as mock_term:
            sched._kill_all_pjobs("rest")

        mock_term.assert_called_once_with(
            mock_proc,
            grace_seconds=PJOB_KILL_GRACE_SECONDS,
            tree=True,
        )
        # Must NOT call proc.poll() before terminate_process() (breaks POSIX pgid cleanup)
        mock_proc.poll.assert_not_called()
        mock_log.close.assert_called_once()

        # Check history file
        history_file = tmp_path / "history"
        jsonl_files = list(history_file.glob("*.jsonl"))
        assert len(jsonl_files) == 1
        lines = jsonl_files[0].read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["pjobCode"] == "p1"
        assert record["status"] == "terminated"

    def test_kill_pjob_already_exited_skips_history_and_closes_log(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 2
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "p1",
            "exec-done",
            {"execution_id": "exec-done", "pjob_code": "p1", "status": "success"},
        )

        mock_proc = MagicMock()
        mock_proc.pid = 9001
        mock_log = MagicMock()
        sched.active_pjobs["p1"] = mock_proc
        sched._pjob_log_handles["p1"] = mock_log
        sched._execution_ids["p1"] = "exec-done"

        with patch(
            "zima.core.daemon_scheduler.terminate_process",
            return_value=OUTCOME_EXITED,
        ) as mock_term:
            sched._kill_all_pjobs("rest")

        mock_term.assert_called_once_with(
            mock_proc,
            grace_seconds=PJOB_KILL_GRACE_SECONDS,
            tree=True,
        )
        mock_log.close.assert_called_once()
        # Already-exited PJob must not be overwritten to cancelled or logged as terminated
        state = history.get_runtime_state("p1", "exec-done")
        assert state["status"] == "success"
        assert list((tmp_path / "history").glob("*.jsonl")) == []

    def test_kill_pjob_force_killed_records_cancelled_state(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 3
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "p1",
            "exec-kill",
            {
                "execution_id": "exec-kill",
                "pjob_code": "p1",
                "status": "running",
                "started_at": "2026-04-16T00:00:00+00:00",
            },
        )

        mock_proc = MagicMock()
        mock_proc.pid = 9002
        sched.active_pjobs["p1"] = mock_proc
        sched._execution_ids["p1"] = "exec-kill"

        with patch(
            "zima.core.daemon_scheduler.terminate_process",
            return_value=OUTCOME_KILLED,
        ):
            sched._kill_all_pjobs("shutdown")

        state = history.get_runtime_state("p1", "exec-kill")
        assert state["status"] == "cancelled"
        assert state["finished_at"] is not None
        jsonl_files = list((tmp_path / "history").glob("*.jsonl"))
        assert len(jsonl_files) == 1
        record = json.loads(jsonl_files[0].read_text(encoding="utf-8").strip())
        assert record["status"] == "terminated"
        assert record["detail"] == "shutdown"

    def test_kill_pjob_preserves_terminal_state_when_stray_group_cleaned(
        self, tmp_path, monkeypatch
    ):
        """If runner already recorded success/failed, cleaning stray pgid members must not clobber it."""
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 4
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "p1",
            "exec-ok",
            {
                "execution_id": "exec-ok",
                "pjob_code": "p1",
                "status": "success",
                "finished_at": "2026-04-16T00:05:00+00:00",
                "duration_seconds": 12.5,
            },
        )

        mock_proc = MagicMock()
        mock_proc.pid = 9003
        sched.active_pjobs["p1"] = mock_proc
        sched._execution_ids["p1"] = "exec-ok"

        with patch(
            "zima.core.daemon_scheduler.terminate_process",
            return_value=OUTCOME_TERMINATED,
        ) as mock_term:
            sched._kill_all_pjobs("rest")

        mock_term.assert_called_once_with(
            mock_proc,
            grace_seconds=PJOB_KILL_GRACE_SECONDS,
            tree=True,
        )
        # Terminal status and timestamps must remain untouched; no terminated JSONL record.
        state = history.get_runtime_state("p1", "exec-ok")
        assert state["status"] == "success"
        assert state["finished_at"] == "2026-04-16T00:05:00+00:00"
        assert state["duration_seconds"] == 12.5
        assert list((tmp_path / "history").glob("*.jsonl")) == []
        # Pre-termination neutral trace must still be logged in daemon.log.
        log_text = (tmp_path / "daemon.log").read_text(encoding="utf-8")
        assert "Reaping PJob p1" in log_text

    def test_kill_pjob_normalizes_cooperative_sigterm_failed_to_cancelled(
        self, tmp_path, monkeypatch
    ):
        """An active PJob whose SIGTERM handler writes status='failed' (rc=-15) during
        shutdown must still be normalized to 'cancelled' and recorded as 'terminated'."""
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 6
        sched.current_stage = "work"

        history = ExecutionHistory()
        history.write_runtime_state(
            "p1",
            "exec-coop",
            {
                "execution_id": "exec-coop",
                "pjob_code": "p1",
                "status": "running",
                "started_at": "2026-04-16T00:00:00+00:00",
            },
        )

        mock_proc = MagicMock()
        mock_proc.pid = 9004
        sched.active_pjobs["p1"] = mock_proc
        sched._execution_ids["p1"] = "exec-coop"

        def fake_terminate(proc, **kwargs):
            # Simulate background_runner's SIGTERM handler -> executor.cancel()
            # writing status='failed', returncode=-15 before exiting.
            history.update_runtime_state("p1", "exec-coop", status="failed", returncode=-15)
            return OUTCOME_TERMINATED

        with patch(
            "zima.core.daemon_scheduler.terminate_process",
            side_effect=fake_terminate,
        ):
            sched._kill_all_pjobs("rest")

        state = history.get_runtime_state("p1", "exec-coop")
        assert state["status"] == "cancelled"
        assert state["finished_at"] is not None
        jsonl_files = list((tmp_path / "history").glob("*.jsonl"))
        assert len(jsonl_files) == 1
        lines = jsonl_files[0].read_text(encoding="utf-8").strip().split("\n")
        assert len(lines) == 1
        record = json.loads(lines[0])
        assert record["pjobCode"] == "p1"
        assert record["status"] == "terminated"
        log_text = (tmp_path / "daemon.log").read_text(encoding="utf-8")
        assert "Killed PJob p1" in log_text

    def test_start_pjob_launch_failed(self, tmp_path, monkeypatch):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)
        sched.current_cycle = 1
        sched.current_stage = "work"

        # Point ZIMA_HOME to tmp_path so execution state files use isolated dir
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))

        with patch("zima.core.daemon_scheduler.subprocess.Popen", side_effect=OSError("boom")):
            sched._start_pjob("bad-pjob")

        # Check execution state file was written (new directory-based history)
        state_dir = tmp_path / "history" / "pjobs" / "bad-pjob"
        json_files = list(state_dir.glob("*.json"))
        assert len(json_files) == 1, f"Expected state file in {state_dir}, found: {json_files}"
        record = json.loads(json_files[0].read_text(encoding="utf-8"))
        assert record["pjob_code"] == "bad-pjob"
        assert record["status"] == "failed"


class TestHeartbeatChildReaping:
    def test_reap_finished_pjobs_removes_completed_and_closes_log(self, tmp_path):
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)

        running_proc = MagicMock()
        running_proc.pid = 1001
        running_proc.poll.return_value = None

        finished_proc = MagicMock()
        finished_proc.pid = 1002
        finished_proc.poll.return_value = 0

        running_log = MagicMock()
        finished_log = MagicMock()

        sched.active_pjobs["still-running"] = running_proc
        sched.active_pjobs["done-job"] = finished_proc
        sched._pjob_log_handles["still-running"] = running_log
        sched._pjob_log_handles["done-job"] = finished_log
        sched._execution_ids["still-running"] = "exec-1"
        sched._execution_ids["done-job"] = "exec-2"

        with patch("zima.core.daemon_scheduler._group_gone", return_value=True):
            reaped = sched._reap_finished_pjobs()

        assert reaped == ["done-job"]
        assert "done-job" not in sched.active_pjobs
        assert "done-job" not in sched._execution_ids
        assert "done-job" not in sched._pjob_log_handles
        finished_log.close.assert_called_once()
        assert "still-running" in sched.active_pjobs
        running_log.close.assert_not_called()

    def test_reap_finished_pjobs_keeps_tracking_when_posix_pgid_still_alive(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr("zima.core.daemon_scheduler.sys.platform", "linux")
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)

        exited_parent = MagicMock()
        exited_parent.pid = 2002
        exited_parent.poll.return_value = 0
        log_fh = MagicMock()

        sched.active_pjobs["stray-pgid"] = exited_parent
        sched._pjob_log_handles["stray-pgid"] = log_fh
        sched._execution_ids["stray-pgid"] = "exec-stray"

        with patch("zima.core.daemon_scheduler._group_gone", return_value=False):
            reaped = sched._reap_finished_pjobs()

        # poll() ran (reaping the direct zombie), but entry stays tracked for stage-end killpg.
        exited_parent.poll.assert_called_once()
        assert reaped == []
        assert "stray-pgid" in sched.active_pjobs
        log_fh.close.assert_not_called()

    def test_reap_finished_pjobs_removes_directly_on_windows(self, tmp_path, monkeypatch):
        monkeypatch.setattr("zima.core.daemon_scheduler.sys.platform", "win32")
        cfg = ScheduleConfig.create(code="daily", name="Daily")
        sched = DaemonScheduler(cfg, tmp_path)

        finished_proc = MagicMock()
        finished_proc.pid = 3003
        finished_proc.poll.return_value = 0
        log_fh = MagicMock()

        sched.active_pjobs["win-job"] = finished_proc
        sched._pjob_log_handles["win-job"] = log_fh

        reaped = sched._reap_finished_pjobs()
        assert reaped == ["win-job"]
        assert "win-job" not in sched.active_pjobs
        log_fh.close.assert_called_once()
