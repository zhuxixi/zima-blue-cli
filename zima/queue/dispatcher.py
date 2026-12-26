"""Persistent dispatch worker with global concurrency cap and per-thread locks (#317)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Optional

from zima.config.manager import ConfigManager
from zima.execution.history import ExecutionHistory, _is_pid_alive
from zima.execution.process_control import terminate_process
from zima.models.pjob import Overrides, PJobConfig
from zima.queue.store import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_CONCURRENCY,
    MAX_CONCURRENCY_LIMIT,
    DispatchQueueStore,
    DispatchTask,
)
from zima.utils import get_zima_home


class TransientDispatchError(Exception):
    """Raised when launching a queued task fails transiently before execution starts."""


@dataclass
class LaunchedTask:
    """Handle returned by a task launcher for tracking a running worker process."""

    pid: Optional[int]
    poll: Callable[[], Optional[int]]
    execution_id: Optional[str] = None
    terminate: Optional[Callable[[], None]] = None


def launch_pjob_background_runner(task: DispatchTask) -> LaunchedTask:
    """Spawn ``python -m zima.execution.background_runner`` for ``task``.

    Unlike ``zima pjob run`` (which double-forks and exits immediately), spawning
    ``background_runner`` directly keeps a handle to the real long-lived worker
    process so concurrency limits, per-thread locks, and PID-based crash recovery
    accurately reflect true execution duration. Pre-writes the initial
    ``ExecutionHistory`` runtime state (with ``log_path``, ``agent``,
    ``workflow``, ``command``, and ``pid``) so ``zima pjob ps`` / ``status``
    display full metadata identical to ``zima pjob run`` and ``DaemonScheduler``.
    """
    execution_id = str(uuid.uuid4())[:8]
    overrides = Overrides(variable_values={k: str(v) for k, v in task.variables.items()})
    overrides_json = json.dumps(overrides.to_dict()) if not overrides.is_empty() else "{}"

    log_dir = get_zima_home() / "logs" / "background"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / f"{task.pjob_code}-{execution_id}.log"
    started_at = datetime.now(timezone.utc).astimezone().isoformat()

    agent_code = ""
    workflow_code = ""
    try:
        manager = ConfigManager()
        if manager.config_exists("pjob", task.pjob_code):
            pjob_cfg = PJobConfig.from_dict(manager.load_config("pjob", task.pjob_code))
            agent_code = pjob_cfg.spec.agent or ""
            workflow_code = pjob_cfg.spec.workflow or ""
    except Exception:  # noqa: BLE001 - best-effort metadata enrichment
        pass

    cmd = [
        sys.executable,
        "-m",
        "zima.execution.background_runner",
        task.pjob_code,
        "--execution-id",
        execution_id,
        "--overrides",
        overrides_json,
    ]

    history = ExecutionHistory()
    history.write_runtime_state(
        task.pjob_code,
        execution_id,
        {
            "execution_id": execution_id,
            "pjob_code": task.pjob_code,
            "status": "running",
            "pid": None,
            "command": cmd,
            "started_at": started_at,
            "finished_at": None,
            "duration_seconds": None,
            "returncode": None,
            "stdout_preview": "",
            "stderr_preview": "",
            "error_detail": "",
            "log_path": str(log_path),
            "agent": agent_code,
            "workflow": workflow_code,
        },
    )

    child_env = os.environ.copy()
    child_env.pop("ZIMA_WEBHOOK_SECRET", None)

    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "env": child_env,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        log_file = open(log_path, "w", encoding="utf-8")
        try:
            proc = subprocess.Popen(cmd, stdout=log_file, stderr=log_file, **popen_kwargs)
        finally:
            log_file.close()
    except Exception as exc:
        history.update_runtime_state(
            task.pjob_code,
            execution_id,
            status="failed",
            error_detail=str(exc),
            finished_at=datetime.now(timezone.utc).astimezone().isoformat(),
        )
        raise

    history.update_runtime_state(task.pjob_code, execution_id, pid=proc.pid)

    return LaunchedTask(
        pid=proc.pid,
        execution_id=execution_id,
        poll=proc.poll,
        terminate=lambda p=proc: terminate_process(p),
    )


class DispatchWorker:
    """Background dispatcher enforcing global concurrency and per-thread serialization."""

    def __init__(
        self,
        store: DispatchQueueStore,
        *,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        poll_interval: float = 0.1,
        base_backoff_seconds: float = 2.0,
        max_backoff_seconds: float = 60.0,
        launcher: Optional[Callable[[DispatchTask], LaunchedTask]] = None,
        is_pid_alive: Callable[[Optional[int]], bool] = _is_pid_alive,
    ) -> None:
        if (
            isinstance(max_concurrency, bool)
            or not isinstance(max_concurrency, int)
            or not (1 <= max_concurrency <= MAX_CONCURRENCY_LIMIT)
        ):
            raise ValueError(
                f"max_concurrency must be an integer between 1 and {MAX_CONCURRENCY_LIMIT}"
            )
        if poll_interval <= 0:
            raise ValueError("poll_interval must be > 0")
        if base_backoff_seconds < 0 or max_backoff_seconds < 0:
            raise ValueError("backoff seconds must be >= 0")

        self._store = store
        self._max_concurrency = max_concurrency
        self._poll_interval = float(poll_interval)
        self._base_backoff_seconds = float(base_backoff_seconds)
        self._max_backoff_seconds = float(max_backoff_seconds)
        self._launcher = launcher if launcher is not None else launch_pjob_background_runner
        self._is_pid_alive = is_pid_alive

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        self._wake = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._active: dict[str, tuple[DispatchTask, LaunchedTask]] = {}
        self._orphaned_running: dict[str, DispatchTask] = {}
        self._recovered_on_start: int = 0

    @property
    def store(self) -> DispatchQueueStore:
        return self._store

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def running(self) -> bool:
        with self._lock:
            return self._thread is not None and self._thread.is_alive()

    @property
    def recovered_on_start(self) -> int:
        return self._recovered_on_start

    def enqueue(
        self,
        *,
        thread_key: str,
        pjob_code: str,
        variables: Optional[dict[str, Any]] = None,
        event_id: Optional[str] = None,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    ) -> DispatchTask:
        """Persist a new task and wake the worker loop immediately."""
        task = self._store.enqueue(
            thread_key=thread_key,
            pjob_code=pjob_code,
            variables=variables,
            event_id=event_id,
            max_attempts=max_attempts,
        )
        self._wake.set()
        return task

    def recover_on_startup(self) -> tuple[list[DispatchTask], list[DispatchTask]]:
        """Reconcile stale ``running`` tasks from a previous process lifetime."""
        recovered_failed, still_alive = self._store.recover_stale_running(
            is_pid_alive=self._is_pid_alive
        )
        with self._lock:
            self._recovered_on_start += len(recovered_failed)
            for task in still_alive:
                self._orphaned_running[task.task_id] = task
        return recovered_failed, still_alive

    def start(self) -> None:
        """Run startup crash recovery and start the background dispatch thread."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._wake.clear()
            self.recover_on_startup()
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="zima-dispatch-worker",
            )
            self._thread.start()

    def stop(self, timeout: float = 5.0, *, terminate_active: bool = False) -> None:
        """Stop the background dispatch thread cleanly."""
        self._stop_event.set()
        self._wake.set()
        with self._lock:
            thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=timeout)
        if terminate_active:
            with self._lock:
                items = list(self._active.items())
                self._active.clear()
            for task_id, (_task, handle) in items:
                if handle.terminate is not None:
                    try:
                        handle.terminate()
                    except Exception as exc:  # noqa: BLE001
                        print(
                            f"[queue] error terminating task {task_id}: {exc}",
                            file=sys.stderr,
                        )
                try:
                    self._store.mark_failed(task_id, error="Terminated on dispatcher shutdown")
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"[queue] error marking terminated task {task_id} failed: {exc}",
                        file=sys.stderr,
                    )

    def _reconcile_orphaned(self) -> int:
        reaped = 0
        with self._lock:
            orphans = list(self._orphaned_running.items())
        for task_id, task in orphans:
            if self._is_pid_alive(task.pid):
                continue
            with self._lock:
                self._orphaned_running.pop(task_id, None)
            succeeded = False
            if task.execution_id:
                try:
                    state = ExecutionHistory().get_runtime_state(task.pjob_code, task.execution_id)
                    if state and state.get("status") in ("success", "skipped"):
                        succeeded = True
                except Exception:  # noqa: BLE001
                    succeeded = False
            if succeeded:
                self._store.mark_done(task_id)
            else:
                self._store.mark_failed(
                    task_id,
                    error=f"Orphaned process (PID {task.pid}) exited without success status",
                )
            reaped += 1
        return reaped

    def _reap_active(self) -> int:
        reaped = 0
        with self._lock:
            active_items = list(self._active.items())
        for task_id, (_task, handle) in active_items:
            try:
                rc = handle.poll()
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._active.pop(task_id, None)
                self._store.mark_failed(task_id, error=f"Error polling process: {exc}")
                reaped += 1
                continue
            if rc is None:
                continue
            with self._lock:
                self._active.pop(task_id, None)
            if rc == 0:
                self._store.mark_done(task_id)
            else:
                # Execution actually ran and exited non-zero: do NOT retry here so
                # PJobExecutor's FailureGuard streak/cooldown semantics stay intact.
                self._store.mark_failed(task_id, error=f"Process exited with code {rc}")
            reaped += 1
        return reaped

    def step(self) -> dict[str, int]:
        """Run one poll/reap/claim/launch cycle (directly callable in unit tests)."""
        reaped = self._reap_active() + self._reconcile_orphaned()
        launched_count = 0
        retried_count = 0
        dead_letter_count = 0

        claimed = self._store.claim_next_batch(self._max_concurrency)
        for task in claimed:
            try:
                launched = self._launcher(task)
            except (TransientDispatchError, OSError) as exc:
                delay = min(
                    self._max_backoff_seconds,
                    self._base_backoff_seconds * (2 ** max(0, task.attempts - 1)),
                )
                outcome = self._store.requeue_or_dead_letter(
                    task.task_id,
                    error=str(exc),
                    backoff_seconds=delay,
                )
                if outcome == "dead_letter":
                    dead_letter_count += 1
                else:
                    retried_count += 1
                continue
            except Exception as exc:  # noqa: BLE001
                self._store.mark_failed(task.task_id, error=f"Unexpected launch error: {exc}")
                continue

            if launched.pid is not None:
                try:
                    self._store.set_running_pid(
                        task.task_id,
                        launched.pid,
                        execution_id=launched.execution_id,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(
                        f"[queue] failed to persist PID for task {task.task_id}: {exc}",
                        file=sys.stderr,
                    )
            with self._lock:
                self._active[task.task_id] = (task, launched)
            launched_count += 1

        return {
            "reaped": reaped,
            "launched": launched_count,
            "retried": retried_count,
            "dead_letter": dead_letter_count,
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake.clear()
            try:
                self.step()
            except Exception as exc:  # noqa: BLE001 - worker loop must stay alive
                print(f"[queue] worker step error: {exc}", file=sys.stderr)
            if self._stop_event.is_set():
                break
            self._wake.wait(timeout=self._poll_interval)

    def snapshot(self) -> dict[str, Any]:
        """Return a JSON-safe status snapshot suitable for ``GET /health``."""
        try:
            stats = self._store.get_stats().to_dict()
        except Exception:  # noqa: BLE001 - /health must stay resilient
            stats = {}
        with self._lock:
            in_process_active = len(self._active)
            orphaned = len(self._orphaned_running)
        return {
            "enabled": True,
            "running": self.running,
            "max_concurrency": self._max_concurrency,
            "in_process_active": in_process_active,
            "orphaned_active": orphaned,
            "recovered_on_start": self._recovered_on_start,
            "stats": stats,
        }
