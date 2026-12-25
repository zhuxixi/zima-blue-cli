"""Unit tests for `zima service` host OS wrappers (Linux systemd --user & macOS launchd, #314)."""

from __future__ import annotations

import configparser
import json
import os
import plistlib
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from tests.conftest import strip_ansi
from zima.cli import app
from zima.serve.process import GatewayProbe
from zima.serve.service import (
    DEFAULT_LINUX_SERVICE_NAME,
    DEFAULT_MACOS_LABEL,
    ServiceSpec,
    _systemd_escape_arg,
    check_env_file_permissions,
    detect_platform,
    ensure_env_file,
    get_service_file_path,
    get_service_status,
    install_service,
    load_serve_env_file,
    parse_env_file_content,
    render_service_config,
    render_systemd_unit,
    resolve_zima_command,
    uninstall_service,
    validate_service_name,
)
from zima.webhook.server import PjobRoute

REPO_ROOT = Path(__file__).resolve().parents[2]
runner = CliRunner()


def _make_spec(
    tmp_path: Path,
    *,
    platform: str = "linux",
    service_name: str | None = None,
    routes: list[PjobRoute] | None = None,
    smee_url: str | None = "https://smee.io/test-channel",
    schedule: str | None = None,
    port: int = 8765,
    host: str = "127.0.0.1",
    allow_no_secret: bool = False,
    env_file: Path | None = None,
    zima_cmd: list[str] | None = None,
) -> ServiceSpec:
    zima_home = tmp_path / "zima-home"
    return ServiceSpec(
        platform=platform,
        service_name=(
            service_name
            if service_name is not None
            else (DEFAULT_LINUX_SERVICE_NAME if platform == "linux" else DEFAULT_MACOS_LABEL)
        ),
        zima_cmd=zima_cmd if zima_cmd is not None else ["/usr/local/bin/zima"],
        env_file=env_file if env_file is not None else zima_home / "serve.env",
        zima_home=zima_home,
        port=port,
        host=host,
        routes=routes if routes is not None else [PjobRoute("zima-cr", "zhuxixi/zima-blue-cli")],
        smee_url=smee_url,
        schedule=schedule,
        allow_no_secret=allow_no_secret,
    )


def _ok_runner(calls: list[list[str]]):
    def _run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return _run


class TestPlatformAndNameValidation:
    def test_detect_platform_auto_and_explicit(self):
        assert detect_platform("auto", sys_platform="linux") == "linux"
        assert detect_platform("auto", sys_platform="darwin") == "macos"
        assert detect_platform("linux", sys_platform="win32") == "linux"
        assert detect_platform("macos", sys_platform="win32") == "macos"
        assert detect_platform("darwin", sys_platform="linux") == "macos"

        with pytest.raises(ValueError, match="not supported"):
            detect_platform("auto", sys_platform="win32")
        with pytest.raises(ValueError, match="Unsupported platform"):
            detect_platform("freebsd", sys_platform="linux")

    @pytest.mark.parametrize(
        "name",
        [
            "zima-webhook",
            "zima-webhook.service",
            "ZIMA-WEBHOOK",
            "io.zima.webhook",
            "io.zima.webhook.plist",
        ],
    )
    def test_protected_legacy_service_names_rejected(self, name):
        for plat in ("linux", "macos"):
            ok, err = validate_service_name(name, plat)
            assert ok is False
            assert "protected legacy service" in err.lower()

    @pytest.mark.parametrize("bad", ["", " ", "a/b", "a\\b", "../evil", "bad name", "-leading"])
    def test_malformed_service_names_rejected(self, bad):
        ok, _ = validate_service_name(bad, "linux")
        assert ok is False

    def test_resolve_zima_command_falls_back_to_python_module(self):
        assert resolve_zima_command("/usr/local/bin/zima") == ["/usr/local/bin/zima"]
        assert resolve_zima_command(
            None, which_fn=lambda _: "/opt/bin/zima", python_executable="/usr/bin/python3"
        ) == ["/opt/bin/zima"]
        assert resolve_zima_command(
            None, which_fn=lambda _: None, python_executable="/usr/bin/python3"
        ) == ["/usr/bin/python3", "-m", "zima"]


class TestRenderSnapshots:
    def test_render_linux_systemd_unit_snapshot_is_valid_ini(self, tmp_path: Path):
        spec = _make_spec(tmp_path, platform="linux")
        unit_text = render_service_config(spec)

        # Must parse cleanly as INI/systemd sections (allow repeated Environment= lines)
        parser = configparser.ConfigParser(interpolation=None, strict=False)
        parser.read_string(unit_text)
        assert set(parser.sections()) == {"Unit", "Service", "Install"}
        assert parser["Service"]["Type"] == "simple"
        assert parser["Service"]["Restart"] == "on-failure"
        assert parser["Service"]["RestartSec"] == "5"
        assert parser["Service"]["TimeoutStopSec"] == "35"
        assert parser["Service"]["EnvironmentFile"] == _systemd_escape_arg(str(spec.env_file))
        assert parser["Install"]["WantedBy"] == "default.target"

        exec_start = parser["Service"]["ExecStart"]
        assert exec_start.startswith("/usr/local/bin/zima serve --foreground")
        assert "--port 8765" in exec_start
        assert "--pjob zima-cr --repo zhuxixi/zima-blue-cli" in exec_start
        assert "--smee-url https://smee.io/test-channel" in exec_start
        # Secrets must never appear in unit files
        assert "--secret" not in unit_text
        assert "env-file-runtime-secret" not in unit_text

    def test_render_linux_systemd_escapes_spaces_and_percent_specifiers(self, tmp_path: Path):
        spaced_dir = tmp_path / "my 100% home"
        spec = _make_spec(
            tmp_path,
            platform="linux",
            env_file=spaced_dir / "serve.env",
            zima_cmd=["/opt/my tools/zima"],
        )
        spec.zima_home = spaced_dir
        unit_text = render_systemd_unit(spec)

        assert 'EnvironmentFile="' in unit_text
        assert "100%%" in unit_text
        assert '"/opt/my tools/zima"' in unit_text

    def test_render_macos_launchd_plist_parses_with_plistlib(self, tmp_path: Path):
        spec = _make_spec(tmp_path, platform="macos", host="0.0.0.0", port=9000)
        xml_text = render_service_config(spec)

        parsed = plistlib.loads(xml_text.encode("utf-8"))
        assert parsed["Label"] == DEFAULT_MACOS_LABEL
        assert parsed["RunAtLoad"] is True
        assert parsed["KeepAlive"] == {"SuccessfulExit": False}
        assert parsed["ThrottleInterval"] == 5
        assert parsed["ExitTimeOut"] == 35
        assert parsed["EnvironmentVariables"]["PYTHONUNBUFFERED"] == "1"
        assert parsed["EnvironmentVariables"]["ZIMA_HOME"] == str(spec.zima_home)
        assert parsed["StandardOutPath"] == str(spec.zima_home / "serve" / "service.log")
        assert parsed["StandardErrorPath"] == str(spec.zima_home / "serve" / "service.log")

        argv = parsed["ProgramArguments"]
        assert argv[:5] == [
            "/usr/local/bin/zima",
            "serve",
            "--foreground",
            "--env-file",
            str(spec.env_file),
        ]
        assert "--port" in argv and "9000" in argv
        assert "--host" in argv and "0.0.0.0" in argv
        assert "--pjob" in argv and "zima-cr" in argv
        assert "--secret" not in argv
        assert "ZIMA_WEBHOOK_SECRET" not in parsed["EnvironmentVariables"]
        assert "env-file-runtime-secret" not in xml_text

    def test_render_rejects_non_loopback_allow_no_secret(self, tmp_path: Path):
        spec = _make_spec(
            tmp_path,
            platform="linux",
            host="0.0.0.0",
            smee_url=None,
            allow_no_secret=True,
        )
        with pytest.raises(ValueError, match="--allow-no-secret"):
            render_service_config(spec)

    def test_render_rejects_relative_executable_path(self, tmp_path: Path):
        spec = _make_spec(tmp_path, platform="linux", zima_cmd=["zima"])
        with pytest.raises(ValueError, match="absolute path"):
            render_service_config(spec)


class TestEnvFilePermissionsAndParsing:
    def test_parse_env_file_content_supports_comments_and_quotes(self):
        parsed = parse_env_file_content("""
            # comment line
            ; systemd comment line
            ZIMA_WEBHOOK_SECRET="my-secret"
            PATH='/usr/local/bin:/usr/bin'
            ZIMA_SERVE_PORT=8765
            """)
        assert parsed == {
            "ZIMA_WEBHOOK_SECRET": "my-secret",
            "PATH": "/usr/local/bin:/usr/bin",
            "ZIMA_SERVE_PORT": "8765",
        }

    def test_parse_env_file_rejects_malformed_lines(self):
        with pytest.raises(ValueError, match="KEY=VALUE"):
            parse_env_file_content("NOT_AN_ASSIGNMENT\n")
        with pytest.raises(ValueError, match="invalid environment variable name"):
            parse_env_file_content("123BAD=value\n")

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
    def test_check_env_file_permissions_enforces_0600(self, tmp_path: Path):
        env_path = tmp_path / "serve.env"
        env_path.write_text("ZIMA_WEBHOOK_SECRET=abc\n", encoding="utf-8")

        os.chmod(env_path, 0o600)
        assert check_env_file_permissions(env_path) == (True, "")

        os.chmod(env_path, 0o400)
        assert check_env_file_permissions(env_path) == (True, "")

        for bad_mode in (0o644, 0o640, 0o604, 0o660):
            os.chmod(env_path, bad_mode)
            ok, err = check_env_file_permissions(env_path)
            assert ok is False
            assert "chmod 600" in err

        # Symlink to an insecure file must also be rejected
        os.chmod(env_path, 0o644)
        link = tmp_path / "link.env"
        link.symlink_to(env_path)
        ok_link, err_link = check_env_file_permissions(link)
        assert ok_link is False
        assert "chmod 600" in err_link

    def test_check_env_file_permissions_skips_mode_bits_on_win32(self, tmp_path: Path):
        env_path = tmp_path / "serve.env"
        env_path.write_text("PATH=/bin\n", encoding="utf-8")
        assert check_env_file_permissions(env_path, platform_name="win32") == (True, "")

    def test_check_env_file_permissions_rejects_directory_and_missing(self, tmp_path: Path):
        ok_missing, _ = check_env_file_permissions(tmp_path / "nope.env")
        assert ok_missing is False
        ok_dir, _ = check_env_file_permissions(tmp_path)
        assert ok_dir is False

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
    def test_ensure_env_file_creates_0600_template_and_loads_cleanly(self, tmp_path: Path):
        env_path = tmp_path / "nested" / "serve.env"
        ok, status = ensure_env_file(env_path, default_path_env="/usr/local/bin:/usr/bin")
        assert ok is True
        assert status == "created"
        mode = stat.S_IMODE(os.stat(env_path).st_mode)
        assert mode == 0o600
        loaded = load_serve_env_file(env_path)
        assert loaded["PATH"] == "/usr/local/bin:/usr/bin"


class TestInstallUninstallStatus:
    def test_install_anti_clobber_refuses_existing_without_force(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux")
        target = get_service_file_path("linux", spec.service_name, home_dir=home)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("original-content", encoding="utf-8")

        calls: list[list[str]] = []
        res = install_service(spec, force=False, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is False
        assert "--force" in res.error
        assert target.read_text(encoding="utf-8") == "original-content"
        assert calls == []

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX mode bits only")
    def test_install_rejects_insecure_0644_env_file(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux")
        spec.env_file.parent.mkdir(parents=True, exist_ok=True)
        spec.env_file.write_text("ZIMA_WEBHOOK_SECRET=topsecret\n", encoding="utf-8")
        os.chmod(spec.env_file, 0o644)

        calls: list[list[str]] = []
        res = install_service(spec, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is False
        assert "chmod 600" in res.error
        assert calls == []
        assert not get_service_file_path("linux", spec.service_name, home_dir=home).exists()

    def test_install_protected_zima_webhook_rejected_even_with_force(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux", service_name="zima-webhook.service")
        calls: list[list[str]] = []
        res = install_service(spec, force=True, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is False
        assert "protected legacy service" in res.error.lower()
        assert calls == []

    def test_install_linux_fresh_with_secret_runs_daemon_reload_and_enable_now(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux")
        spec.env_file.parent.mkdir(parents=True, exist_ok=True)
        spec.env_file.write_text("ZIMA_WEBHOOK_SECRET=s3cr3t\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(spec.env_file, 0o600)

        calls: list[list[str]] = []
        res = install_service(spec, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is True
        assert res.started is True
        assert res.pending_secret is False
        assert res.service_file is not None and res.service_file.exists()
        assert calls == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", "zima-serve.service"],
        ]

        # Re-install with --force restarts running unit
        calls.clear()
        res2 = install_service(spec, force=True, home_dir=home, runner=_ok_runner(calls))
        assert res2.ok is True
        assert calls == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "zima-serve.service"],
            ["systemctl", "--user", "restart", "zima-serve.service"],
        ]

    def test_install_linux_new_skeleton_env_skips_start_when_secret_missing(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux")
        calls: list[list[str]] = []

        res = install_service(spec, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is True
        assert res.env_file_created is True
        assert res.pending_secret is True
        assert res.started is False
        assert calls == [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "zima-serve.service"],
        ]

    def test_install_macos_bootstrap_and_force_bootout(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="macos")
        spec.env_file.parent.mkdir(parents=True, exist_ok=True)
        spec.env_file.write_text("ZIMA_WEBHOOK_SECRET=s3cr3t\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(spec.env_file, 0o600)

        calls: list[list[str]] = []
        res = install_service(spec, home_dir=home, runner=_ok_runner(calls))
        assert res.ok is True
        assert res.started is True
        assert res.service_file is not None and res.service_file.exists()
        assert (spec.zima_home / "serve").is_dir()
        assert len(calls) == 1
        assert calls[0][:2] == ["launchctl", "bootstrap"]
        assert calls[0][3] == str(res.service_file)

        # Force reinstall does bootout then bootstrap
        calls.clear()
        res2 = install_service(spec, force=True, home_dir=home, runner=_ok_runner(calls))
        assert res2.ok is True
        assert [c[:2] for c in calls] == [
            ["launchctl", "bootout"],
            ["launchctl", "bootstrap"],
        ]

    def test_uninstall_removes_service_file_but_preserves_env_file(self, tmp_path: Path):
        home = tmp_path / "home"
        spec = _make_spec(tmp_path, platform="linux")
        spec.env_file.parent.mkdir(parents=True, exist_ok=True)
        spec.env_file.write_text("ZIMA_WEBHOOK_SECRET=keep-me\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(spec.env_file, 0o600)

        calls: list[list[str]] = []
        install_service(spec, home_dir=home, runner=_ok_runner(calls))
        unit_file = get_service_file_path("linux", spec.service_name, home_dir=home)
        assert unit_file.exists()

        calls.clear()
        ures = uninstall_service(
            "linux", spec.service_name, home_dir=home, runner=_ok_runner(calls)
        )
        assert ures.ok is True
        assert ures.removed is True
        assert not unit_file.exists()
        assert spec.env_file.exists()
        assert calls == [
            ["systemctl", "--user", "disable", "--now", "zima-serve.service"],
            ["systemctl", "--user", "daemon-reload"],
        ]

        # Idempotent second uninstall
        ures2 = uninstall_service("linux", spec.service_name, home_dir=home, runner=_ok_runner([]))
        assert ures2.ok is True
        assert ures2.removed is False

    def test_uninstall_macos_runs_bootout_and_removes_plist(self, tmp_path: Path):
        home = tmp_path / "home"
        plist_file = get_service_file_path("macos", DEFAULT_MACOS_LABEL, home_dir=home)
        plist_file.parent.mkdir(parents=True, exist_ok=True)
        plist_file.write_text("<plist/>", encoding="utf-8")

        calls: list[list[str]] = []
        res = uninstall_service(
            "macos", DEFAULT_MACOS_LABEL, home_dir=home, runner=_ok_runner(calls)
        )
        assert res.ok is True
        assert res.removed is True
        assert not plist_file.exists()
        assert len(calls) == 1 and calls[0][:2] == ["launchctl", "bootout"]

    def test_get_service_status_combines_manager_env_and_probe(self, tmp_path: Path):
        home = tmp_path / "home"
        env_file = tmp_path / "serve.env"
        env_file.write_text("ZIMA_WEBHOOK_SECRET=abc\n", encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(env_file, 0o600)

        unit = get_service_file_path("linux", DEFAULT_LINUX_SERVICE_NAME, home_dir=home)
        unit.parent.mkdir(parents=True, exist_ok=True)
        unit.write_text("[Unit]\n", encoding="utf-8")

        def fake_runner(cmd, **kwargs):
            if "is-enabled" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="enabled\n", stderr="")
            if "is-active" in cmd:
                return subprocess.CompletedProcess(cmd, 0, stdout="active\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        def fake_probe(**kw):
            return GatewayProbe(
                host="127.0.0.1",
                port=8765,
                pid=4321,
                health={"status": "ok", "service": "zima-serve", "pid": 4321},
            )

        st = get_service_status(
            "linux",
            DEFAULT_LINUX_SERVICE_NAME,
            env_file=env_file,
            home_dir=home,
            runner=fake_runner,
            probe_fn=fake_probe,
        )
        assert st.installed is True
        assert st.manager_enabled is True
        assert st.manager_active is True
        assert st.env_file_ok is True
        assert st.gateway_healthy is True
        assert st.gateway_pid == 4321


class TestServiceCliAndDocs:
    def test_cli_render_linux_and_macos(self, tmp_path: Path):
        res_linux = runner.invoke(
            app,
            [
                "service",
                "render",
                "--platform",
                "linux",
                "--zima-bin",
                "/usr/local/bin/zima",
                "--env-file",
                str(tmp_path / "serve.env"),
                "--pjob",
                "demo-cr",
            ],
        )
        assert res_linux.exit_code == 0, strip_ansi(res_linux.stdout)
        assert "Restart=on-failure" in res_linux.stdout
        assert "EnvironmentFile=" in res_linux.stdout

        res_macos = runner.invoke(
            app,
            [
                "service",
                "render",
                "--platform",
                "macos",
                "--zima-bin",
                "/usr/local/bin/zima",
                "--env-file",
                str(tmp_path / "serve.env"),
                "--pjob",
                "demo-cr",
            ],
        )
        assert res_macos.exit_code == 0, strip_ansi(res_macos.stdout)
        parsed = plistlib.loads(res_macos.stdout.encode("utf-8"))
        assert parsed["RunAtLoad"] is True
        assert parsed["KeepAlive"] == {"SuccessfulExit": False}

    def test_cli_status_json_output(self, monkeypatch, tmp_path: Path):
        from zima.serve.service import ServiceStatus

        fake_status = ServiceStatus(
            platform="linux",
            service_name="zima-serve",
            service_file=tmp_path / "zima-serve.service",
            installed=True,
            manager_enabled=True,
            manager_active=True,
            manager_detail="active",
            env_file=tmp_path / "serve.env",
            env_file_ok=True,
            env_file_message="ok (0600)",
            gateway_healthy=True,
            gateway_pid=999,
            gateway_port=8765,
            health={"status": "ok"},
        )
        monkeypatch.setattr(
            "zima.commands.service.get_service_status", lambda *a, **kw: fake_status
        )
        res = runner.invoke(app, ["service", "status", "--platform", "linux", "--json"])
        assert res.exit_code == 0, strip_ansi(res.stdout)
        payload = json.loads(res.stdout)
        assert payload["service_name"] == "zima-serve"
        assert payload["gateway_healthy"] is True
        assert payload["gateway_pid"] == 999

    def test_cli_refuses_legacy_zima_webhook_name(self):
        res = runner.invoke(
            app,
            ["service", "uninstall", "--platform", "linux", "--name", "zima-webhook.service"],
        )
        assert res.exit_code == 1
        assert "protected legacy service" in strip_ansi(res.stdout).lower()

    def test_host_service_migration_guide_exists_with_rollback(self):
        guide = REPO_ROOT / "docs" / "guides" / "host-service.md"
        assert guide.exists()
        text = guide.read_text(encoding="utf-8")
        for needle in (
            "zima-webhook.service",
            "zima-serve.service",
            "io.zima.serve.plist",
            "serve.env",
            "chmod 600",
            "zima pjob ps",
            "Rollback",
        ):
            assert needle in text
