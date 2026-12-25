"""Unit tests for zima.serve configuration, PID files, probing, and CLI (#312)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import urllib.request
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from tests.conftest import strip_ansi
from zima.cli import app
from zima.serve import process as serve_process
from zima.serve.process import (
    _argv_is_zima_serve,
    _build_child_argv,
    _build_child_env,
    _cmdline_is_zima_serve,
    _is_zima_health_payload,
    get_gateway_status,
    probe_gateway,
    read_gateway_logs,
    start_gateway,
    stop_gateway,
)
from zima.serve.runtime import (
    GatewayConfig,
    build_routes,
    read_pid_file,
    remove_pid_file_if_owned,
    validate_bind_host,
    validate_gateway_config,
    write_pid_file_atomic,
)
from zima.webhook.server import PjobRoute, make_handler

runner = CliRunner()


def _valid_health(pid: int = 12345, **extra: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "zima-serve",
        "pid": pid,
        "version": "0.10.0",
        "uptime_seconds": 1.2,
        "routes_count": 1,
        "smee": {"enabled": False, "status": "disabled", "last_activity_age_seconds": None},
        **extra,
    }


class TestGatewayValidation:
    def test_requires_pjob_or_schedule(self):
        errors = validate_gateway_config(GatewayConfig())
        assert any("--pjob" in e and "--schedule" in e for e in errors)

    def test_pjob_requires_secret_unless_allow_no_secret(self):
        cfg = GatewayConfig(routes=[PjobRoute(code="cr-job")])
        errors = validate_gateway_config(cfg)
        assert any("secret" in e.lower() for e in errors)

        cfg_ok = GatewayConfig(routes=[PjobRoute(code="cr-job")], allow_no_secret=True)
        assert validate_gateway_config(cfg_ok) == []

    def test_smee_requires_pjob_https_smee_host_and_secret(self):
        cfg = GatewayConfig(
            routes=[],
            schedule=None,
            smee_url="https://169.254.169.254/latest",
            allow_no_secret=True,
        )
        errors = validate_gateway_config(cfg)
        assert any("smee.io" in e for e in errors)
        assert any("--smee-url requires --secret" in e for e in errors)
        assert any("--smee-url requires at least one --pjob" in e for e in errors)

    def test_invalid_port_rejected(self):
        for bad in (0, -1, 70000, True):
            cfg = GatewayConfig(port=bad, routes=[PjobRoute(code="cr")], allow_no_secret=True)  # type: ignore[arg-type]
            assert any("--port" in e for e in validate_gateway_config(cfg))

    def test_build_routes_pairing_and_errors(self):
        routes, errs = build_routes(["a", "b"], ["o/r1", "o/r2"])
        assert errs == []
        assert routes == [PjobRoute("a", "o/r1"), PjobRoute("b", "o/r2")]

        _, errs_orphan = build_routes([], ["o/r1"])
        assert errs_orphan
        _, errs_mismatch = build_routes(["a", "b"], ["o/r1"])
        assert errs_mismatch
        _, errs_bad_repo = build_routes(["a"], ["bad repo"])
        assert errs_bad_repo

    def test_schedule_only_does_not_require_webhook_secret(self, config_manager):
        config_manager.save_config(
            "schedule",
            "idle-sched",
            {
                "apiVersion": "zima.io/v1",
                "kind": "Schedule",
                "metadata": {"code": "idle-sched", "name": "Idle"},
                "spec": {
                    "cycleMinutes": 45,
                    "dailyCycles": 32,
                    "stages": [{"name": "s1", "offsetMinutes": 0}],
                    "cycleTypes": [],
                    "cycleMapping": ["idle"] * 32,
                },
            },
        )
        cfg = GatewayConfig(schedule="idle-sched")
        assert validate_gateway_config(cfg, config_store=config_manager) == []

    def test_validate_bind_host_and_non_loopback_secret_guard(self):
        assert validate_bind_host("127.0.0.1") == (True, True, "")
        assert validate_bind_host("localhost") == (True, True, "")
        assert validate_bind_host("0.0.0.0") == (True, False, "")
        for bad in ("", "   ", "example.com", "127.0.0.1 0.0.0.0", "::1"):
            ok, _, err = validate_bind_host(bad)
            assert ok is False
            assert err

        # Non-loopback host + --allow-no-secret must fail closed.
        cfg_insecure = GatewayConfig(
            host="0.0.0.0",
            routes=[PjobRoute(code="cr-job")],
            allow_no_secret=True,
        )
        errors = validate_gateway_config(cfg_insecure)
        assert any("--allow-no-secret" in e for e in errors)

        # Non-loopback host WITH secret is valid.
        cfg_secure = GatewayConfig(
            host="0.0.0.0",
            routes=[PjobRoute(code="cr-job")],
            secret="s3cr3t",
        )
        assert validate_gateway_config(cfg_secure) == []

    def test_cli_respects_zima_serve_port_and_host_envvars(self, monkeypatch):
        captured: list[GatewayConfig] = []

        def fake_run_gateway(cfg: GatewayConfig, **kwargs):
            captured.append(cfg)

        monkeypatch.setattr("zima.commands.serve.run_gateway", fake_run_gateway)
        monkeypatch.setenv("ZIMA_SERVE_PORT", "9123")
        monkeypatch.setenv("ZIMA_SERVE_HOST", "0.0.0.0")
        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "env-secret")

        result = runner.invoke(app, ["serve", "--foreground", "--pjob", "demo-cr"])
        assert result.exit_code == 0, strip_ansi(result.stdout)
        assert len(captured) == 1
        assert captured[0].port == 9123
        assert captured[0].host == "0.0.0.0"
        assert captured[0].secret == "env-secret"

    def test_cli_env_file_loads_secret_port_path_and_cli_takes_precedence(
        self, monkeypatch, tmp_path: Path
    ):
        captured: list[GatewayConfig] = []

        def fake_run_gateway(cfg: GatewayConfig, **kwargs):
            captured.append(cfg)

        env_file = tmp_path / "serve.env"
        env_file.write_text(
            "ZIMA_WEBHOOK_SECRET=from-env-file\n"
            "ZIMA_SERVE_PORT=9222\n"
            "ZIMA_SERVE_HOST=0.0.0.0\n"
            "CUSTOM_AGENT_TOKEN=tok-123\n",
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(env_file, 0o600)

        monkeypatch.setattr("zima.commands.serve.run_gateway", fake_run_gateway)
        monkeypatch.delenv("ZIMA_WEBHOOK_SECRET", raising=False)
        monkeypatch.delenv("ZIMA_SERVE_PORT", raising=False)
        monkeypatch.delenv("ZIMA_SERVE_HOST", raising=False)
        monkeypatch.delenv("CUSTOM_AGENT_TOKEN", raising=False)

        # Env file supplies secret, port, host, and arbitrary child env vars
        res = runner.invoke(
            app,
            ["serve", "--foreground", "--env-file", str(env_file), "--pjob", "demo-cr"],
        )
        assert res.exit_code == 0, strip_ansi(res.stdout)
        assert captured[-1].secret == "from-env-file"
        assert captured[-1].port == 9222
        assert captured[-1].host == "0.0.0.0"
        assert os.environ.get("CUSTOM_AGENT_TOKEN") == "tok-123"

        # Explicit CLI --port overrides ZIMA_SERVE_PORT from env file
        res2 = runner.invoke(
            app,
            [
                "serve",
                "--foreground",
                "--env-file",
                str(env_file),
                "--port",
                "9333",
                "--pjob",
                "demo-cr",
            ],
        )
        assert res2.exit_code == 0, strip_ansi(res2.stdout)
        assert captured[-1].port == 9333

        # POSIX: insecure 0644 env file fails closed
        if os.name != "nt":
            os.chmod(env_file, 0o644)
            res_bad = runner.invoke(
                app,
                ["serve", "--foreground", "--env-file", str(env_file), "--pjob", "demo-cr"],
            )
            assert res_bad.exit_code == 1
            assert "chmod 600" in strip_ansi(res_bad.stdout)

    def test_missing_schedule_rejected(self, config_manager):
        cfg = GatewayConfig(schedule="does-not-exist")
        errors = validate_gateway_config(cfg, config_store=config_manager)
        assert any("not found" in e for e in errors)


class TestPidFileHelpers:
    def test_atomic_write_read_and_owner_checked_remove(self, tmp_path: Path):
        pid_file = tmp_path / "serve" / "serve.pid"
        write_pid_file_atomic(pid_file, {"pid": 4321, "host": "127.0.0.1", "port": 9001})
        data = read_pid_file(pid_file)
        assert data is not None
        assert data["pid"] == 4321
        assert data["port"] == 9001

        # Different owner must NOT remove the PID file
        assert remove_pid_file_if_owned(pid_file, 9999) is False
        assert pid_file.exists()

        # Matching owner removes it
        assert remove_pid_file_if_owned(pid_file, 4321) is True
        assert not pid_file.exists()

    @pytest.mark.parametrize(
        "content",
        [
            "",
            "{bad json",
            json.dumps(["not-a-dict"]),
            json.dumps({"pid": 0, "port": 8765}),
            json.dumps({"pid": True, "port": 8765}),
            json.dumps({"pid": 123, "port": 70000}),
            json.dumps({"pid": 123, "port": 8765, "host": "evil.example"}),
        ],
    )
    def test_corrupt_or_invalid_pid_file_returns_none(self, tmp_path: Path, content: str):
        pid_file = tmp_path / "serve.pid"
        pid_file.write_text(content, encoding="utf-8")
        assert read_pid_file(pid_file) is None


class TestChildSpawnSecurityAndHealthValidation:
    def test_child_argv_never_contains_secret_and_env_carries_it(self, tmp_path: Path):
        cfg = GatewayConfig(
            port=9123,
            routes=[PjobRoute("cr-a", "owner/repo")],
            secret="super-secret-value",
            smee_url="https://smee.io/test",
            schedule="daily",
        )
        argv = _build_child_argv(cfg, pid_file=tmp_path / "serve.pid")
        assert "super-secret-value" not in argv
        assert "--secret" not in argv
        assert "--pjob" in argv and "cr-a" in argv
        assert "--repo" in argv and "owner/repo" in argv
        assert "--schedule" in argv and "daily" in argv

        env = _build_child_env(cfg)
        assert env["ZIMA_WEBHOOK_SECRET"] == "super-secret-value"

        cfg_no_sec = GatewayConfig(routes=[PjobRoute("cr-a")], allow_no_secret=True)
        assert "ZIMA_WEBHOOK_SECRET" not in _build_child_env(cfg_no_sec)

    def test_zima_health_payload_rejects_unrelated_and_legacy_http_services(self):
        assert _is_zima_health_payload(_valid_health()) is True
        assert _is_zima_health_payload({"status": "ok"}) is False
        # Legacy `zima webhook-server` omits `service: "zima-serve"` and must NOT match
        legacy_payload = {
            "status": "ok",
            "pid": 12345,
            "version": "0.10.0",
            "uptime_seconds": 5.0,
            "routes_count": 1,
            "smee": {"enabled": False, "status": "disabled", "last_activity_age_seconds": None},
        }
        assert _is_zima_health_payload(legacy_payload) is False
        assert _is_zima_health_payload({**legacy_payload, "service": "webhook-server"}) is False
        assert (
            _is_zima_health_payload(
                {
                    "status": "ok",
                    "service": "zima-serve",
                    "pid": True,
                    "version": "1",
                    "routes_count": 0,
                }
            )
            is False
        )
        assert (
            _is_zima_health_payload(
                {
                    "status": "error",
                    "service": "zima-serve",
                    "pid": 123,
                    "version": "1",
                    "routes_count": 0,
                }
            )
            is False
        )
        assert _is_zima_health_payload("ok") is False

    def test_serve_status_and_stop_do_not_mistake_or_stop_legacy_webhook_server(
        self, tmp_path: Path
    ):
        shutdown_called = threading.Event()
        handler = make_handler(
            routes=[PjobRoute("legacy-cr")],
            on_shutdown=shutdown_called.set,
        )
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        port = httpd.server_address[1]
        t = threading.Thread(target=httpd.serve_forever, daemon=True)
        t.start()
        try:
            pid_file = tmp_path / "serve.pid"
            st = get_gateway_status(port=port, pid_file=pid_file)
            assert st.running is False

            stop_res = stop_gateway(port=port, pid_file=pid_file)
            assert stop_res.ok is True
            assert stop_res.stopped is False
            assert stop_res.method == "not_running"
            assert not shutdown_called.is_set()

            # Legacy webhook-server is completely undisturbed
            conn = HTTPConnection("127.0.0.1", port, timeout=3)
            conn.request("GET", "/health", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            assert resp.status == 200
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_gateway_process_identity_matching(self):
        # Detached background module form
        assert _argv_is_zima_serve(["/usr/bin/python3", "-m", "zima.serve", "--port", "8765"])
        assert _argv_is_zima_serve(["python", "-mzima.serve", "--port", "8765"])
        # Foreground CLI forms (direct binary, python -m zima, and POSIX shebang console script)
        assert _argv_is_zima_serve(["/venv/bin/zima", "serve", "--foreground", "--port", "8765"])
        assert _argv_is_zima_serve(
            ["/venv/bin/python", "/usr/local/bin/zima", "serve", "--foreground", "--port", "8765"]
        )
        assert _argv_is_zima_serve(
            [
                "/venv/bin/python3.13",
                "-u",
                "/venv/bin/zima",
                "serve",
                "--port",
                "8765",
                "--foreground",
            ]
        )
        assert _argv_is_zima_serve(
            ["python3", "-m", "zima", "serve", "--foreground", "--port", "8765"]
        )
        # Non-gateway processes must NOT match
        assert not _argv_is_zima_serve(["/usr/sbin/sshd", "-D"])
        assert not _argv_is_zima_serve(["grep", "zima.serve", "file.log"])
        assert not _argv_is_zima_serve(["grep", "zima", "serve", "--foreground"])
        assert not _argv_is_zima_serve(["/bin/bash", "-c", "zima serve --foreground"])
        assert not _argv_is_zima_serve(["python3", "-c", "zima serve --foreground"])
        assert not _argv_is_zima_serve(["python3", "-m", "zima.webhook"])
        assert not _argv_is_zima_serve(["python3", "-m", "zima.serve_other"])
        assert not _argv_is_zima_serve(["/venv/bin/zima", "serve", "status"])
        assert not _argv_is_zima_serve(
            ["/venv/bin/python", "/usr/local/bin/zima", "serve", "status"]
        )
        assert not _argv_is_zima_serve(
            ["/venv/bin/python", "/usr/local/bin/zima", "webhook-server", "--foreground"]
        )

        # Flat cmdline path uses the exact same rule as argv tokens
        assert _cmdline_is_zima_serve(
            r"C:\Python313\python.exe -m zima.serve --port 8765 --pid-file C:\a\serve.pid"
        )
        assert _cmdline_is_zima_serve(r'"C:\Program Files\zima.exe" serve --foreground --port 8765')
        assert _cmdline_is_zima_serve("/usr/bin/python3 -m 'zima.serve' --port 8765")
        assert _cmdline_is_zima_serve("/usr/local/bin/zima serve --foreground --port 8765")
        assert _cmdline_is_zima_serve(
            "/venv/bin/python /usr/local/bin/zima serve --foreground --port 8765"
        )
        assert not _cmdline_is_zima_serve("/bin/bash -c 'echo zima.serve'")
        assert not _cmdline_is_zima_serve("/bin/bash -c 'zima serve --foreground'")
        assert not _cmdline_is_zima_serve("python3 -m zima.serve_fake --port 8765")
        assert not _cmdline_is_zima_serve("zima serve status --json")

    def test_http_health_check_bypasses_http_proxy(self, monkeypatch):
        captured_handlers: list = []

        class _FakeResp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps(_valid_health(pid=777)).encode("utf-8")

        class _FakeOpener:
            def open(self, url, timeout=2.0):
                return _FakeResp()

        def fake_build_opener(*handlers):
            captured_handlers.extend(handlers)
            return _FakeOpener()

        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
        monkeypatch.setattr(urllib.request, "build_opener", fake_build_opener)
        res = serve_process.http_health_check("127.0.0.1", 8765)
        assert res is not None and res["pid"] == 777
        assert any(
            isinstance(h, urllib.request.ProxyHandler) and h.proxies == {}
            for h in captured_handlers
        )


class TestProbeStartStopStateMachine:
    def test_probe_cleans_stale_dead_pid_and_corrupt_pid(self, tmp_path: Path, monkeypatch):
        pid_file = tmp_path / "serve.pid"
        write_pid_file_atomic(pid_file, {"pid": 54321, "host": "127.0.0.1", "port": 9010})
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(serve_process, "_is_pid_alive", lambda pid: False)

        st = get_gateway_status(clean_stale_pid=True, pid_file=pid_file)
        assert st.running is False
        assert st.stale_pid_cleaned is True
        assert st.unreachable_pid is None
        assert not pid_file.exists()

        # Corrupt PID file also cleaned
        pid_file.write_text("not-json", encoding="utf-8")
        assert probe_gateway(clean_stale_pid=True, pid_file=pid_file) is None
        assert not pid_file.exists()

    def test_status_reports_unreachable_live_gateway_pid_without_claiming_running(
        self, tmp_path: Path, monkeypatch
    ):
        pid_file = tmp_path / "serve.pid"
        write_pid_file_atomic(pid_file, {"pid": 8888, "host": "127.0.0.1", "port": 9010})
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(serve_process, "_identify_gateway_process", lambda pid: True)

        st = get_gateway_status(clean_stale_pid=True, pid_file=pid_file)
        assert st.running is False
        assert st.stale_pid_cleaned is False
        assert st.unreachable_pid == 8888
        assert pid_file.exists()

    def test_reused_unrelated_pid_is_cleaned_as_stale_and_never_killed(
        self, tmp_path: Path, monkeypatch
    ):
        # Use our own live pytest PID: guaranteed alive and NOT a zima.serve process.
        unrelated_pid = os.getpid()
        pid_file = tmp_path / "serve.pid"
        write_pid_file_atomic(pid_file, {"pid": unrelated_pid, "host": "127.0.0.1", "port": 9015})
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)

        st = get_gateway_status(clean_stale_pid=True, pid_file=pid_file)
        assert st.running is False
        assert st.stale_pid_cleaned is True
        assert st.unreachable_pid is None
        assert not pid_file.exists()

        # Re-create stale PID file pointing to unrelated live PID and call stop_gateway:
        # must clean PID file, return not_running, and NEVER call terminate_pid.
        write_pid_file_atomic(pid_file, {"pid": unrelated_pid, "host": "127.0.0.1", "port": 9015})
        killed: list[int] = []
        monkeypatch.setattr(
            serve_process,
            "terminate_pid",
            lambda pid, **kw: killed.append(pid) or "killed",
        )
        stop_res = stop_gateway(pid_file=pid_file)
        assert stop_res.ok is True
        assert stop_res.stopped is False
        assert stop_res.method == "not_running"
        assert stop_res.stale_pid_cleaned is True
        assert killed == []
        assert not pid_file.exists()

    def test_stop_hung_gateway_kills_verified_pid_and_refuses_unverified_pid(
        self, tmp_path: Path, monkeypatch
    ):
        pid_file = tmp_path / "serve.pid"
        monkeypatch.setattr(serve_process.time, "sleep", lambda s: None)
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)

        # Case A: verified hung zima.serve process -> killed via terminate_pid
        write_pid_file_atomic(pid_file, {"pid": 7777, "host": "127.0.0.1", "port": 9016})
        alive = {"flag": True}
        monkeypatch.setattr(serve_process, "_identify_gateway_process", lambda pid: True)
        monkeypatch.setattr(serve_process, "_is_pid_alive", lambda pid: alive["flag"])
        killed: list[int] = []

        def fake_kill(pid, **kw):
            killed.append(pid)
            alive["flag"] = False
            return "killed"

        monkeypatch.setattr(serve_process, "terminate_pid", fake_kill)
        res = stop_gateway(pid_file=pid_file)
        assert res.ok is True and res.stopped is True and res.method == "signal"
        assert killed == [7777]
        assert not pid_file.exists()

        # Case B: unverifiable PID identity (None) -> fail-closed, refuse to signal
        write_pid_file_atomic(pid_file, {"pid": 7778, "host": "127.0.0.1", "port": 9016})
        killed.clear()
        monkeypatch.setattr(serve_process, "_identify_gateway_process", lambda pid: None)
        res_unverified = stop_gateway(pid_file=pid_file)
        assert res_unverified.ok is False
        assert res_unverified.stopped is False
        assert "unable to verify" in res_unverified.error
        assert killed == []
        assert pid_file.exists()

    def test_start_rejects_already_running_and_handles_immediate_exit(
        self, tmp_path: Path, monkeypatch
    ):
        pid_file = tmp_path / "serve.pid"
        log_file = tmp_path / "serve.log"
        cfg = GatewayConfig(port=9020, routes=[PjobRoute("cr")], allow_no_secret=True)

        monkeypatch.setattr(
            serve_process,
            "http_health_check",
            lambda host, port, **kw: _valid_health(pid=1111) if port == 9020 else None,
        )
        res = start_gateway(cfg, pid_file=pid_file, log_file=log_file)
        assert res.ok is False
        assert res.already_running is True
        assert res.pid == 1111

        # Immediate child crash fails fast without waiting full timeout
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)

        class _DeadPopen:
            pid = 2222

            def poll(self):
                return 1

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _DeadPopen())
        res2 = start_gateway(cfg, startup_timeout=5.0, pid_file=pid_file, log_file=log_file)
        assert res2.ok is False
        assert "exited immediately (code 1)" in res2.error

    def test_start_records_real_health_pid_and_timeout_kills_hung_child(
        self, tmp_path: Path, monkeypatch
    ):
        pid_file = tmp_path / "serve.pid"
        log_file = tmp_path / "serve.log"
        cfg = GatewayConfig(port=9021, routes=[PjobRoute("cr")], allow_no_secret=True)

        class _AlivePopen:
            pid = 3000  # simulates Windows venv launcher stub PID

            def poll(self):
                return None

        monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: _AlivePopen())
        calls = {"n": 0}

        def health_after_one(host, port, **kw):
            calls["n"] += 1
            # First call is pre-start probe -> None; second call -> real child PID 3001
            return _valid_health(pid=3001) if calls["n"] >= 2 else None

        monkeypatch.setattr(serve_process, "http_health_check", health_after_one)
        monkeypatch.setattr(serve_process.time, "sleep", lambda s: None)

        res = start_gateway(cfg, startup_timeout=2.0, pid_file=pid_file, log_file=log_file)
        assert res.ok is True
        assert res.pid == 3001
        assert read_pid_file(pid_file)["pid"] == 3001  # type: ignore[index]

        # Timeout path kills hung child via terminate_process
        killed: list = []
        monkeypatch.setattr(serve_process, "http_health_check", lambda *a, **kw: None)
        monkeypatch.setattr(serve_process, "_is_pid_alive", lambda pid: False)
        monkeypatch.setattr(
            serve_process,
            "terminate_process",
            lambda proc, **kw: killed.append(proc.pid) or "killed",
        )
        res_to = start_gateway(cfg, startup_timeout=0.05, pid_file=pid_file, log_file=log_file)
        assert res_to.ok is False
        assert "failed to become healthy" in res_to.error
        assert killed == [3000]

    def test_stop_prefers_http_shutdown_and_falls_back_to_terminate_pid(
        self, tmp_path: Path, monkeypatch
    ):
        pid_file = tmp_path / "serve.pid"
        write_pid_file_atomic(pid_file, {"pid": 4444, "host": "127.0.0.1", "port": 9030})
        monkeypatch.setattr(serve_process.time, "sleep", lambda s: None)

        # Case 1: graceful HTTP /shutdown succeeds
        state = {"alive": True}
        monkeypatch.setattr(
            serve_process,
            "http_health_check",
            lambda *a, **kw: _valid_health(pid=4444) if state["alive"] else None,
        )
        monkeypatch.setattr(serve_process, "_is_pid_alive", lambda pid: state["alive"])

        def do_shutdown(*a, **kw):
            state["alive"] = False
            return True

        monkeypatch.setattr(serve_process, "http_shutdown", do_shutdown)
        res = stop_gateway(timeout=1.0, pid_file=pid_file)
        assert res.ok is True and res.stopped is True and res.method == "http" and res.pid == 4444
        assert not pid_file.exists()

        # Case 2: HTTP /shutdown fails -> fallback to terminate_pid
        write_pid_file_atomic(pid_file, {"pid": 5555, "host": "127.0.0.1", "port": 9030})
        state2 = {"alive": True}
        monkeypatch.setattr(
            serve_process,
            "http_health_check",
            lambda *a, **kw: _valid_health(pid=5555) if state2["alive"] else None,
        )
        monkeypatch.setattr(serve_process, "_is_pid_alive", lambda pid: state2["alive"])
        monkeypatch.setattr(serve_process, "_identify_gateway_process", lambda pid: state2["alive"])
        monkeypatch.setattr(serve_process, "http_shutdown", lambda *a, **kw: False)
        term_calls: list[int] = []

        def fake_terminate_pid(pid, **kw):
            term_calls.append(pid)
            state2["alive"] = False
            return "killed"

        monkeypatch.setattr(serve_process, "terminate_pid", fake_terminate_pid)
        res2 = stop_gateway(timeout=0.5, pid_file=pid_file)
        assert res2.ok is True and res2.stopped is True and res2.method == "signal"
        assert term_calls == [5555]
        assert not pid_file.exists()

    def test_read_gateway_logs_tail(self, tmp_path: Path):
        log_file = tmp_path / "serve.log"
        assert read_gateway_logs(tail=10, log_file=log_file) == []
        log_file.write_text("\n".join(f"line-{i}" for i in range(1, 11)), encoding="utf-8")
        assert read_gateway_logs(tail=3, log_file=log_file) == ["line-8", "line-9", "line-10"]
        assert read_gateway_logs(tail=0, log_file=log_file) == []


class TestServeCLI:
    def test_help_and_bare_serve_requires_foreground_or_subcommand(self):
        help_res = runner.invoke(app, ["serve", "--help"])
        clean_help = strip_ansi(help_res.output)
        assert help_res.exit_code == 0
        for token in ("--foreground", "start", "stop", "status", "logs"):
            assert token in clean_help

        bare_res = runner.invoke(app, ["serve"])
        clean_bare = strip_ansi(bare_res.output)
        assert bare_res.exit_code == 1
        assert "--foreground" in clean_bare
        assert "zima serve start" in clean_bare

    def test_invalid_port_rejected_on_status_and_stop(self):
        for sub in ("status", "stop"):
            res = runner.invoke(app, ["serve", sub, "--port", "99999"])
            assert res.exit_code == 1
            assert "Invalid --port" in strip_ansi(res.output)
