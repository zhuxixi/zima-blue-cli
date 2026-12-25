"""CLI integration tests for `zima events list` and `zima events show` (#315)."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from tests.conftest import strip_ansi
from zima.cli import app
from zima.events import EventEnvelope, EventLedger

runner = CliRunner()


class TestEventsCliCommands:
    def test_list_on_empty_zima_home_returns_empty_and_does_not_fail(self, isolated_zima_home):
        res_json = runner.invoke(app, ["events", "list", "--json"])
        assert res_json.exit_code == 0, strip_ansi(res_json.stdout)
        assert json.loads(res_json.stdout) == []

        res_text = runner.invoke(app, ["events", "list"])
        assert res_text.exit_code == 0
        assert "No events recorded" in strip_ansi(res_text.stdout)

    def test_list_and_show_with_filters_and_json(self, isolated_zima_home):
        ledger = EventLedger()
        ev1 = EventEnvelope.create(
            event_id="evt_gh_1",
            source="github",
            event_type="pr.review_requested",
            thread_key="github:pr:zhuxixi/zima-blue-cli#315",
            actor="zhuxixi",
            idempotency_key="gh:1",
            occurred_at="2026-12-25T10:00:00Z",
            received_at="2026-12-25T10:00:05Z",
            payload={"repo": "zhuxixi/zima-blue-cli", "pr_number": 315},
            raw_payload={"raw_tag": "gh-raw"},
        )
        ev2 = EventEnvelope.create(
            event_id="evt_fs_2",
            source="feishu",
            event_type="message.created",
            thread_key="feishu:thread:oc_1:om_2",
            actor="ou_alice",
            idempotency_key="fs:2",
            occurred_at="2026-12-25T11:00:00Z",
            received_at="2026-12-25T11:00:05Z",
            payload={"text": "hello zima"},
            raw_payload={"raw_tag": "feishu-raw"},
        )
        ledger.record(ev1)
        ledger.record(ev2)

        # List all as JSON (newest first, omits raw_payload)
        res_all = runner.invoke(app, ["events", "list", "--json"])
        assert res_all.exit_code == 0, strip_ansi(res_all.stdout)
        items = json.loads(res_all.stdout)
        assert [item["event_id"] for item in items] == ["evt_fs_2", "evt_gh_1"]
        assert "raw_payload" not in items[0]

        # Filter by --source and --thread and --limit
        res_gh = runner.invoke(
            app,
            [
                "events",
                "list",
                "--source",
                "github",
                "--thread",
                "github:pr:zhuxixi/zima-blue-cli#315",
                "--limit",
                "5",
                "--json",
            ],
        )
        assert res_gh.exit_code == 0
        gh_items = json.loads(res_gh.stdout)
        assert len(gh_items) == 1
        assert gh_items[0]["event_id"] == "evt_gh_1"

        # Table mode renders cleanly
        res_table = runner.invoke(app, ["events", "list"])
        assert res_table.exit_code == 0
        out_table = strip_ansi(res_table.stdout)
        assert "evt_gh_1" in out_table
        assert "evt_fs_2" in out_table

        # Show single event --json includes raw_payload
        res_show_json = runner.invoke(app, ["events", "show", "evt_fs_2", "--json"])
        assert res_show_json.exit_code == 0, strip_ansi(res_show_json.stdout)
        shown = json.loads(res_show_json.stdout)
        assert shown["event_id"] == "evt_fs_2"
        assert shown["payload"] == {"text": "hello zima"}
        assert shown["raw_payload"] == {"raw_tag": "feishu-raw"}

        # Show human-readable with --raw
        res_show_raw = runner.invoke(app, ["events", "show", "evt_gh_1", "--raw"])
        assert res_show_raw.exit_code == 0
        out_raw = strip_ansi(res_show_raw.stdout)
        assert "evt_gh_1" in out_raw
        assert "gh-raw" in out_raw

        # Unknown event returns exit code 1
        res_missing = runner.invoke(app, ["events", "show", "evt_does_not_exist"])
        assert res_missing.exit_code == 1
        assert "not found" in strip_ansi(res_missing.stdout).lower()

        # Invalid --limit fails closed
        res_bad_limit = runner.invoke(app, ["events", "list", "--limit", "0"])
        assert res_bad_limit.exit_code == 1
