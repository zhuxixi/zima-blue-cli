"""Unit tests for zima.plugins.runner (A3: env allowlist & bounded subprocess safety)."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from zima.plugins.runner import build_isolated_plugin_env, run_bounded_subprocess


class TestBuildIsolatedPluginEnv:
    def test_strips_host_secrets_and_allows_declared_vars(self, tmp_path: Path) -> None:
        base = {
            "PATH": "/usr/bin:/bin",
            "HOME": "/home/tester",
            "ZIMA_WEBHOOK_SECRET": "top-secret-gw",
            "ZIMA_THREAD_KEY": "github:pr:a/b#1",
            "OPENAI_API_KEY": "sk-host-secret",
            "JIRA_API_TOKEN": "jira-token-123",
            "JIRA_BASE_URL": "https://jira.internal",
        }
        venv = tmp_path / ".venv"
        env, missing = build_isolated_plugin_env(
            base,
            required_env=("JIRA_API_TOKEN",),
            optional_env=("JIRA_BASE_URL", "UNSET_OPT"),
            extra_env={"ZIMA_POLL_SOURCE": "jira-ops"},
            venv_dir=venv,
            platform="linux",
        )
        assert missing == []
        assert env["JIRA_API_TOKEN"] == "jira-token-123"
        assert env["JIRA_BASE_URL"] == "https://jira.internal"
        assert env["ZIMA_POLL_SOURCE"] == "jira-ops"
        assert env["VIRTUAL_ENV"] == str(venv)
        assert env["PATH"].startswith(str(venv / "bin") + ":")
        assert env["PYTHONUTF8"] == "1"
        assert env["PYTHONIOENCODING"] == "utf-8"
        assert "ZIMA_WEBHOOK_SECRET" not in env
        assert "ZIMA_THREAD_KEY" not in env
        assert "OPENAI_API_KEY" not in env

    def test_reports_missing_required_and_preserves_windows_baseline(self, tmp_path: Path) -> None:
        base = {
            "Path": r"C:\Windows\System32",
            "SYSTEMROOT": r"C:\Windows",
            "COMSPEC": r"C:\Windows\System32\cmd.exe",
            "USERPROFILE": r"C:\Users\dev",
            "SECRET_OTHER": "nope",
        }
        venv = tmp_path / ".venv"
        env, missing = build_isolated_plugin_env(
            base,
            required_env=("REQUIRED_MISSING",),
            venv_dir=venv,
            platform="win32",
        )
        assert missing == ["REQUIRED_MISSING"]
        assert env["SYSTEMROOT"] == r"C:\Windows"
        assert env["COMSPEC"] == r"C:\Windows\System32\cmd.exe"
        assert env["Path"].startswith(str(venv / "Scripts") + ";")
        assert "SECRET_OTHER" not in env


class TestRunBoundedSubprocess:
    def test_timeout_kills_process_tree(self) -> None:
        res = run_bounded_subprocess(
            [sys.executable, "-c", "import time; time.sleep(10)"],
            stdin_bytes=b"",
            env=os.environ,
            timeout_seconds=0.3,
            terminate_grace_seconds=0.2,
        )
        assert res.timed_out is True

    def test_stdout_overflow_aborts_child(self) -> None:
        res = run_bounded_subprocess(
            [sys.executable, "-c", "import sys; sys.stdout.write('x' * 50000); sys.stdout.flush()"],
            stdin_bytes=b"",
            env=os.environ,
            timeout_seconds=5.0,
            max_output_bytes=2048,
            terminate_grace_seconds=0.2,
        )
        assert res.stdout_overflow is True

    def test_stderr_is_redacted_on_nonzero_exit(self) -> None:
        res = run_bounded_subprocess(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('boom token=ghp_1234567890123456789012345'); sys.exit(2)",
            ],
            stdin_bytes=b"",
            env=os.environ,
            timeout_seconds=5.0,
        )
        assert res.returncode == 2
        assert "[REDACTED]" in res.stderr_redacted
        assert "ghp_1234567890" not in res.stderr_redacted

    def test_lingering_descendant_holding_pipes_is_terminated(self) -> None:
        code = (
            "import subprocess, sys; "
            "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)']); "
            "sys.exit(0)"
        )
        res = run_bounded_subprocess(
            [sys.executable, "-c", code],
            stdin_bytes=b"",
            env=os.environ,
            timeout_seconds=5.0,
            terminate_grace_seconds=0.3,
        )
        assert res.pipes_lingered is True
