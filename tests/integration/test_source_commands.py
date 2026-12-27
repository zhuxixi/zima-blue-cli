"""Integration tests for `zima source` CLI commands and `zima serve --poll-source` (#350)."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.models.source import SourceConfig
from zima.sources.cursor_store import SourceCursorStore


class TestSourceCliCommands:
    def test_list_is_strictly_readonly_on_empty_home(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "empty-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        runner = CliRunner()

        res = runner.invoke(app, ["source", "list", "--json"])
        assert res.exit_code == 0, res.output
        data = json.loads(res.stdout)
        assert "github" in data["push_sources"]
        assert "file-jsonl" in data["pull_plugins"]
        assert data["configured_pull_sources"] == []
        # Strictly zero side effects
        assert not get_events_db_path(zima_home).exists()
        assert not (zima_home / "configs" / "sources").exists()

    def test_validate_show_dry_run_live_poll_and_reset_cursor(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "cli-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        feed = tmp_path / "feed.jsonl"
        feed.write_text(
            json.dumps(
                {
                    "event_type": "ticket.created",
                    "thread_key": "local-feed:T-1",
                    "actor": "alice",
                    "idempotency_key": "local-feed:T-1",
                    "payload": {"title": "Disk alert"},
                }
            )
            + "\n",
            encoding="utf-8",
        )

        mgr = ConfigManager(zima_home / "configs")
        src = SourceConfig.create(
            code="local-feed",
            name="Local Feed",
            driver="plugin",
            plugin="file-jsonl",
            config={"path": str(feed)},
        )
        mgr.save_config("source", "local-feed", src.to_dict())

        runner = CliRunner()

        # validate passes
        val_res = runner.invoke(app, ["source", "validate"])
        assert val_res.exit_code == 0, val_res.output
        assert "1 Pull source(s) valid" in val_res.output

        # show --json works without creating events.db
        show_res = runner.invoke(app, ["source", "show", "local-feed", "--json"])
        assert show_res.exit_code == 0, show_res.output
        show_data = json.loads(show_res.stdout)
        assert show_data["source"]["metadata"]["code"] == "local-feed"
        assert show_data["cursor"] is None
        assert not get_events_db_path(zima_home).exists()

        # poll --dry-run fetches event but does NOT create events.db or advance cursor
        dry_res = runner.invoke(app, ["source", "poll", "local-feed", "--dry-run", "--json"])
        assert dry_res.exit_code == 0, dry_res.output
        dry_data = json.loads(dry_res.stdout)
        assert dry_data["ok"] is True
        assert dry_data["dry_run"] is True
        assert dry_data["events_fetched"] == 1
        assert dry_data["events_recorded"] == 0
        assert not get_events_db_path(zima_home).exists()

        # live poll records into EventLedger and advances cursor
        live_res = runner.invoke(app, ["source", "poll", "local-feed"])
        assert live_res.exit_code == 0, live_res.output
        assert "[LIVE]" in live_res.output
        assert "recorded=1" in live_res.output

        db_path = get_events_db_path(zima_home)
        assert EventLedger(db_path=db_path, read_only=True).count(source="local-feed") == 1
        rec = SourceCursorStore(db_path=db_path, read_only=True).get("local-feed")
        assert rec is not None and rec.cursor is not None and rec.cursor.startswith("offset:")

        # reset-cursor clears cursor to None
        reset_res = runner.invoke(app, ["source", "reset-cursor", "local-feed"])
        assert reset_res.exit_code == 0, reset_res.output
        rec_after = SourceCursorStore(db_path=db_path, read_only=True).get("local-feed")
        assert rec_after is not None and rec_after.cursor is None

        # set explicit cursor via --cursor
        set_res = runner.invoke(
            app, ["source", "reset-cursor", "local-feed", "--cursor", "offset:0"]
        )
        assert set_res.exit_code == 0, set_res.output
        rec_set = SourceCursorStore(db_path=db_path, read_only=True).get("local-feed")
        assert rec_set is not None and rec_set.cursor == "offset:0"

    def test_validate_rejects_unknown_plugin_and_serve_rejects_missing_poll_source(
        self, tmp_path, monkeypatch
    ):
        zima_home = tmp_path / "bad-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        mgr = ConfigManager(zima_home / "configs")
        bad_src = SourceConfig.create(
            code="missing-plugin-src",
            name="Missing Plugin",
            driver="plugin",
            plugin="no-such-plugin",
        )
        mgr.save_config("source", "missing-plugin-src", bad_src.to_dict())

        runner = CliRunner()
        res = runner.invoke(app, ["source", "validate", "missing-plugin-src"])
        assert res.exit_code == 1
        assert "no-such-plugin" in res.output

        serve_res = runner.invoke(app, ["serve", "--foreground", "--poll-source", "does-not-exist"])
        assert serve_res.exit_code == 1
        assert "Source 'does-not-exist' not found" in serve_res.output
