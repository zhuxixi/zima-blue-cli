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
    _is_loopback_host_header,
    make_handler,
    run_server,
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


class TestIsLoopbackHostHeader:
    """Pure unit tests for anti-DNS-rebinding Host header validation."""

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1",
            "127.0.0.1:8765",
            "127.0.0.2:80",
            "localhost",
            "LOCALHOST:8765",
            "[::1]",
            "[::1]:8765",
        ],
    )
    def test_loopback_host_headers_accepted(self, host):
        assert _is_loopback_host_header(host) is True

    @pytest.mark.parametrize(
        "host",
        [
            None,
            "",
            "evil.example",
            "evil.example:8765",
            "127.0.0.1.evil.example:8765",
            "localhost.evil.example",
            "192.168.1.1:8765",
            "0.0.0.0:8765",
            "::1",
            "[::1",
            "[localhost]",
            "[127.0.0.1]",
            "[::1]:0",
            "[::1]:70000",
            "127.0.0.1:abc",
            "127.0.0.1:8765 extra",
        ],
    )
    def test_non_loopback_or_malformed_host_headers_rejected(self, host):
        assert _is_loopback_host_header(host) is False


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

    def test_get_health_counts_declarative_route_engine_routes(self):
        from zima.models.route import RouteAuth, RouteConfig, RouteMatch
        from zima.router.engine import RouteEngine
        from zima.serve.runtime import GatewayConfig

        r1 = RouteConfig.create(
            code="ops-route",
            name="Ops Route",
            pjob="ops-pjob",
            match=RouteMatch(source="generic-webhook"),
            auth=RouteAuth(allow_any_actor=False, allowed_actors=["alice"]),
        )
        engine = RouteEngine([r1])
        handler = make_handler(routes=[], secret="sec", route_engine=engine)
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
            assert body["routes_count"] == 1
        finally:
            httpd.shutdown()
            httpd.server_close()

        cfg = GatewayConfig(routes=[PjobRoute("a")], route_codes=["ops-route", "sec-route"])
        assert cfg.total_routes_count == 3

    def test_build_pjob_subprocess_env_scrubs_webhook_secret(self, monkeypatch):
        from zima.webhook.server import _build_pjob_subprocess_env

        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "top-secret-gw")
        monkeypatch.setenv("ZIMA_TEST_KEEP_VAR", "keep-me")
        child_env = _build_pjob_subprocess_env()
        assert "ZIMA_WEBHOOK_SECRET" not in child_env
        assert child_env.get("ZIMA_TEST_KEEP_VAR") == "keep-me"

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

    @pytest.mark.parametrize(
        "headers",
        [
            {"Origin": "https://evil.example"},
            {"Origin": "http://127.0.0.1:8765"},
            {"Origin": "null"},
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-origin"},
            {"Host": "evil.example:8765"},
        ],
    )
    def test_post_shutdown_blocks_browser_csrf_and_dns_rebinding_headers(self, headers):
        shutdown_called = threading.Event()
        handler = make_handler(
            routes=[PjobRoute("zima-cr")],
            secret="secret",
            on_shutdown=shutdown_called.set,
        )
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("POST", "/shutdown", body=b"", headers=headers)
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()

            assert resp.status == 403
            assert body == {"error": "forbidden"}
            assert not shutdown_called.is_set()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_get_health_blocks_non_loopback_host_header(self):
        handler = make_handler(routes=[PjobRoute("zima-cr")], secret=None)
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            conn = HTTPConnection("127.0.0.1", httpd.server_address[1], timeout=5)
            conn.request("GET", "/health", headers={"Host": "rebind.evil.example:8765"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            conn.close()

            assert resp.status == 403
            assert body == {"error": "forbidden"}
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestRunServerLifecycleGuards:
    """Unit tests for lock-free SIGTERM handler, early stop, and drain timeout logging."""

    def test_sigterm_handler_is_lock_free_and_skips_on_listening_when_early(self, monkeypatch):
        """A SIGTERM arriving before serve_forever (or while Event lock is held)
        must not deadlock and must skip on_listening()."""
        import signal as sig_mod

        captured_handlers: list = []
        on_listening_called = False

        def on_listening():
            nonlocal on_listening_called
            on_listening_called = True

        # Trigger the captured SIGTERM handler right inside signal.signal registration
        # so sigterm_received becomes True before on_listening() runs.
        def register_and_fire(signum, handler):
            captured_handlers.append(handler)
            if callable(handler) and len(captured_handlers) == 1:
                handler(signum, None)
            return sig_mod.SIG_DFL

        monkeypatch.setattr(wh_server.signal, "signal", register_and_fire)
        run_server(port=0, routes=[PjobRoute("zima-cr")], on_listening=on_listening)

        assert on_listening_called is False
        # First call installs handler, second call in finally restores previous handler.
        assert len(captured_handlers) == 2
        assert captured_handlers[1] == sig_mod.SIG_DFL

    def test_drain_timeout_logs_warning_and_still_closes_server(self, monkeypatch, capsys):
        monkeypatch.setattr(wh_server, "SHUTDOWN_DRAIN_SECONDS", 0.01)

        closed = threading.Event()
        real_cls = wh_server._GracefulThreadingHTTPServer

        class _FakeServer(real_cls):
            def serve_forever(self, poll_interval: float = 0.5) -> None:
                # Hold one active connection count to force wait_empty timeout.
                self._in_flight._count = 1
                raise KeyboardInterrupt()

            def server_close(self) -> None:
                closed.set()
                super().server_close()

        monkeypatch.setattr(wh_server, "_GracefulThreadingHTTPServer", _FakeServer)
        run_server(port=0, routes=[PjobRoute("zima-cr")])

        assert closed.is_set()
        err = capsys.readouterr().err
        assert "drain timed out" in err
        assert "1 request(s) still in-flight" in err

    def test_second_keyboard_interrupt_during_drain_still_closes_server(self, monkeypatch):
        closed = threading.Event()
        real_cls = wh_server._GracefulThreadingHTTPServer

        class _InterruptOnDrainServer(real_cls):
            def serve_forever(self, poll_interval: float = 0.5) -> None:
                raise KeyboardInterrupt()

            def server_close(self) -> None:
                closed.set()
                super().server_close()

        monkeypatch.setattr(wh_server, "_GracefulThreadingHTTPServer", _InterruptOnDrainServer)
        monkeypatch.setattr(
            wh_server._InFlightTracker,
            "wait_empty",
            lambda self, timeout: (_ for _ in ()).throw(KeyboardInterrupt()),
        )

        run_server(port=0, routes=[PjobRoute("zima-cr")])
        assert closed.is_set()


class TestServerExtensionsForServe:
    """Unit tests for #312 extensions to webhook server control plane."""

    @pytest.mark.parametrize(
        "host",
        [
            "127.0.0.1:\u00b2",  # Latin-1 superscript digit 2
            "localhost:\u00b9\u00b3",
            "127.0.0.1:" + "9" * 5000,  # >4300-digit int conversion guard
            "127.0.0.1:123456",
        ],
    )
    def test_non_ascii_or_oversized_port_rejected_without_raising(self, host):
        assert _is_loopback_host_header(host) is False

    def test_webhook_disabled_returns_404_while_health_merges_extra(self):
        handler = make_handler(
            routes=[],
            webhook_enabled=False,
            health_extra=lambda: {
                "service": "zima-serve",
                "webhook_enabled": False,
                "status": "spoofed",  # core key must not be overwritten
                "schedule": {"enabled": True, "code": "daily"},
            },
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["status"] == "ok"
            assert body["service"] == "zima-serve"
            assert body["webhook_enabled"] is False
            assert body["schedule"] == {"enabled": True, "code": "daily"}

            conn.request("POST", "/webhook", body=b"{}", headers={"Content-Length": "2"})
            resp2 = conn.getresponse()
            body2 = json.loads(resp2.read().decode("utf-8"))
            assert resp2.status == 404
            assert body2["error"] == "webhook disabled"
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()
            t.join(timeout=2)

    def test_health_extra_exception_does_not_break_health(self):
        def broken_extra():
            raise RuntimeError("boom")

        handler = make_handler(routes=[], health_extra=broken_extra)
        httpd = HTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.handle_request, daemon=True)
        t.start()
        try:
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert body["status"] == "ok"
            conn.close()
        finally:
            httpd.server_close()
            t.join(timeout=2)
