"""Integration tests for `zima serve` foreground, background, and SIGKILL recovery (#312)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path

from zima.execution.history import _is_pid_alive
from zima.execution.process_control import terminate_pid, terminate_process
from zima.serve.process import http_health_check, http_shutdown
from zima.serve.runtime import read_pid_file


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _seed_idle_schedule(zima_home: Path, code: str = "test-sched") -> None:
    """Write a valid 32-cycle idle Schedule YAML under an isolated ZIMA_HOME."""
    sched_dir = zima_home / "configs" / "schedules"
    sched_dir.mkdir(parents=True, exist_ok=True)
    mapping_lines = "\n".join("  - idle" for _ in range(32))
    (sched_dir / f"{code}.yaml").write_text(
        f"""apiVersion: zima.io/v1
kind: Schedule
metadata:
  code: {code}
  name: Test Schedule
  description: Integration test schedule
spec:
  cycleMinutes: 45
  dailyCycles: 32
  stages:
  - name: review
    offsetMinutes: 0
  cycleTypes: []
  cycleMapping:
{mapping_lines}
""",
        encoding="utf-8",
    )


def _wait_health(port: int, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = http_health_check("127.0.0.1", port, timeout=1.0)
        if data is not None:
            return data
        time.sleep(0.1)
    raise AssertionError(f"Gateway on port {port} did not become healthy within {timeout}s")


def _run_zima(zima_home: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["ZIMA_HOME"] = str(zima_home)
    env.pop("ZIMA_WEBHOOK_SECRET", None)
    return subprocess.run(
        [sys.executable, "-m", "zima", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


class TestServeForegroundIntegration:
    """A4: `zima serve --foreground` hosts Webhook + Schedule and stops cleanly on SIGTERM."""

    def test_foreground_hosts_webhook_and_schedule_and_exits_cleanly_on_sigterm(
        self, tmp_path: Path
    ):
        zima_home = tmp_path / "zima-home"
        _seed_idle_schedule(zima_home, "fg-sched")
        port = _free_port()

        env = os.environ.copy()
        env["ZIMA_HOME"] = str(zima_home)
        env.pop("ZIMA_WEBHOOK_SECRET", None)

        popen_kwargs: dict = {
            "env": env,
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
        }
        if sys.platform != "win32":
            popen_kwargs["start_new_session"] = True

        proc = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "zima",
                "serve",
                "--foreground",
                "--port",
                str(port),
                "--pjob",
                "demo-cr",
                "--allow-no-secret",
                "--schedule",
                "fg-sched",
            ],
            **popen_kwargs,
        )
        try:
            health = _wait_health(port)
            assert health["status"] == "ok"
            assert health["service"] == "zima-serve"
            assert health["webhook_enabled"] is True
            assert health["routes_count"] == 1
            assert health["schedule"]["enabled"] is True
            assert health["schedule"]["code"] == "fg-sched"

            # Wait briefly for scheduler thread to enter running state
            deadline = time.monotonic() + 3.0
            while not health["schedule"]["running"] and time.monotonic() < deadline:
                time.sleep(0.05)
                health = http_health_check("127.0.0.1", port, timeout=1.0) or health
            assert health["schedule"]["running"] is True

            # Verify webhook endpoint is live alongside schedule
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            body = json.dumps({"action": "opened"}).encode("utf-8")
            conn.request(
                "POST",
                "/webhook",
                body=body,
                headers={"Content-Length": str(len(body)), "Host": f"127.0.0.1:{port}"},
            )
            resp = conn.getresponse()
            assert resp.status == 200
            assert json.loads(resp.read().decode("utf-8")) == {"ignored": True}
            conn.close()

            # Foreground mode must NOT write the background serve.pid file
            assert not (zima_home / "serve" / "serve.pid").exists()
            # Legacy daemon dir must remain untouched
            assert not (zima_home / "daemon").exists()

            # Trigger graceful shutdown (SIGTERM on POSIX, /shutdown on Windows)
            if sys.platform != "win32":
                proc.send_signal(signal.SIGTERM)
            else:
                assert http_shutdown("127.0.0.1", port) is True

            rc = proc.wait(timeout=10)
            assert rc == 0
            assert http_health_check("127.0.0.1", port, timeout=0.5) is None
        finally:
            if proc.poll() is None:
                terminate_process(proc, grace_seconds=2.0, tree=True)


class TestServeBackgroundLifecycleIntegration:
    """A5 & A6: Self-hosted background start -> status -> stop & SIGKILL stale PID cleanup."""

    def test_background_start_status_logs_stop_lifecycle(self, tmp_path: Path):
        zima_home = tmp_path / "zima-home"
        _seed_idle_schedule(zima_home, "bg-sched")
        port = _free_port()
        pid_file = zima_home / "serve" / "serve.pid"
        started_pid: int | None = None

        try:
            start_res = _run_zima(
                zima_home,
                "serve",
                "start",
                "--port",
                str(port),
                "--schedule",
                "bg-sched",
                "--timeout",
                "12",
            )
            assert start_res.returncode == 0, start_res.stdout + start_res.stderr
            assert pid_file.exists()
            pid_data = read_pid_file(pid_file)
            assert pid_data is not None
            started_pid = pid_data["pid"]
            assert pid_data["port"] == port

            # status --json queries real /health
            status_res = _run_zima(zima_home, "serve", "status", "--json")
            assert status_res.returncode == 0, status_res.stderr
            st = json.loads(status_res.stdout)
            assert st["running"] is True
            assert st["pid"] == started_pid
            assert st["port"] == port
            assert st["health"]["service"] == "zima-serve"
            assert st["health"]["webhook_enabled"] is False
            assert st["health"]["schedule"]["enabled"] is True
            assert st["health"]["schedule"]["code"] == "bg-sched"

            # Schedule-only gateway disables POST /webhook with 404
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("POST", "/webhook", body=b"{}", headers={"Content-Length": "2"})
            resp = conn.getresponse()
            assert resp.status == 404
            conn.close()

            # Duplicate start on same port is rejected
            dup_res = _run_zima(
                zima_home,
                "serve",
                "start",
                "--port",
                str(port),
                "--schedule",
                "bg-sched",
            )
            assert dup_res.returncode == 1
            assert "already running" in dup_res.stdout.lower()

            # logs command runs cleanly and reflects startup output
            logs_res = _run_zima(zima_home, "serve", "logs", "--tail", "20")
            assert logs_res.returncode == 0
            assert "gateway listening" in logs_res.stdout

            # stop uses POST /shutdown gracefully and cleans serve.pid
            stop_res = _run_zima(zima_home, "serve", "stop", "--timeout", "10")
            assert stop_res.returncode == 0, stop_res.stdout + stop_res.stderr
            assert "method: http" in stop_res.stdout
            assert not pid_file.exists()
            assert not _is_pid_alive(started_pid)
            started_pid = None

            # status confirms not running after stop
            after_res = _run_zima(zima_home, "serve", "status", "--json")
            assert after_res.returncode == 0
            after = json.loads(after_res.stdout)
            assert after["running"] is False
            assert after["stale_pid_cleaned"] is False
        finally:
            if started_pid is not None and _is_pid_alive(started_pid):
                terminate_pid(started_pid, grace_seconds=2.0, tree=True)

    def test_sigkill_fault_injection_status_cleans_stale_pid(self, tmp_path: Path):
        zima_home = tmp_path / "zima-home"
        port = _free_port()
        pid_file = zima_home / "serve" / "serve.pid"
        killed_pid: int | None = None

        try:
            start_res = _run_zima(
                zima_home,
                "serve",
                "start",
                "--port",
                str(port),
                "--pjob",
                "kill-cr",
                "--allow-no-secret",
                "--timeout",
                "12",
            )
            assert start_res.returncode == 0, start_res.stdout + start_res.stderr
            pid_data = read_pid_file(pid_file)
            assert pid_data is not None
            killed_pid = pid_data["pid"]
            assert _is_pid_alive(killed_pid)

            # Force-kill gateway abruptly (SIGKILL on POSIX, taskkill /F /T on Windows)
            if sys.platform != "win32":
                os.kill(killed_pid, signal.SIGKILL)
            else:
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(killed_pid)],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )

            # Wait until OS has reaped the dead process
            deadline = time.monotonic() + 5.0
            while _is_pid_alive(killed_pid) and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not _is_pid_alive(killed_pid)
            # Stale PID file is still on disk right after hard kill
            assert pid_file.exists()

            # status must detect dead gateway via /health, clean stale PID, and never fake alive
            status_res = _run_zima(zima_home, "serve", "status", "--json")
            assert status_res.returncode == 0, status_res.stderr
            st = json.loads(status_res.stdout)
            assert st["running"] is False
            assert st["stale_pid_cleaned"] is True
            assert st["unreachable_pid"] is None
            assert not pid_file.exists()
            killed_pid = None
        finally:
            if killed_pid is not None and _is_pid_alive(killed_pid):
                terminate_pid(killed_pid, grace_seconds=2.0, tree=True)
