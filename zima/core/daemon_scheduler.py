"""Daemon scheduler for 32-cycle PJob execution."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from zima.execution.history import ExecutionHistory
from zima.execution.process_control import OUTCOME_EXITED, _group_gone, terminate_process
from zima.models.schedule import ScheduleConfig
from zima.utils import get_zima_home

#: Grace period between graceful termination signal and force kill for PJobs.
#: Must exceed background_runner's inner agent termination budget (SIGTERM +
#: SIGKILL waits via ``process_control.TERMINATE_GRACE_SECONDS``, ~10s worst
#: case) plus ``postExec`` headroom so cooperative runners can finish cleanup
#: before the daemon escalates to SIGKILL.
PJOB_KILL_GRACE_SECONDS: float = 20.0


class DaemonScheduler:
    """Runs PJobs on a fixed 45-minute cycle schedule with 3 stages."""

    def __init__(self, schedule: ScheduleConfig, daemon_dir: Path):
        self.schedule = schedule
        self.daemon_dir = daemon_dir
        self.running = False
        self._stop_check = None
        self.current_cycle = -1
        self.current_stage: str | None = None
        self.active_pjobs: dict[str, subprocess.Popen] = {}
        self._pjob_log_handles: dict[str, object] = {}
        self._execution_ids: dict[str, str] = {}
        self._timers: list[threading.Timer] = []
        self._lock = threading.RLock()

        # Ensure runtime directories
        self.daemon_dir.mkdir(parents=True, exist_ok=True)
        self.log_dir = daemon_dir / "history"
        self.log_dir.mkdir(parents=True, exist_ok=True)

    def run(self, stop_check=None) -> None:
        """Main scheduling loop.

        Args:
            stop_check: Optional callable returning True when an external
                        stop signal (e.g. SIGTERM) was received.
        """
        self._stop_check = stop_check
        self.running = True
        self._log("DaemonScheduler started")
        self._save_state()

        while self.running:
            # Check external stop flag (set by signal handler)
            if self._stop_check and self._stop_check():
                self._log("Stop signal detected")
                break

            now = datetime.now()
            cycle_num = self._current_cycle_num(now)
            cycle_start = self._cycle_start_time(now)
            next_cycle_start = cycle_start + timedelta(minutes=self.schedule.cycle_minutes)

            if cycle_num != self.current_cycle:
                self.current_cycle = cycle_num
                self._log(f"Entering cycle {cycle_num}")
                self._start_cycle(cycle_num, cycle_start)

            # Sleep until next cycle boundary
            sleep_seconds = (next_cycle_start - datetime.now()).total_seconds()
            if sleep_seconds > 0:
                self._sleep(sleep_seconds)

        self._log("DaemonScheduler stopped")

    def stop(self) -> None:
        """Stop the scheduler gracefully."""
        self.running = False
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()
        with self._lock:
            self._kill_all_pjobs(stage_name="shutdown")
        self._log("Received stop signal")

    def _start_cycle(self, cycle_num: int, cycle_start: datetime) -> None:
        """Schedule stage timers for this cycle."""
        self._cancel_timers()
        mapped_type = self.schedule.cycle_mapping[cycle_num]

        if mapped_type == "idle":
            self._log(f"Cycle {cycle_num} is idle, sleeping")
            return

        cycle_type = self.schedule.get_cycle_type(mapped_type)
        if cycle_type is None:
            self._log(f"Cycle {cycle_num}: unknown typeId '{mapped_type}', skipping")
            return

        now = datetime.now()
        for stage in self.schedule.stages:
            stage_start = cycle_start + timedelta(minutes=stage.offset_minutes)
            delay = (stage_start - now).total_seconds()
            if delay < 0:
                delay = 0  # Already passed, trigger immediately

            timer = threading.Timer(delay, self._trigger_stage, args=[stage.name, cycle_type])
            timer.daemon = True
            timer.start()
            self._timers.append(timer)

    def _trigger_stage(self, stage_name: str, cycle_type) -> None:
        """Trigger a stage: kill previous, start new PJobs."""
        if not self.running:
            return

        previous_stage = self.current_stage
        self._log(f"Stage '{stage_name}' triggered in cycle {self.current_cycle}")

        # Kill previous stage PJobs (use previous stage name for history)
        with self._lock:
            self._kill_all_pjobs(stage_name=previous_stage or "startup")

        self.current_stage = stage_name

        pjob_codes = cycle_type.get_stage_pjobs(stage_name)
        for code in pjob_codes:
            self._start_pjob(code)

        self._save_state()

    def _start_pjob(self, code: str) -> None:
        """Start a PJob asynchronously, tracked via ExecutionHistory."""
        execution_id = str(uuid.uuid4())[:8]
        log_dir = get_zima_home() / "logs" / "background"
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / f"{code}-{execution_id}.log"
        started_at = datetime.now(timezone.utc).astimezone().isoformat()

        # Write initial state file
        history = ExecutionHistory()
        history.write_runtime_state(
            code,
            execution_id,
            {
                "execution_id": execution_id,
                "pjob_code": code,
                "status": "running",
                "pid": None,
                "command": [],
                "started_at": started_at,
                "finished_at": None,
                "duration_seconds": None,
                "returncode": None,
                "stdout_preview": "",
                "stderr_preview": "",
                "error_detail": "",
                "log_path": str(log_file),
                "agent": "",
                "workflow": "",
            },
        )

        cmd = [
            sys.executable,
            "-m",
            "zima.execution.background_runner",
            code,
            "--execution-id",
            execution_id,
        ]

        kwargs: dict = {
            "stdin": subprocess.DEVNULL,
        }
        try:
            log_fh = open(log_file, "w", encoding="utf-8")
        except OSError as e:
            self._log(f"Failed to open log file {log_file}: {e}")
            history.update_runtime_state(
                code,
                execution_id,
                status="failed",
                error_detail=str(e),
                finished_at=datetime.now(timezone.utc).astimezone().isoformat(),
            )
            return

        kwargs["stdout"] = log_fh
        kwargs["stderr"] = subprocess.STDOUT

        if sys.platform == "win32":
            kwargs["creationflags"] = (
                subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            )
        else:
            kwargs["start_new_session"] = True
        kwargs["close_fds"] = True

        try:
            proc = subprocess.Popen(cmd, **kwargs)
            history.update_runtime_state(code, execution_id, pid=proc.pid)
            with self._lock:
                self.active_pjobs[code] = proc
                self._pjob_log_handles[code] = log_fh
                self._execution_ids[code] = execution_id
            self._log(f"Started PJob {code} (exec {execution_id}, PID {proc.pid}), log: {log_file}")
        except Exception as e:
            log_fh.close()
            self._log(f"Failed to start PJob {code}: {e}")
            history.update_runtime_state(
                code,
                execution_id,
                status="failed",
                error_detail=str(e),
                finished_at=datetime.now(timezone.utc).astimezone().isoformat(),
            )

    def _kill_all_pjobs(self, stage_name: str) -> None:
        """Kill all active PJobs and record timeouts."""
        for code, proc in list(self.active_pjobs.items()):
            self._kill_pjob(code, proc, stage_name)
            log_fh = self._pjob_log_handles.pop(code, None)
            if log_fh:
                log_fh.close()
        self.active_pjobs.clear()
        self._execution_ids.clear()

    def _kill_pjob(self, code: str, proc: subprocess.Popen, stage_name: str) -> None:
        """Kill a single PJob process group and update its history state."""
        # Snapshot runtime state BEFORE signalling so we can distinguish a PJob
        # that had already finished prior to this stage transition (do not
        # clobber its terminal status) from an active PJob whose cooperative
        # SIGTERM handler writes status='failed' while shutting down (must be
        # normalized to 'cancelled' with a 'terminated' audit record).
        eid = self._execution_ids.pop(code, None)
        history = ExecutionHistory() if eid else None
        before_state = history.get_runtime_state(code, eid) if (history and eid) else None
        before_status = before_state.get("status") if before_state else None

        # Log before signalling using neutral phrasing so daemon.log retains a
        # trace if the daemon is force-killed mid-transition without falsely
        # claiming an already-exited PJob was killed.
        self._log(f"Reaping PJob {code} (PID {proc.pid}) at stage transition '{stage_name}'")

        # Do not call proc.poll() before terminate_process(): on POSIX, poll()
        # reaps an exited direct child and causes os.getpgid(pid) to lose its
        # process-group target, letting same-pgid descendants (e.g. background
        # shell hooks) escape. Note: agent subprocesses spawned by PJobExecutor
        # with their own start_new_session=True live in a separate pgid and rely
        # on background_runner's SIGTERM handler (executor.cancel()).
        try:
            outcome = terminate_process(
                proc,
                grace_seconds=PJOB_KILL_GRACE_SECONDS,
                tree=True,
            )
        except Exception as e:
            self._log(f"Error killing PJob {code}: {e}")
            outcome = "error"

        log_fh = self._pjob_log_handles.pop(code, None)
        if log_fh:
            log_fh.close()

        if outcome == OUTCOME_EXITED:
            self._log(
                f"PJob {code} (PID {proc.pid}) had already exited before stage transition "
                f"'{stage_name}'"
            )
            return

        if before_status is not None and before_status != "running":
            self._log(
                f"Cleaned up leftover process group for already-finished PJob "
                f"{code} (PID {proc.pid}, status={before_status}, outcome={outcome})"
            )
            return

        if history and eid:
            state = history.get_runtime_state(code, eid) or before_state
            finished_at = datetime.now(timezone.utc).astimezone().isoformat()
            try:
                if state and state.get("started_at"):
                    start = datetime.fromisoformat(state["started_at"])
                    dur = (datetime.now(timezone.utc).astimezone() - start).total_seconds()
                else:
                    dur = None
            except Exception:
                dur = None
            history.update_runtime_state(
                code,
                eid,
                status="cancelled",
                finished_at=finished_at,
                duration_seconds=dur,
            )

        self._log(
            f"Killed PJob {code} (PID {proc.pid}, outcome={outcome}) "
            f"at stage transition '{stage_name}'"
        )
        self._record_history(code, "terminated", stage_name)

    def _record_history(self, code: str, status: str, detail: str) -> None:
        """Append a history record."""
        today = datetime.now().strftime("%Y-%m-%d")
        history_file = self.log_dir / f"{today}.jsonl"
        record = {
            "pjobCode": code,
            "scheduleCode": self.schedule.metadata.code,
            "cycleNum": self.current_cycle,
            "stage": self.current_stage or "",
            "status": status,
            "detail": detail,
            "timestamp": datetime.now().isoformat(),
        }
        with self._lock:
            with open(history_file, "a", encoding="utf-8") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")

    def _save_state(self) -> None:
        """Persist lightweight runtime state."""
        state_file = self.daemon_dir / "state.json"
        state = {
            "running": self.running,
            "currentCycle": self.current_cycle,
            "currentStage": self.current_stage,
            "activePjobs": list(self.active_pjobs.keys()),
            "updatedAt": datetime.now().isoformat(),
        }
        state_file.write_text(json.dumps(state, indent=2, ensure_ascii=False), encoding="utf-8")

    def _log(self, message: str) -> None:
        """Write to daemon log."""
        log_file = self.daemon_dir / "daemon.log"
        line = f"[{datetime.now().isoformat()}] {message}\n"
        with open(log_file, "a", encoding="utf-8") as f:
            f.write(line)

    def _cancel_timers(self) -> None:
        for timer in self._timers:
            timer.cancel()
        self._timers.clear()

    def _reap_finished_pjobs(self) -> list[str]:
        """Non-blockingly reap exited direct PJob children without losing stray pgids.

        On POSIX, ``proc.poll()`` immediately reaps an exited direct child so
        it does not linger as a ``<defunct>`` zombie until the next stage
        transition. We only drop the entry from ``active_pjobs`` and close its
        log handle once the process group is also empty (``_group_gone``),
        preserving stage-end ``killpg`` cleanup for any stray same-pgid
        descendants.
        """
        reaped: list[str] = []
        with self._lock:
            for code, proc in list(self.active_pjobs.items()):
                try:
                    rc = proc.poll()
                except Exception:
                    rc = -1
                if rc is None:
                    continue
                if sys.platform != "win32":
                    pid = getattr(proc, "pid", None)
                    if isinstance(pid, int) and pid > 0 and not _group_gone(pid):
                        continue
                self.active_pjobs.pop(code, None)
                self._execution_ids.pop(code, None)
                log_fh = self._pjob_log_handles.pop(code, None)
                if log_fh:
                    try:
                        log_fh.close()
                    except OSError:
                        pass
                reaped.append(code)
            if reaped:
                try:
                    self._save_state()
                except OSError:
                    pass
        return reaped

    def _sleep(self, seconds: float) -> None:
        """Sleep in small chunks so stop() is responsive and exited PJobs are reaped."""
        end = time.time() + seconds
        while time.time() < end and self.running:
            if self._stop_check and self._stop_check():
                break
            self._reap_finished_pjobs()
            time.sleep(min(1.0, max(0.0, end - time.time())))

    def _current_cycle_num(self, dt: datetime) -> int:
        """Compute which 45-minute cycle we're in (0-31) based on midnight."""
        midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        minutes_since_midnight = (dt - midnight).total_seconds() / 60
        cycle_num = int(minutes_since_midnight // self.schedule.cycle_minutes)
        return cycle_num % self.schedule.daily_cycles

    def _cycle_start_time(self, dt: datetime) -> datetime:
        """Compute the start time of the current cycle."""
        midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0)
        minutes_since_midnight = (dt - midnight).total_seconds() / 60
        cycle_num = int(minutes_since_midnight // self.schedule.cycle_minutes)
        return midnight + timedelta(minutes=cycle_num * self.schedule.cycle_minutes)
