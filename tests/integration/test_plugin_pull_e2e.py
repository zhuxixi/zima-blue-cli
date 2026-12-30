"""Integration tests for installed Pull plugins + multi-instance PollingManager (A6)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.models.source import SourceConfig
from zima.plugins.installer import install_plugin
from zima.plugins.scaffold import init_plugin_repo
from zima.serve.poller import PollingManager, instantiate_polling_source
from zima.serve.runtime import GatewayConfig, validate_gateway_config
from zima.sources.cursor_store import SourceCursorStore
from zima.sources.exceptions import SourceProtocolError


def _make_git_plugin(tmp_path: Path, code: str, plugin_type: str, extra_manifest: str = "") -> Path:
    repo = tmp_path / f"repo-{code}"
    init_plugin_repo(code, plugin_type=plugin_type, target_dir=repo, init_git=True)
    if extra_manifest:
        mp = repo / "zima-plugin.yaml"
        mp.write_text(mp.read_text(encoding="utf-8") + extra_manifest, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )
    return repo


class TestInstalledPullPluginsE2E:
    @pytest.mark.parametrize("plugin_type", ["pull-python", "pull-cli"])
    def test_pull_plugin_multi_instance_dry_run_and_live_poll(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        plugin_type: str,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "must-never-leak")
        monkeypatch.setenv("HOST_SECRET_UNDECLARED", "must-never-leak-2")

        repo = _make_git_plugin(tmp_path, "jira-poller", plugin_type)
        install_plugin(str(repo))

        # Multi-instance: SourceConfig.metadata.code ('jira-team-a') != spec.plugin ('jira-poller')!
        sources_dir = zima_home / "configs" / "sources"
        sources_dir.mkdir(parents=True)
        src_cfg = SourceConfig.create(
            code="jira-team-a",
            name="Jira Team A",
            driver="plugin",
            plugin="jira-poller",
            config={"sample_id": "TEAMA-42"},
        )
        ConfigManager(config_dir=zima_home / "configs").save_config(
            "source", "jira-team-a", src_cfg.to_dict()
        )

        # Both `zima source validate` and `validate_gateway_config` accept the installed plugin!
        runner = CliRunner()
        res_val = runner.invoke(app, ["source", "validate", "jira-team-a"])
        assert res_val.exit_code == 0, res_val.output

        gw_errors = validate_gateway_config(
            GatewayConfig(poll_sources=["jira-team-a"], allow_no_secret=True)
        )
        assert gw_errors == []

        # Dry-run writes neither events.db nor cursors
        res_dry = runner.invoke(app, ["source", "poll", "jira-team-a", "--dry-run"])
        assert res_dry.exit_code == 0, res_dry.output
        assert "fetched=1" in res_dry.output
        assert not get_events_db_path(zima_home).exists()

        # Live poll records normalized event under source_name='jira-team-a' and advances cursor
        mgr = PollingManager([src_cfg], db_path=get_events_db_path(zima_home))
        run_res = mgr.poll_once(src_cfg, dry_run=False)
        assert run_res.ok is True, run_res.error
        assert run_res.events_fetched == 1
        assert run_res.events_recorded == 1
        assert run_res.next_cursor == "TEAMA-42"

        ledger = EventLedger(db_path=get_events_db_path(zima_home), read_only=True)
        events = ledger.list_events(source="jira-team-a")
        assert len(events) == 1
        assert events[0].thread_key == "jira-team-a:TEAMA-42"

        cursors = SourceCursorStore(db_path=get_events_db_path(zima_home), read_only=True)
        rec = cursors.get("jira-team-a")
        assert rec is not None
        assert rec.cursor == "TEAMA-42"

        # Second poll with cursor set fetches 0 new events
        run_res2 = mgr.poll_once(src_cfg, dry_run=False)
        assert run_res2.ok is True
        assert run_res2.events_fetched == 0

    def test_pull_plugin_missing_required_env_does_not_advance_cursor(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        monkeypatch.delenv("CORP_JIRA_TOKEN", raising=False)

        repo = _make_git_plugin(
            tmp_path,
            "jira-auth",
            "pull-python",
            extra_manifest="  requiredEnv:\n    - CORP_JIRA_TOKEN\n",
        )
        install_plugin(str(repo))

        src_cfg = SourceConfig.create(
            code="jira-auth", name="Jira Auth", driver="plugin", plugin="jira-auth"
        )
        mgr = PollingManager([src_cfg], db_path=get_events_db_path(zima_home))
        res = mgr.poll_once(src_cfg, dry_run=False)
        assert res.ok is False
        assert "CORP_JIRA_TOKEN" in res.error

        cursors = SourceCursorStore(db_path=get_events_db_path(zima_home), read_only=True)
        rec = cursors.get("jira-auth")
        assert rec is not None
        assert rec.cursor is None
        assert rec.consecutive_errors == 1

    def test_rejects_push_plugin_in_pull_source_and_rejects_cwd_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))

        push_repo = _make_git_plugin(tmp_path, "feishu-push", "push-python")
        install_plugin(str(push_repo))

        pull_repo = _make_git_plugin(tmp_path, "jira-pull", "pull-python")
        install_plugin(str(pull_repo))

        bad_push_ref = SourceConfig.create(
            code="bad-src", name="Bad", driver="plugin", plugin="feishu-push"
        )
        with pytest.raises(SourceProtocolError, match="cannot be used as a Pull polling source"):
            instantiate_polling_source(bad_push_ref)

        bad_cwd_ref = SourceConfig.create(
            code="bad-cwd", name="Bad Cwd", driver="plugin", plugin="jira-pull", cwd="/tmp"
        )
        with pytest.raises(SourceProtocolError, match="spec.cwd cannot be set"):
            instantiate_polling_source(bad_cwd_ref)

    def test_pull_plugin_honors_manifest_timeout_and_max_output_defaults_with_source_override(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))

        repo = tmp_path / "repo-slow-poller"
        init_plugin_repo("slow-poller", plugin_type="pull-python", target_dir=repo, init_git=True)
        mp = repo / "zima-plugin.yaml"
        mp.write_text(
            mp.read_text(encoding="utf-8")
            .replace("timeoutSeconds: 30", "timeoutSeconds: 120")
            .replace("maxOutputBytes: 4194304", "maxOutputBytes: 8388608"),
            encoding="utf-8",
        )
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        install_plugin(str(repo))

        # SourceConfig omits timeoutSeconds/maxOutputBytes -> inherits manifest defaults!
        cfg_default = SourceConfig.from_dict(
            {
                "apiVersion": "zima.io/v1",
                "kind": "Source",
                "metadata": {"code": "slow-src", "name": "Slow Source"},
                "spec": {"driver": "plugin", "plugin": "slow-poller"},
            }
        )
        assert cfg_default.validate() == []
        poller_default = instantiate_polling_source(cfg_default)
        assert poller_default._timeout_seconds == 120.0
        assert poller_default._max_output_bytes == 8_388_608

        # Explicit SourceConfig overrides take precedence over manifest defaults!
        cfg_override = SourceConfig.create(
            code="slow-src-override",
            name="Slow Source Override",
            driver="plugin",
            plugin="slow-poller",
            timeout_seconds=45.0,
            max_output_bytes=2_097_152,
        )
        assert cfg_override.validate() == []
        poller_override = instantiate_polling_source(cfg_override)
        assert poller_override._timeout_seconds == 45.0
        assert poller_override._max_output_bytes == 2_097_152
