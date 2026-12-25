"""Integration tests for Thread projection injection and `zima events thread` CLI (#320)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.agent import AgentConfig
from zima.models.base import Metadata
from zima.models.pjob import Overrides, PJobConfig, PJobSpec
from zima.models.workflow import WorkflowConfig

runner = CliRunner()


def _seed_pjob(manager: ConfigManager, pjob_code: str = "proj-pjob") -> None:
    agent = AgentConfig(
        metadata=Metadata(code="proj-agent", name="Projection Agent"),
        type="kimi",
        parameters={"workDir": "."},
    )
    wf = WorkflowConfig(
        metadata=Metadata(code="proj-wf", name="Projection Workflow"),
        template=(
            "Thread={{ thread_key }}\n"
            "MD={{ thread_context_file }}\n"
            "JSON={{ thread_context_json_file }}\n"
            "Trigger={{ trigger_event_id }}\n"
        ),
    )
    pjob = PJobConfig(
        metadata=Metadata(code=pjob_code, name="Projection PJob"),
        spec=PJobSpec(agent="proj-agent", workflow="proj-wf"),
    )
    manager.save_config("agent", "proj-agent", agent.to_dict())
    manager.save_config("workflow", "proj-wf", wf.to_dict())
    manager.save_config("pjob", pjob_code, pjob.to_dict())


def _seed_events(thread_key: str) -> None:
    ledger = EventLedger(db_path=get_events_db_path())
    ledger.record(
        EventEnvelope(
            event_id="evt-001",
            source="github",
            event_type="pr.opened",
            thread_key=thread_key,
            actor="alice",
            idempotency_key="idem-001",
            occurred_at="2026-12-25T10:00:00.000000Z",
            received_at="2026-12-25T10:00:01.000000Z",
            payload={"title": "Initial PR", "api_key": "secret-should-redact"},
            raw_payload={"raw": 1},
        )
    )
    ledger.record(
        EventEnvelope(
            event_id="evt-002",
            source="github",
            event_type="pr.review_requested",
            thread_key=thread_key,
            actor="bob",
            idempotency_key="idem-002",
            occurred_at="2026-12-25T10:05:00.000000Z",
            received_at="2026-12-25T10:05:01.000000Z",
            payload={
                "label": "zima:needs-review",
                "note": "token ghp_abcdefghijklmnopqrstuvwxyz1234",
            },
            raw_payload={"raw": 2},
        )
    )


class TestExecutorThreadContextInjection:
    def test_dry_run_injects_context_files_and_variables_from_pr_vars(self, isolated_zima_home):
        manager = ConfigManager()
        _seed_pjob(manager)
        thread_key = "github:pr:owner/repo#42"
        _seed_events(thread_key)

        executor = PJobExecutor()
        result = executor.execute(
            "proj-pjob",
            overrides=Overrides(variable_values={"repo": "Owner/Repo", "pr_number": "42"}),
            dry_run=True,
            keep_temp=True,
        )

        assert result.status == ExecutionStatus.SUCCESS
        assert result.thread_context_file is not None
        assert result.thread_context_json_file is not None
        assert result.thread_context_file.exists()
        assert result.thread_context_json_file.exists()

        md_text = result.thread_context_file.read_text(encoding="utf-8")
        json_data = json.loads(result.thread_context_json_file.read_text(encoding="utf-8"))
        assert "evt-001" in md_text
        assert "evt-002" in md_text
        assert "secret-should-redact" not in md_text
        assert "ghp_" not in md_text
        assert [e["event_id"] for e in json_data["events"]] == ["evt-001", "evt-002"]

        assert f"Thread={thread_key}" in result.prompt_content
        assert f"MD={result.thread_context_file}" in result.prompt_content
        assert f"JSON={result.thread_context_json_file}" in result.prompt_content
        assert "Trigger=evt-002" in result.prompt_content
        assert result.env.get("ZIMA_THREAD_KEY") == thread_key
        assert result.env.get("ZIMA_THREAD_CONTEXT_FILE") == str(result.thread_context_file)

    def test_live_execution_materializes_context_and_cleans_up_temp(self, isolated_zima_home):
        manager = ConfigManager()
        _seed_pjob(manager)
        thread_key = "feishu:thread:oc_AbC:om_XyZ"
        _seed_events(thread_key)

        seen_files: dict[str, str] = {}

        def fake_run_command(self, command, env, work_dir, timeout, stdin_file=None):
            md_path = Path(env["ZIMA_THREAD_CONTEXT_FILE"])
            json_path = Path(env["ZIMA_THREAD_CONTEXT_JSON_FILE"])
            assert md_path.exists()
            assert json_path.exists()
            seen_files["md"] = md_path.read_text(encoding="utf-8")
            seen_files["json"] = json_path.read_text(encoding="utf-8")
            seen_files["thread_key"] = env["ZIMA_THREAD_KEY"]
            return (0, "ok", "", 12345)

        executor = PJobExecutor()
        with patch.object(PJobExecutor, "_run_command", fake_run_command):
            result = executor.execute(
                "proj-pjob",
                overrides=Overrides(variable_values={"thread_key": thread_key}),
                dry_run=False,
                keep_temp=False,
                dedup_off=True,
            )

        assert result.status == ExecutionStatus.SUCCESS
        assert seen_files["thread_key"] == thread_key
        assert "evt-001" in seen_files["md"]
        assert "evt-002" in seen_files["md"]
        assert json.loads(seen_files["json"])["trigger_event_id"] == "evt-002"
        # Temp dir cleaned up -> result paths cleared.
        assert result.temp_dir is None
        assert result.thread_context_file is None
        assert result.thread_context_json_file is None

    def test_dry_run_without_events_db_does_not_create_db(self, isolated_zima_home):
        manager = ConfigManager()
        _seed_pjob(manager)
        db_path = get_events_db_path()
        assert not db_path.exists()

        executor = PJobExecutor()
        result = executor.execute(
            "proj-pjob",
            overrides=Overrides(variable_values={"thread_key": "feishu:thread:empty"}),
            dry_run=True,
            keep_temp=True,
        )

        assert result.status == ExecutionStatus.SUCCESS
        assert not db_path.exists()
        assert result.thread_context_file is not None
        assert result.thread_context_file.exists()
        assert "No normalized events recorded" in result.thread_context_file.read_text(
            encoding="utf-8"
        )

    def test_inherited_parent_env_does_not_shadow_fresh_context_but_override_wins(
        self, isolated_zima_home, monkeypatch
    ):
        manager = ConfigManager()
        _seed_pjob(manager)
        monkeypatch.setenv("ZIMA_THREAD_KEY", "stale:parent:thread")
        monkeypatch.setenv("ZIMA_THREAD_CONTEXT_FILE", "/stale/parent/thread-context.md")
        monkeypatch.setenv("ZIMA_TRIGGER_EVENT_ID", "stale-parent-evt")

        executor = PJobExecutor()
        result = executor.execute(
            "proj-pjob",
            overrides=Overrides(
                variable_values={"thread_key": "feishu:thread:fresh"},
                env_vars={"ZIMA_THREAD_KEY": "explicit-override"},
            ),
            dry_run=True,
            keep_temp=True,
        )
        assert result.status == ExecutionStatus.SUCCESS
        assert result.env["ZIMA_THREAD_KEY"] == "explicit-override"
        assert result.env["ZIMA_THREAD_CONTEXT_FILE"] == str(result.thread_context_file)
        assert "ZIMA_TRIGGER_EVENT_ID" not in result.env

    def test_inherited_parent_env_is_scrubbed_when_thread_unresolved_or_projection_fails(
        self, isolated_zima_home, monkeypatch
    ):
        manager = ConfigManager()
        _seed_pjob(manager)
        monkeypatch.setenv("ZIMA_THREAD_KEY", "stale:parent:thread")
        monkeypatch.setenv("ZIMA_THREAD_CONTEXT_FILE", "/stale/parent/thread-context.md")
        monkeypatch.setenv("ZIMA_THREAD_CONTEXT_JSON_FILE", "/stale/parent/thread-context.json")
        monkeypatch.setenv("ZIMA_TRIGGER_EVENT_ID", "stale-parent-evt")

        executor = PJobExecutor()
        # Path 1: No thread_key/PR vars -> early return must still scrub inherited ZIMA_THREAD_*.
        res_unresolved = executor.execute(
            "proj-pjob",
            overrides=Overrides(env_vars={"ZIMA_THREAD_KEY": "explicit-keep"}),
            dry_run=True,
            keep_temp=True,
        )
        assert res_unresolved.status == ExecutionStatus.SUCCESS
        assert res_unresolved.thread_context_file is None
        assert res_unresolved.env["ZIMA_THREAD_KEY"] == "explicit-keep"
        assert "ZIMA_THREAD_CONTEXT_FILE" not in res_unresolved.env
        assert "ZIMA_THREAD_CONTEXT_JSON_FILE" not in res_unresolved.env
        assert "ZIMA_TRIGGER_EVENT_ID" not in res_unresolved.env

        # Path 2: Corrupt events.db causes projection error -> early return must still scrub.
        db_path = get_events_db_path()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        db_path.write_text("not a sqlite database", encoding="utf-8")
        res_corrupt = executor.execute(
            "proj-pjob",
            overrides=Overrides(variable_values={"thread_key": "feishu:thread:broken"}),
            dry_run=True,
            keep_temp=True,
        )
        assert res_corrupt.status == ExecutionStatus.SUCCESS
        assert res_corrupt.thread_context_file is None
        assert "ZIMA_THREAD_KEY" not in res_corrupt.env
        assert "ZIMA_THREAD_CONTEXT_FILE" not in res_corrupt.env
        assert "ZIMA_THREAD_CONTEXT_JSON_FILE" not in res_corrupt.env
        assert "ZIMA_TRIGGER_EVENT_ID" not in res_corrupt.env


class TestEventsThreadCLI:
    def test_cli_events_thread_md_and_json_formats(self, isolated_zima_home):
        thread_key = "github:pr:owner/repo#77"
        _seed_events(thread_key)

        res_md = runner.invoke(app, ["events", "thread", thread_key, "--format", "md"])
        assert res_md.exit_code == 0, res_md.output
        assert f"# Thread Context: `{thread_key}`" in res_md.output
        assert "evt-001" in res_md.output
        assert "evt-002" in res_md.output
        assert "secret-should-redact" not in res_md.output

        res_json = runner.invoke(
            app, ["events", "thread", thread_key, "--format", "json", "--limit", "1"]
        )
        assert res_json.exit_code == 0, res_json.output
        data = json.loads(res_json.output)
        assert data["thread_key"] == thread_key
        assert data["total_events"] == 2
        assert data["included_events"] == 1
        assert data["omitted_events"] == 1
        assert data["truncated"] is True
        assert [e["event_id"] for e in data["events"]] == ["evt-002"]

    def test_cli_events_thread_empty_db_is_read_only(self, isolated_zima_home):
        db_path = get_events_db_path()
        assert not db_path.exists()

        res = runner.invoke(app, ["events", "thread", "github:pr:owner/repo#1", "--format", "json"])
        assert res.exit_code == 0, res.output
        assert not db_path.exists()
        data = json.loads(res.output)
        assert data["total_events"] == 0
        assert data["events"] == []

    def test_cli_events_thread_rejects_invalid_options(self, isolated_zima_home):
        res_fmt = runner.invoke(app, ["events", "thread", "t1", "--format", "yaml"])
        assert res_fmt.exit_code == 1
        assert "Invalid --format" in res_fmt.output

        res_limit = runner.invoke(app, ["events", "thread", "t1", "--limit", "0"])
        assert res_limit.exit_code == 1
        assert "Invalid --limit" in res_limit.output

        res_bytes = runner.invoke(app, ["events", "thread", "t1", "--max-bytes", "64"])
        assert res_bytes.exit_code == 1
        assert "Invalid --max-bytes" in res_bytes.output
