"""Unit tests for webhook HTTP control plane (/health, /shutdown) and SmeeState (#311)."""

from __future__ import annotations

import json
import os
import threading
import time
from http.client import HTTPConnection
from http.server import HTTPServer, ThreadingHTTPServer

import pytest

from zima import get_version
from zima.webhook import server as wh_server
from zima.webhook.server import (
    PjobRoute,
    _InFlightTracker,
    _is_loopback_address,
    make_handler,
)
from zima.webhook.smee import SmeeState, get_smee_state, reset_smee_state, run_smee_client


class TestIsLoopbackAddress:
    """Pure unit tests for loopback IP validation."""

    @pytest.mark.parametrize(
        "addr",
        ["127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1"],
    )
    def test_loopback_addresses_accepted(self, addr):
        assert _is_loopback_address(addr) is True

    @pytest.mark.parametrize(
        "addr",
        [
            None,
            "",
            "localhost",
            "0.0.0.0",
            "192.168.1.10",
            "10.0.0.1",
            "203.0.113.5",
            "::",
            "fe80::1%eth0",
            "not-an-ip",
        ],
    )
    def test_non_loopback_or_invalid_addresses_rejected(self, addr):
        assert _is_loopback_address(addr) is False


class TestSmeeState:
    """Unit tests for SmeeState lifecycle transitions and sanitization."""

    def test_disabled_snapshot(self):
        state = SmeeState(enabled=False)
        assert state.snapshot() == {
            "enabled": False,
            "status": "disabled",
            "last_activity_age_seconds": None,
        }

    def test_enabled_lifecycle_connecting_connected_reconnecting(self):
        state = SmeeState(enabled=True)
        snap0 = state.snapshot()
        assert snap0["enabled"] is True
        assert snap0["status"] == "connecting"
        assert snap0["last_activity_age_seconds"] is None

        t0 = time.monotonic()
        state.mark_connected(t0)
        snap1 = state.snapshot()
        assert snap1["status"] == "connected"
        assert snap1["last_activity_age_seconds"] is not None
        assert snap1["last_activity_age_seconds"] >= 0.0

        state.mark_activity(time.monotonic())
        state.mark_disconnected()
        snap2 = state.snapshot()
        assert snap2["status"] == "reconnecting"
        assert snap2["last_activity_age_seconds"] is not None
        # Ensure no sensitive keys exist in snapshot
        assert set(snap2.keys()) == {"enabled", "status", "last_activity_age_seconds"}

    def test_reset_and_get_default_smee_state(self):
        s = reset_smee_state(enabled=True)
        assert get_smee_state() is s
        assert s.snapshot()["status"] == "connecting"
        s2 = reset_smee_state(enabled=False)
        assert get_smee_state() is s2
        assert s2.snapshot()["status"] == "disabled"

    def test_run_smee_client_updates_explicit_state(self, monkeypatch):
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
                # Connected while streaming lines
                assert state.snapshot()["status"] == "connected"
                yield b"data: {}"

        calls = 0

        def fake_get(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return _FakeResponse()
            raise _StopLoop()

        from zima.webhook import smee as wh_smee

        state = SmeeState(enabled=True)
        monkeypatch.setattr(wh_smee.requests, "get", fake_get)
        monkeypatch.setattr(wh_smee, "_start_watchdog", lambda *a, **kw: None)

        with pytest.raises(_StopLoop):
            run_smee_client(
                "https://smee.io/secret-channel",
                "http://127.0.0.1:8765/webhook",
                secret="top-secret",
                state=state,
            )

        snap = state.snapshot()
        assert snap["status"] == "reconnecting"
        assert snap["last_activity_age_seconds"] is not None
        assert "secret" not in json.dumps(snap)


class TestInFlightTracker:
    """Unit tests for _InFlightTracker draining semantics."""

    def test_wait_empty_returns_immediately_when_idle(self):
        tracker = _InFlightTracker()
        assert tracker.wait_empty(timeout=0.5) is True

    def test_wait_empty_waits_for_active_request_then_succeeds(self):
        tracker = _InFlightTracker()
        entered = threading.Event()
        release = threading.Event()

        def worker():
            with tracker.track():
                entered.set()
                release.wait(timeout=2.0)

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        assert entered.wait(timeout=2.0)
        assert tracker.wait_empty(timeout=0.05) is False
        release.set()
        assert tracker.wait_empty(timeout=2.0) is True
        t.join(timeout=2.0)


class TestControlPlaneEndpoints:
    """Unit tests for GET /health and POST /shutdown handlers."""

    def test_get_health_returns_expected_fields(self):
        smee_state = SmeeState(enabled=True)
        smee_state.mark_connected()
        handler = make_handler(
            routes=[PjobRoute("zima-cr", "zhuxixi/zima-blue-cli"), PjobRoute("jfox-cr")],
            secret="super-secret",
            smee_status=smee_state.snapshot,
        )
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8")
            body = json.loads(raw)
            conn.close()

            assert resp.status == 200
            assert body["status"] == "ok"
            assert body["pid"] == os.getpid()
            assert body["version"] == get_version()
            assert isinstance(body["uptime_seconds"], (int, float))
            assert body["uptime_seconds"] >= 0.0
            assert body["routes_count"] == 2
            assert body["smee"]["enabled"] is True
            assert body["smee"]["status"] == "connected"
            assert "super-secret" not in raw
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_get_health_disabled_smee_and_unknown_get_returns_404(self):
        handler = make_handler(routes=[PjobRoute("zima-cr")], secret=None)
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            host, port = httpd.server_address
            conn = HTTPConnection(host, port, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 200
            assert body["smee"] == {
                "enabled": False,
                "status": "disabled",
                "last_activity_age_seconds": None,
            }

            conn = HTTPConnection(host, port, timeout=5)
            conn.request("GET", "/not-health")
            resp2 = conn.getresponse()
            body2 = json.loads(resp2.read().decode("utf-8"))
            conn.close()
            assert resp2.status == 404
            assert body2 == {"error": "not found"}
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_get_health_survives_smee_status_exception(self):
        def broken_status():
            raise RuntimeError("boom")

        handler = make_handler(routes=[PjobRoute("zima-cr")], smee_status=broken_status)
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()
            assert resp.status == 200
            assert body["smee"]["status"] == "unknown"
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_post_shutdown_loopback_returns_200_and_stops_server(self):
        handler = make_handler(routes=[PjobRoute("zima-cr")], secret="secret")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("POST", "/shutdown", body=b"")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()

            assert resp.status == 200
            assert body == {"status": "shutting_down"}
            thread.join(timeout=3.0)
            assert not thread.is_alive(), "server thread did not stop after POST /shutdown"
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_post_shutdown_rejects_non_loopback_client_with_403(self, monkeypatch):
        shutdown_called = threading.Event()
        handler = make_handler(
            routes=[PjobRoute("zima-cr")],
            secret="secret",
            on_shutdown=shutdown_called.set,
        )
        # Simulate a non-loopback peer address hitting the handler.
        monkeypatch.setattr(wh_server, "_is_loopback_address", lambda host: False)

        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("POST", "/shutdown", body=b"")
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()

            assert resp.status == 403
            assert body == {"error": "forbidden"}
            assert not shutdown_called.is_set()
        finally:
            httpd.shutdown()
            httpd.server_close()
