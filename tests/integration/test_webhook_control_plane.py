"""Integration tests for webhook-server HTTP control plane and SIGTERM shutdown (#311)."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from http.client import HTTPConnection

import pytest

from zima.execution.history import _is_pid_alive
from zima.webhook import server as wh_server
from zima.webhook.server import PjobRoute, run_server

pytestmark = pytest.mark.integration


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_health(port: int, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        conn = None
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=1.0)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            if resp.status == 200:
                return json.loads(raw)
        except Exception as exc:
            last_err = exc
        finally:
            if conn is not None:
                conn.close()
        time.sleep(0.1)
    raise AssertionError(f"GET /health on port {port} did not become ready: {last_err}")


def _spawn_webhook_server(port: int) -> subprocess.Popen:
    env = os.environ.copy()
    env["ZIMA_WEBHOOK_SECRET"] = "control-plane-test-secret"
    cmd = [
        sys.executable,
        "-m",
        "zima",
        "webhook-server",
        "--port",
        str(port),
        "--pjob",
        "zima-cr",
        "--repo",
        "zhuxixi/zima-blue-cli",
    ]
    return subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env,
    )


def _cleanup_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.kill()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass


def test_subprocess_health_and_http_shutdown():
    """Real ``zima webhook-server`` responds to GET /health and exits cleanly on POST /shutdown."""
    port = _find_free_port()
    proc = _spawn_webhook_server(port)
    try:
        health = _wait_health(port)
        assert health["status"] == "ok"
        assert isinstance(health["pid"], int) and health["pid"] > 0
        assert health["pid"] != os.getpid()
        assert _is_pid_alive(health["pid"])
        # On Windows, .venv\Scripts\python.exe is a venv launcher wrapper whose
        # PID (proc.pid) differs from the real Python interpreter child PID.
        if sys.platform != "win32":
            assert health["pid"] == proc.pid
        assert health["routes_count"] == 1
        assert health["smee"] == {
            "enabled": False,
            "status": "disabled",
            "last_activity_age_seconds": None,
        }
        assert "control-plane-test-secret" not in json.dumps(health)

        conn = HTTPConnection("127.0.0.1", port, timeout=3.0)
        try:
            conn.request("POST", "/shutdown", body=b"")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

        assert resp.status == 200
        assert body == {"status": "shutting_down"}

        stdout, stderr = proc.communicate(timeout=3.0)
        assert proc.returncode == 0, f"unexpected rc={proc.returncode}, stderr={stderr!r}"
        assert "Traceback" not in stderr
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _is_pid_alive(health["pid"]):
            time.sleep(0.05)
        assert not _is_pid_alive(health["pid"])
    finally:
        _cleanup_proc(proc)


@pytest.mark.skipif(sys.platform == "win32", reason="SIGTERM graceful shutdown is POSIX-only")
def test_subprocess_sigterm_graceful_shutdown():
    """Real ``zima webhook-server`` exits cleanly with code 0 on SIGTERM."""
    port = _find_free_port()
    proc = _spawn_webhook_server(port)
    try:
        health = _wait_health(port)
        assert health["pid"] == proc.pid

        proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=5.0)
        assert proc.returncode == 0, f"unexpected rc={proc.returncode}, stderr={stderr!r}"
        assert "Traceback" not in stderr
    finally:
        _cleanup_proc(proc)


def test_run_server_drains_in_flight_webhook_on_shutdown(isolated_zima_home, monkeypatch):
    """Graceful shutdown waits for an active POST /webhook handler to finish before returning."""
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()

    entered_trigger = threading.Event()
    release_trigger = threading.Event()
    trigger_completed = threading.Event()

    def slow_trigger(event, routes):
        entered_trigger.set()
        release_trigger.wait(timeout=3.0)
        trigger_completed.set()
        return {"zima-cr": "ok"}

    monkeypatch.setattr(wh_server, "trigger_pjobs", slow_trigger)

    port = _find_free_port()
    listening = threading.Event()
    server_done = threading.Event()

    def _run():
        try:
            run_server(
                port=port,
                routes=[PjobRoute("zima-cr", "zhuxixi/zima-blue-cli")],
                secret=None,
                on_listening=listening.set,
            )
        finally:
            server_done.set()

    server_thread = threading.Thread(target=_run, daemon=True)
    server_thread.start()
    assert listening.wait(timeout=5.0)

    webhook_response: dict = {}

    def _send_webhook():
        payload = json.dumps(
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "pull_request": {
                    "number": 311,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": "abcdef1234"},
                    "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                },
            }
        ).encode("utf-8")
        conn = HTTPConnection("127.0.0.1", port, timeout=5.0)
        try:
            conn.request(
                "POST", "/webhook", body=payload, headers={"Content-Type": "application/json"}
            )
            resp = conn.getresponse()
            webhook_response["status"] = resp.status
            webhook_response["body"] = json.loads(resp.read().decode("utf-8"))
        finally:
            conn.close()

    wh_thread = threading.Thread(target=_send_webhook, daemon=True)
    wh_thread.start()
    assert entered_trigger.wait(timeout=3.0)

    # Request graceful shutdown while POST /webhook is still in-flight.
    conn = HTTPConnection("127.0.0.1", port, timeout=3.0)
    try:
        conn.request("POST", "/shutdown", body=b"")
        resp = conn.getresponse()
        assert resp.status == 200
        assert json.loads(resp.read().decode("utf-8")) == {"status": "shutting_down"}
    finally:
        conn.close()

    # Server must wait for the in-flight webhook rather than returning immediately.
    time.sleep(0.15)
    assert not server_done.is_set()

    release_trigger.set()
    wh_thread.join(timeout=3.0)
    server_thread.join(timeout=3.0)

    assert trigger_completed.is_set()
    assert server_done.is_set()
    assert webhook_response["status"] == 200
    assert webhook_response["body"]["triggered"] == ["zima-cr"]
