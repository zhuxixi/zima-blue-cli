"""Integration tests for offline `zima events validate-contract` and `zima ticket show` (#351)."""

from __future__ import annotations

import json

from typer.testing import CliRunner

from zima.cli import app
from zima.events.ledger import get_events_db_path
from zima.events.semantic import SEMANTIC_SCHEMA_VERSION
from zima.tickets.store import TicketStore


class TestEventsValidateContractCli:
    def test_schema_export_and_offline_validation_zero_db_side_effects(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "offline-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        runner = CliRunner()

        schema_res = runner.invoke(app, ["events", "validate-contract", "--schema"])
        assert schema_res.exit_code == 0, schema_res.output
        schema = json.loads(schema_res.stdout)
        assert schema["$schema"] == "https://json-schema.org/draft/2020-12/schema"
        assert not get_events_db_path(zima_home).exists()

        # JSONL stream mixing CLI Pull event frame + cursor frame + plain envelope
        sample_file = tmp_path / "plugin-output.jsonl"
        sample_file.write_text(
            "\n".join(
                [
                    json.dumps(
                        {
                            "type": "event",
                            "event": {
                                "source": "jira-ops",
                                "event_type": "issue.updated",
                                "thread_key": "jira:OPS-12",
                                "actor": "alice",
                                "idempotency_key": "jira-ops:12:1",
                                "occurred_at": "2026-12-27T10:00:00Z",
                                "payload": {
                                    "semantic": {
                                        "schema": SEMANTIC_SCHEMA_VERSION,
                                        "title": "Memory leak in worker",
                                        "summary": "RSS doubled; api_key=secret12345678",
                                        "status": "open",
                                        "priority": "high",
                                        "url": "https://jira.example/browse/OPS-12",
                                        "correlation_keys": ["jira:OPS-12"],
                                    }
                                },
                            },
                        }
                    ),
                    json.dumps({"type": "cursor", "cursor": "cur-12", "has_more": False}),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

        res = runner.invoke(app, ["events", "validate-contract", str(sample_file), "--project"])
        assert res.exit_code == 0, res.output
        assert "VALID [#1]" in res.output
        assert "Memory leak in worker" in res.output
        assert "secret12345678" not in res.output
        assert "[REDACTED]" in res.output
        assert "Contract validation passed: 1 event(s) valid" in res.output
        # Strictly offline: events.db must NOT be created
        assert not get_events_db_path(zima_home).exists()

        # Also works via stdin '-' with --json
        stdin_res = runner.invoke(
            app,
            ["events", "validate-contract", "-", "--json"],
            input=sample_file.read_text(encoding="utf-8"),
        )
        assert stdin_res.exit_code == 0, stdin_res.output
        report = json.loads(stdin_res.stdout)
        assert report["valid"] is True
        assert report["checked"] == 1
        assert report["results"][0]["has_semantic_fields"] is True

    def test_invalid_contract_sample_fails_with_clear_diagnostics(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "bad-contract-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        bad_file = tmp_path / "bad.json"
        bad_file.write_text(
            json.dumps(
                {
                    "source": "jira-ops",
                    "event_type": "issue.created",
                    "thread_key": "jira:OPS-9",
                    "actor": "alice",
                    "idempotency_key": "jira-ops:9",
                    "occurred_at": "2026-12-27T10:00:00Z",
                    "payload": {
                        "semantic": {
                            "url": "javascript:alert(1)",
                            "correlation_keys": ["no_namespace"],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        runner = CliRunner()
        res = runner.invoke(app, ["events", "validate-contract", str(bad_file)])
        assert res.exit_code == 1
        assert "INVALID [#1]" in res.output
        assert "http://" in res.output
        assert "correlation_keys" in res.output

    def test_ticket_show_displays_correlation_keys(self, tmp_path, monkeypatch):
        zima_home = tmp_path / "ticket-cli-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        store = TicketStore(db_path=get_events_db_path(zima_home))
        t = store.create_ticket("Unified work item", ticket_id="tkt_corr_cli")
        store.add_correlation_keys(t.ticket_id, ["jira:OPS-7", "issue:owner/repo#7"])

        runner = CliRunner()
        res = runner.invoke(app, ["ticket", "show", t.ticket_id])
        assert res.exit_code == 0, res.output
        assert "Correlations: issue:owner/repo#7, jira:OPS-7" in res.output

        json_res = runner.invoke(app, ["ticket", "show", t.ticket_id, "--json"])
        assert json_res.exit_code == 0, json_res.output
        data = json.loads(json_res.stdout)
        assert data["correlation_keys"] == ["issue:owner/repo#7", "jira:OPS-7"]
