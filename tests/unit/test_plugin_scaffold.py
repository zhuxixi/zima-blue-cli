"""Unit & smoke tests for zima.plugins.scaffold (A4: 4 scaffold types + contract validation)."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.plugins.installer import validate_plugin_target
from zima.plugins.push_protocol import parse_cli_push_output
from zima.plugins.scaffold import (
    VALID_SCAFFOLD_TYPES,
    PluginScaffoldError,
    init_plugin_repo,
)
from zima.sources.polling import parse_cli_poll_output


class TestPluginScaffold:
    @pytest.mark.parametrize("plugin_type", sorted(VALID_SCAFFOLD_TYPES))
    def test_all_four_types_validate_and_pass_contract_check(
        self,
        tmp_path: Path,
        plugin_type: str,
    ) -> None:
        code = f"demo-{plugin_type}"
        target = tmp_path / f"repo-{plugin_type}"
        result = init_plugin_repo(code, plugin_type=plugin_type, target_dir=target, init_git=True)

        assert result.code == code
        assert result.git_initialized is True
        assert (target / ".git").is_dir()
        assert (target / "zima-plugin.yaml").is_file()

        report = validate_plugin_target(str(target))
        assert report.valid is True, f"validation errors: {report.errors}"

        # Run generated plugin script and validate both wire protocol and zima events validate-contract!
        script = target / "src" / "plugin.py"
        if plugin_type.startswith("pull-"):
            stdin_payload = json.dumps(
                {
                    "protocol_version": 1,
                    "source": code,
                    "cursor": None,
                    "config": {"sample_id": "OPS-1"},
                    "max_events": 10,
                }
            ).encode("utf-8")
            proc = subprocess.run(
                [sys.executable, str(script)],
                input=stdin_payload,
                capture_output=True,
                check=True,
            )
            batch = parse_cli_poll_output(
                proc.stdout, source_name=code, previous_cursor=None, max_events=10
            )
            assert len(batch.events) == 1
            assert batch.next_cursor == "OPS-1"
            raw_for_contract = proc.stdout.decode("utf-8")
        else:
            body = json.dumps({"id": "INC-9", "actor": "alice", "title": "Alert"}).encode("utf-8")
            stdin_payload = json.dumps(
                {
                    "protocol_version": 1,
                    "source": code,
                    "headers": {"content-type": "application/json"},
                    "raw_body_base64": base64.b64encode(body).decode("ascii"),
                    "config": {},
                }
            ).encode("utf-8")
            proc = subprocess.run(
                [sys.executable, str(script)],
                input=stdin_payload,
                capture_output=True,
                check=True,
            )
            push_res = parse_cli_push_output(proc.stdout, source_name=code)
            assert push_res.outcome == "event"
            assert push_res.envelope is not None
            raw_for_contract = proc.stdout.decode("utf-8")

        runner = CliRunner()
        cli_res = runner.invoke(
            app, ["events", "validate-contract", "-", "--project"], input=raw_for_contract
        )
        assert cli_res.exit_code == 0, f"validate-contract failed: {cli_res.output}"

        # Generated smoke test file also passes directly.
        smoke = subprocess.run(
            [sys.executable, str(target / "tests" / "test_contract.py")],
            capture_output=True,
            text=True,
            check=False,
        )
        assert smoke.returncode == 0, f"smoke test failed: {smoke.stderr}"

    def test_refuses_non_empty_target_directory(self, tmp_path: Path) -> None:
        (tmp_path / "existing.txt").write_text("keep", encoding="utf-8")
        with pytest.raises(PluginScaffoldError, match="not empty"):
            init_plugin_repo("demo-plug", plugin_type="pull-python", target_dir=tmp_path)

    def test_rejects_reserved_or_invalid_name_and_type(self, tmp_path: Path) -> None:
        with pytest.raises(PluginScaffoldError, match="reserved"):
            init_plugin_repo("github", plugin_type="pull-python", target_dir=tmp_path / "g")
        with pytest.raises(PluginScaffoldError, match="Unsupported plugin type"):
            init_plugin_repo("demo-plug", plugin_type="unknown", target_dir=tmp_path / "u")

    def test_escapes_quotes_and_newlines_in_description(self, tmp_path: Path) -> None:
        target = tmp_path / "escaped-desc"
        init_plugin_repo(
            "desc-plug",
            plugin_type="pull-python",
            target_dir=target,
            description='Quotes "here" and \\ slash\nsecond line',
            init_git=False,
        )
        rep = validate_plugin_target(str(target))
        assert rep.valid is True, rep.errors
        assert rep.manifest is not None
        assert '"here"' in rep.manifest.description
