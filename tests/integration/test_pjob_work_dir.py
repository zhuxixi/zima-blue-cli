"""Integration regression tests for `zima pjob run --work-dir` (#293)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.execution.background_runner import run_pjob_in_background
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.agent import AgentConfig
from zima.models.base import Metadata
from zima.models.pjob import Overrides, PJobConfig, PJobSpec
from zima.models.workflow import WorkflowConfig

pytestmark = pytest.mark.integration
runner = CliRunner()


def _seed_pi_pjob_without_work_dir(
    manager: ConfigManager,
    *,
    pjob_code: str = "antcode-cr",
) -> None:
    """Seed a pi-type PJob with no execution.workDir or agent workDir (reproduces #293)."""
    agent = AgentConfig(
        metadata=Metadata(code=f"{pjob_code}-pi", name="PI Reviewer"),
        type="pi",
        parameters={"provider": "deepseek", "model": "deepseek-chat", "noSession": True},
    )
    workflow = WorkflowConfig(
        metadata=Metadata(code=f"{pjob_code}-wf", name="CR Workflow"),
        template="Review repository at current working directory.",
    )
    pjob = PJobConfig(
        metadata=Metadata(code=pjob_code, name="AntCode CR"),
        spec=PJobSpec(agent=f"{pjob_code}-pi", workflow=f"{pjob_code}-wf"),
    )
    manager.save_config("agent", f"{pjob_code}-pi", agent.to_dict())
    manager.save_config("workflow", f"{pjob_code}-wf", workflow.to_dict())
    manager.save_config("pjob", pjob_code, pjob.to_dict())


class TestPJobWorkDirOverride:
    def test_dry_run_forwards_work_dir_prints_abs_path_and_does_not_create_workspace(
        self, isolated_zima_home: Path, tmp_path: Path, monkeypatch
    ):
        manager = ConfigManager()
        _seed_pi_pjob_without_work_dir(manager)

        repo_dir = tmp_path / "sample-git-repo"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / "AGENTS.md").write_text("# Contract rules\n", encoding="utf-8")

        # Force xterm-256color like GitHub Actions CI so Rich ReprHighlighter would inject
        # ANSI escapes if highlight=False were missing (#293 CR round-1).
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR", raising=False)
        # Run from inside the repo just like the #293 repro
        monkeypatch.chdir(repo_dir)
        result = runner.invoke(
            app,
            ["pjob", "run", "antcode-cr", "--dry-run", "--work-dir", str(repo_dir)],
        )

        assert result.exit_code == 0, result.output
        assert f"Work Dir: {repo_dir.resolve()}" in result.output
        assert not (repo_dir / "workspace").exists()

    def test_background_cli_forwards_work_dir_in_overrides_and_prints_brackets_safely(
        self, isolated_zima_home: Path, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setenv("TERM", "xterm-256color")
        monkeypatch.delenv("NO_COLOR", raising=False)
        manager = ConfigManager()
        _seed_pi_pjob_without_work_dir(manager)

        # Include square brackets to confirm Rich markup does not swallow them
        repo_dir = tmp_path / "repo[293]"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / "AGENTS.md").write_text("# Bracket repo rules\n", encoding="utf-8")

        captured_cmds: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            captured_cmds.append(list(cmd))
            proc = MagicMock()
            proc.pid = 42424
            return proc

        with patch("subprocess.Popen", side_effect=fake_popen):
            result = runner.invoke(
                app,
                ["pjob", "run", "antcode-cr", "--work-dir", str(repo_dir)],
            )

        assert result.exit_code == 0, result.output
        resolved_str = str(repo_dir.resolve())
        assert f"Work Dir: {resolved_str}" in result.output
        assert not (repo_dir / "workspace").exists()

        assert len(captured_cmds) == 1
        cmd = captured_cmds[0]
        ov_idx = cmd.index("--overrides") + 1
        passed_overrides = json.loads(cmd[ov_idx])
        assert passed_overrides["workDir"] == resolved_str

    def test_real_subprocess_cwd_equals_git_repo_and_reads_agents_md(
        self, isolated_zima_home: Path, tmp_path: Path, monkeypatch, capsys
    ):
        """Regression for #293: subprocess cwd is <repo> itself so $(pwd)/AGENTS.md is readable."""
        manager = ConfigManager()
        _seed_pi_pjob_without_work_dir(manager)

        repo_dir = tmp_path / "real-repo"
        (repo_dir / ".git").mkdir(parents=True)
        (repo_dir / "AGENTS.md").write_text("CONTRACT_SENTINEL_293\n", encoding="utf-8")

        # Launch from a DIFFERENT directory to prove --work-dir controls cwd (not caller cwd)
        caller_dir = tmp_path / "elsewhere"
        caller_dir.mkdir()
        monkeypatch.chdir(caller_dir)

        # Replace agent CLI command with a real Python one-liner that prints cwd and reads AGENTS.md
        probe_script = (
            "import os, pathlib; "
            "cwd = pathlib.Path.cwd().resolve(); "
            "agents = (cwd / 'AGENTS.md').read_text(encoding='utf-8').strip(); "
            "print(f'CWD={cwd}'); "
            "print(f'AGENTS={agents}')"
        )
        with patch(
            "zima.models.config_bundle.ConfigBundle.build_command",
            return_value=[sys.executable, "-c", probe_script],
        ):
            overrides = Overrides(work_dir=str(repo_dir.resolve()))
            rc = run_pjob_in_background(
                pjob_code="antcode-cr",
                execution_id="exec293a",
                overrides_json=json.dumps(overrides.to_dict()),
            )

        captured = capsys.readouterr()
        assert rc == 0
        assert f"[pjob] Work Dir: {repo_dir.resolve()}" in captured.out
        assert f"CWD={repo_dir.resolve()}" in captured.out
        assert "AGENTS=CONTRACT_SENTINEL_293" in captured.out
        assert not (repo_dir / "workspace").exists()
        assert not (caller_dir / "workspace").exists()

        # Also verify direct PJobExecutor.execute() sets ExecutionResult.work_dir accurately
        executor = PJobExecutor()
        with patch(
            "zima.models.config_bundle.ConfigBundle.build_command",
            return_value=[sys.executable, "-c", probe_script],
        ):
            res = executor.execute(
                pjob_code="antcode-cr",
                overrides=Overrides(work_dir=str(repo_dir)),
                dry_run=False,
            )
        assert res.status == ExecutionStatus.SUCCESS
        assert res.work_dir == str(repo_dir.resolve())
        assert f"CWD={repo_dir.resolve()}" in res.stdout
        assert "AGENTS=CONTRACT_SENTINEL_293" in res.stdout

    def test_invalid_work_dir_errors_and_dry_run_does_not_mkdir_missing_dir(
        self, isolated_zima_home: Path, tmp_path: Path
    ):
        manager = ConfigManager()
        _seed_pi_pjob_without_work_dir(manager)

        # Empty/whitespace --work-dir fails fast
        empty_res = runner.invoke(app, ["pjob", "run", "antcode-cr", "--work-dir", "   "])
        assert empty_res.exit_code == 1
        assert "Invalid --work-dir" in empty_res.output

        # File path instead of directory fails fast
        plain_file = tmp_path / "not-a-dir.txt"
        plain_file.write_text("hi", encoding="utf-8")
        file_res = runner.invoke(app, ["pjob", "run", "antcode-cr", "--work-dir", str(plain_file)])
        assert file_res.exit_code == 1
        assert "is a file, not a directory" in file_res.output

        # --dry-run with a non-existent --work-dir prints resolved path without creating it
        missing_dir = tmp_path / "should-not-be-created"
        dry_res = runner.invoke(
            app,
            ["pjob", "run", "antcode-cr", "--dry-run", "--work-dir", str(missing_dir)],
        )
        assert dry_res.exit_code == 0, dry_res.output
        assert f"Work Dir: {missing_dir.resolve()}" in dry_res.output
        assert not missing_dir.exists()
