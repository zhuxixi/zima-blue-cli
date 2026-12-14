"""Unit and end-to-end tests for zima.execution.agy_wrapper and agy PJob execution."""

from __future__ import annotations

import errno
import io
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from typer.testing import CliRunner

from tests.base import TestIsolator
from zima.cli import app
from zima.config.manager import ConfigManager
from zima.execution.agy_wrapper import (
    POSIX_MAX_PROMPT_BYTES,
    WINDOWS_MAX_PROMPT_BYTES,
    build_agy_argv,
    default_max_prompt_bytes,
    main,
    resolve_agy_binary,
    validate_prompt_payload,
)
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig


def _write_fake_agy(script_path: Path, body: str) -> Path:
    """Create an executable fake agy Python script for subprocess testing."""
    script_path.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return script_path


class TestAgyWrapperPureFunctions:
    """Pure unit tests for agy_wrapper helper functions."""

    def test_default_max_prompt_bytes_by_platform(self):
        assert default_max_prompt_bytes(platform_name="posix", env={}) == POSIX_MAX_PROMPT_BYTES
        assert default_max_prompt_bytes(platform_name="nt", env={}) == WINDOWS_MAX_PROMPT_BYTES

    def test_default_max_prompt_bytes_env_override(self):
        assert (
            default_max_prompt_bytes(
                platform_name="posix",
                env={"ZIMA_AGY_MAX_PROMPT_BYTES": "4096"},
            )
            == 4096
        )

    @pytest.mark.parametrize("raw", ["0", "-10", "not-a-number"])
    def test_default_max_prompt_bytes_invalid_override_raises(self, raw: str):
        with pytest.raises(ValueError, match="ZIMA_AGY_MAX_PROMPT_BYTES"):
            default_max_prompt_bytes(platform_name="posix", env={"ZIMA_AGY_MAX_PROMPT_BYTES": raw})

    def test_validate_prompt_payload_accepts_exact_boundary(self):
        payload = "a" * 64
        assert validate_prompt_payload(payload, max_bytes=64) == payload

    def test_validate_prompt_payload_counts_utf8_bytes(self):
        # Each Chinese char is 3 UTF-8 bytes; 4 chars = 12 bytes > 10 bytes limit
        with pytest.raises(ValueError, match="12 bytes.*10 bytes"):
            validate_prompt_payload("中文测试", max_bytes=10)

    @pytest.mark.parametrize("payload", ["", "   \n\t  "])
    def test_validate_prompt_payload_rejects_empty(self, payload: str):
        with pytest.raises(ValueError, match="empty prompt"):
            validate_prompt_payload(payload, max_bytes=1024)

    def test_validate_prompt_payload_rejects_non_positive_limit(self):
        with pytest.raises(ValueError, match="max_bytes"):
            validate_prompt_payload("hello", max_bytes=0)

    def test_validate_prompt_payload_rejects_nul_byte(self):
        with pytest.raises(ValueError, match="NUL byte"):
            validate_prompt_payload("hello\x00world", max_bytes=1024)

    def test_build_agy_argv_places_flags_before_dash_p(self):
        argv = build_agy_argv(
            "/usr/local/bin/agy",
            "review this diff",
            ["--mode", "plan", "--output-format", "text"],
        )
        assert argv == [
            "/usr/local/bin/agy",
            "--mode",
            "plan",
            "--output-format",
            "text",
            "-p",
            "review this diff",
        ]

    @pytest.mark.parametrize(
        "bad_args",
        [
            ["-p", "inline"],
            ["--print", "inline"],
            ["--prompt", "inline"],
            ["-p=inline"],
            ["--print=inline"],
            ["--prompt=inline"],
        ],
    )
    def test_build_agy_argv_rejects_duplicate_prompt_flags(self, bad_args: list[str]):
        with pytest.raises(ValueError, match="duplicate prompt flag"):
            build_agy_argv("agy", "stdin prompt", bad_args)

    def test_resolve_agy_binary_default_and_override(self):
        seen: list[str] = []

        def fake_which(name: str) -> str:
            seen.append(name)
            return f"/fake/bin/{name}"

        assert resolve_agy_binary(env={}, which_fn=fake_which) == "/fake/bin/agy"
        assert (
            resolve_agy_binary(env={"ZIMA_AGY_BIN": "/opt/custom/agy"}, which_fn=fake_which)
            == "/fake/bin//opt/custom/agy"
        )
        assert seen == ["agy", "/opt/custom/agy"]

    def test_resolve_agy_binary_missing_raises(self):
        with pytest.raises(FileNotFoundError, match="not found in PATH"):
            resolve_agy_binary(env={}, which_fn=lambda _: None)


class TestAgyWrapperMain:
    """Tests for agy_wrapper.main error handling and subprocess bridging."""

    def test_main_empty_stdin_exits_2(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"   \n"), encoding="utf-8"))
        rc = main(["--mode", "plan"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "empty prompt" in captured.err

    def test_main_invalid_utf8_exits_2(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys, "stdin", io.TextIOWrapper(io.BytesIO(b"\xff\xfe"), encoding="utf-8")
        )
        rc = main([])
        captured = capsys.readouterr()
        assert rc == 2
        assert "UTF-8" in captured.err

    def test_main_missing_binary_exits_127(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello"), encoding="utf-8"))
        monkeypatch.setenv("ZIMA_AGY_BIN", "definitely-nonexistent-agy-bin-xyz")
        rc = main(["--mode", "plan"])
        captured = capsys.readouterr()
        assert rc == 127
        assert "not found" in captured.err

    def test_main_oversized_prompt_exits_2(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x" * 100), encoding="utf-8")
        )
        monkeypatch.setenv("ZIMA_AGY_MAX_PROMPT_BYTES", "50")
        rc = main([])
        captured = capsys.readouterr()
        assert rc == 2
        assert "100 bytes" in captured.err
        assert "50 bytes" in captured.err

    def test_main_nul_byte_exits_2(self, monkeypatch, capsys):
        monkeypatch.setattr(
            sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello\x00world"), encoding="utf-8")
        )
        rc = main(["--mode", "plan"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "NUL byte" in captured.err

    def test_main_windows_winerror_206_exits_2(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello"), encoding="utf-8"))
        monkeypatch.setattr(
            "zima.execution.agy_wrapper.resolve_agy_binary",
            lambda *a, **kw: "C:\\bin\\agy.exe",
        )
        monkeypatch.setattr(os, "name", "nt")

        def raise_winerror_206(*_args, **_kwargs):
            exc = FileNotFoundError(errno.ENOENT, "The filename or extension is too long")
            exc.winerror = 206
            raise exc

        monkeypatch.setattr(subprocess, "run", raise_winerror_206)

        rc = main(["--mode", "plan"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "too long" in captured.err

    def test_main_catches_e2big_from_execvp(self, monkeypatch, capsys):
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"hello"), encoding="utf-8"))
        monkeypatch.setattr(
            "zima.execution.agy_wrapper.resolve_agy_binary",
            lambda *a, **kw: "/fake/agy",
        )

        def raise_e2big(*_args, **_kwargs):
            raise OSError(errno.E2BIG, "Argument list too long")

        if os.name == "nt":
            monkeypatch.setattr(subprocess, "run", raise_e2big)
        else:
            monkeypatch.setattr(os, "execvp", raise_e2big)

        rc = main(["--mode", "plan"])
        captured = capsys.readouterr()
        assert rc == 2
        assert "E2BIG" in captured.err

    @pytest.mark.skipif(os.name == "nt", reason="POSIX shebang executable script test")
    def test_subprocess_bridges_stdin_and_flags_to_fake_agy(self, tmp_path: Path):
        fake_agy = _write_fake_agy(
            tmp_path / "fake-agy",
            """import json, sys
print(json.dumps({"argv": sys.argv[1:]}))
print("diag-line", file=sys.stderr)
sys.exit(7)
""",
        )
        env = os.environ.copy()
        env["ZIMA_AGY_BIN"] = str(fake_agy)

        prompt_text = "--leading-dash prompt\nline 2 中文"
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "zima.execution.agy_wrapper",
                "--mode",
                "plan",
                "--output-format",
                "text",
            ],
            input=prompt_text,
            text=True,
            capture_output=True,
            env=env,
            check=False,
        )

        assert proc.returncode == 7
        assert "diag-line" in proc.stderr
        parsed = json.loads(proc.stdout.strip())
        assert parsed["argv"] == [
            "--mode",
            "plan",
            "--output-format",
            "text",
            "-p",
            prompt_text,
        ]


class TestAgyExecutorAndCliIntegration(TestIsolator):
    """End-to-end tests covering PJobExecutor + agy_wrapper + CLI commands."""

    @pytest.mark.skipif(os.name == "nt", reason="POSIX shebang executable script test")
    def test_executor_agy_end_to_end_review_verdict(self, tmp_path: Path, monkeypatch):
        """PJobExecutor pipes prompt to agy_wrapper and maps <zima-review> verdict."""
        captured_file = tmp_path / "captured.json"
        fake_agy = _write_fake_agy(
            tmp_path / "fake-agy",
            f"""import json, sys
from pathlib import Path
Path({str(captured_file)!r}).write_text(json.dumps({{"argv": sys.argv[1:]}}), encoding="utf-8")
print("Review complete.")
print("<zima-review>")
print("<verdict>needs_fix</verdict>")
print("<summary>Found a blocking bug</summary>")
print("</zima-review>")
sys.exit(0)
""",
        )
        monkeypatch.setenv("ZIMA_AGY_BIN", str(fake_agy))

        manager = ConfigManager()
        agent = AgentConfig.create(
            code="test-agy-cr",
            name="Test Agy CR",
            agent_type="agy",
            parameters={"model": "gemini-4-neon-high", "effort": "high"},
        )
        manager.save_config("agent", agent.metadata.code, agent.to_dict())

        workflow = WorkflowConfig.create(
            code="test-agy-wf",
            name="Test Agy Workflow",
            template="Review PR #42 in demo/repo",
        )
        manager.save_config("workflow", workflow.metadata.code, workflow.to_dict())

        pjob = PJobConfig.from_dict(
            {
                "apiVersion": "zima.io/v1",
                "kind": "PJob",
                "metadata": {"code": "test-agy-pjob", "name": "Test Agy PJob"},
                "spec": {
                    "agent": "test-agy-cr",
                    "workflow": "test-agy-wf",
                    "execution": {"workDir": str(tmp_path), "timeout": 60},
                    "actions": {
                        "postExec": [
                            {
                                "condition": "failure",
                                "type": "add_label",
                                "repo": "demo/repo",
                                "issue": "42",
                                "addLabels": ["zima:needs-fix"],
                            }
                        ]
                    },
                },
            }
        )
        manager.save_config("pjob", pjob.metadata.code, pjob.to_dict())

        executor = PJobExecutor()
        mock_actions_runner = MagicMock()
        mock_actions_runner.run.return_value = []
        executor._actions_runner = mock_actions_runner

        result = executor.execute("test-agy-pjob")

        assert result.status == ExecutionStatus.SUCCESS
        assert result.returncode == 0
        assert "<verdict>needs_fix</verdict>" in result.stdout

        # Verify fake agy received expected flags and stdin-bridged prompt
        recorded = json.loads(captured_file.read_text(encoding="utf-8"))
        argv = recorded["argv"]
        assert "--model" in argv and "gemini-4-neon-high" in argv
        assert "--effort" in argv and "high" in argv
        assert "--mode" in argv and argv[argv.index("--mode") + 1] == "plan"
        assert "--output-format" in argv and argv[argv.index("--output-format") + 1] == "text"
        assert "--agent" not in argv
        assert "--work-dir" not in argv
        assert "--session-dir" not in argv
        assert argv[-2] == "-p"
        assert argv[-1] == "Review PR #42 in demo/repo"

        # Verdict needs_fix mapped to effective returncode=1 for postExec
        mock_actions_runner.run.assert_called_once()
        call_kwargs = mock_actions_runner.run.call_args.kwargs
        assert call_kwargs["returncode"] == 1
        assert call_kwargs["has_review_signal"] is True

    def test_cli_agent_types_create_and_test_for_agy(self):
        """CLI supports agy in agent types, agent create, agent test, and env create."""
        runner = CliRunner()

        types_res = runner.invoke(app, ["agent", "types"])
        assert types_res.exit_code == 0
        assert "agy" in types_res.output

        create_res = runner.invoke(
            app,
            [
                "agent",
                "create",
                "--type",
                "agy",
                "--code",
                "cli-agy-agent",
                "--name",
                "CLI Agy Agent",
                "--model",
                "gemini-4-neon-high",
            ],
        )
        assert create_res.exit_code == 0, create_res.output

        test_res = runner.invoke(app, ["agent", "test", "cli-agy-agent"])
        assert test_res.exit_code == 0, test_res.output
        plain = re.sub(r"\x1b\[[0-9;]*m", "", test_res.output)
        collapsed = "".join(plain.split())
        assert "zima.execution.agy_wrapper" in collapsed
        assert "--modeplan" in collapsed
        assert "--modelgemini-4-neon-high" in collapsed

        env_res = runner.invoke(
            app,
            [
                "env",
                "create",
                "--code",
                "cli-agy-env",
                "--name",
                "CLI Agy Env",
                "--for-type",
                "agy",
            ],
        )
        assert env_res.exit_code == 0, env_res.output
