"""Unit tests for container HEALTHCHECK module (`zima.serve.healthcheck`, #313)."""

from __future__ import annotations

import pytest

from zima.serve.healthcheck import (
    DEFAULT_HEALTHCHECK_TIMEOUT,
    main,
    resolve_healthcheck_port,
    run_healthcheck,
)
from zima.serve.process import DEFAULT_SERVE_PORT


class TestResolveHealthcheckPort:
    def test_defaults_to_serve_port_when_unset(self):
        assert resolve_healthcheck_port(None, env={}) == DEFAULT_SERVE_PORT
        assert resolve_healthcheck_port(None, env={"ZIMA_SERVE_PORT": "   "}) == DEFAULT_SERVE_PORT

    def test_explicit_port_takes_precedence_over_env(self):
        assert resolve_healthcheck_port(9001, env={"ZIMA_SERVE_PORT": "9999"}) == 9001

    def test_reads_valid_port_from_env(self):
        assert resolve_healthcheck_port(None, env={"ZIMA_SERVE_PORT": " 8877 "}) == 8877

    @pytest.mark.parametrize(
        "port_arg,env",
        [
            (0, {}),
            (65536, {}),
            (-1, {}),
            (True, {}),
            (None, {"ZIMA_SERVE_PORT": "0"}),
            (None, {"ZIMA_SERVE_PORT": "70000"}),
            (None, {"ZIMA_SERVE_PORT": "abc"}),
            (None, {"ZIMA_SERVE_PORT": "\u00b2"}),
            (None, {"ZIMA_SERVE_PORT": "123456"}),
        ],
    )
    def test_invalid_ports_fail_closed_to_none(self, port_arg, env):
        assert resolve_healthcheck_port(port_arg, env=env) is None


class TestRunHealthcheck:
    def test_returns_zero_when_probe_succeeds(self):
        seen: list[tuple[str, int, float]] = []

        def fake_probe(host: str, port: int, *, timeout: float):
            seen.append((host, port, timeout))
            return {"status": "ok", "service": "zima-serve", "pid": 42}

        rc = run_healthcheck(
            port=None,
            timeout=2.5,
            probe_fn=fake_probe,
            env={"ZIMA_SERVE_PORT": "8900"},
        )
        assert rc == 0
        assert seen == [("127.0.0.1", 8900, 2.5)]

    def test_returns_one_when_probe_returns_none(self):
        rc = run_healthcheck(port=8765, probe_fn=lambda *a, **kw: None, env={})
        assert rc == 1

    def test_returns_one_on_invalid_port_or_timeout_without_probing(self):
        called = False

        def fail_if_called(*args, **kwargs):
            nonlocal called
            called = True
            return {"status": "ok"}

        assert run_healthcheck(port=0, probe_fn=fail_if_called, env={}) == 1
        assert (
            run_healthcheck(port=None, probe_fn=fail_if_called, env={"ZIMA_SERVE_PORT": "bad"}) == 1
        )
        assert run_healthcheck(port=8765, timeout=0, probe_fn=fail_if_called, env={}) == 1
        assert run_healthcheck(port=8765, timeout=True, probe_fn=fail_if_called, env={}) == 1
        assert called is False

    def test_main_cli_parses_args_and_invokes_probe(self, monkeypatch):
        captured: list[tuple[str, int, float]] = []

        def fake_probe(host: str, port: int, *, timeout: float):
            captured.append((host, port, timeout))
            return {"status": "ok", "service": "zima-serve", "pid": 7}

        monkeypatch.setattr("zima.serve.healthcheck.http_health_check", fake_probe)
        assert main(["--port", "9123", "--timeout", "1.5"]) == 0
        assert captured == [("127.0.0.1", 9123, 1.5)]

    def test_main_uses_default_timeout(self, monkeypatch):
        captured: list[float] = []

        def fake_probe(host: str, port: int, *, timeout: float):
            captured.append(timeout)
            return None

        monkeypatch.setattr("zima.serve.healthcheck.http_health_check", fake_probe)
        monkeypatch.delenv("ZIMA_SERVE_PORT", raising=False)
        assert main([]) == 1
        assert captured == [DEFAULT_HEALTHCHECK_TIMEOUT]
