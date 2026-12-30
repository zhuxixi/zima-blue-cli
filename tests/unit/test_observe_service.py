"""Unit tests for the read-only observation layer (`zima.observe`, #348)."""

from __future__ import annotations

import json
import os
import sqlite3

import pytest

from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.history import ExecutionHistory
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.observe.formatters import (
    format_duration,
    format_uptime,
    summarize_payload_preview,
    summarize_variables,
)
from zima.observe.models import EventFilter, EventSummary
from zima.observe.service import (
    ReadOnlyObserver,
    _probe_legacy_webhook_health,
    filter_events,
    is_legacy_webhook_health_payload,
    parse_event_filter_query,
    read_redacted_log_tail,
)
from zima.queue.store import DispatchQueueStore
from zima.router.audit import RouteAuditStore
from zima.serve.process import GatewayStatus
from zima.tickets.store import TicketStore


class TestFormatters:
    def test_format_uptime_ranges(self):
        assert format_uptime(None) == "-"
        assert format_uptime(-1) == "-"
        assert format_uptime(45) == "45s"
        assert format_uptime(125) == "2m 5s"
        assert format_uptime(3661) == "1h 1m 1s"
        assert format_uptime(90061) == "1d 1h 1m"

    def test_format_duration_ranges(self):
        assert format_duration(None) == "-"
        assert format_duration(True) == "-"
        assert format_duration(-5) == "-"
        assert format_duration(12.34) == "12.3s"
        assert format_duration(125.0) == "2m 5s"

    def test_summarize_variables_and_payload(self):
        assert summarize_variables({}) == "(none)"
        assert summarize_variables({"b": "2", "a": "1"}) == "a=1, b=2"
        long_vars = summarize_variables({"k": "x" * 300}, max_chars=40)
        assert len(long_vars) == 40
        assert long_vars.endswith("...")
        assert summarize_payload_preview({}) == "{}"
        long_payload = summarize_payload_preview({"body": "y" * 2000}, max_chars=120)
        assert long_payload.endswith("[truncated]")


class TestExecutionHistoryReadOnly:
    def test_read_only_never_rewrites_dead_pid_or_creates_dirs(self, tmp_path):
        zima_home = tmp_path / "zima-home"
        writer = ExecutionHistory(zima_home=zima_home)
        rec_path = writer.write_runtime_state(
            "demo-pjob",
            "dead0001",
            {
                "execution_id": "dead0001",
                "pjob_code": "demo-pjob",
                "status": "running",
                "pid": 99999999,  # non-existent PID
                "started_at": "2026-12-27T01:00:00Z",
            },
        )
        original_content = rec_path.read_text(encoding="utf-8")
        original_mtime_ns = rec_path.stat().st_mtime_ns

        ro = ExecutionHistory(read_only=True, zima_home=zima_home)
        records = ro.list_executions("demo-pjob")
        assert len(records) == 1
        assert records[0]["status"] == "dead"

        # Disk file must remain untouched
        assert rec_path.read_text(encoding="utf-8") == original_content
        assert rec_path.stat().st_mtime_ns == original_mtime_ns

        # Querying a nonexistent pjob must not create directories
        assert ro.get_runtime_state("nonexistent-pjob", "e1") is None
        assert not (zima_home / "history" / "pjobs" / "nonexistent-pjob").exists()

    def test_read_only_skips_legacy_migration_and_blocks_writes(self, tmp_path):
        zima_home = tmp_path / "legacy-home"
        legacy_file = zima_home / "history" / "pjobs.json"
        legacy_file.parent.mkdir(parents=True, exist_ok=True)
        legacy_file.write_text(json.dumps({"foo": [{"execution_id": "a1"}]}), encoding="utf-8")

        ro = ExecutionHistory(read_only=True, zima_home=zima_home)
        assert ro.get_all_pjobs() == []
        assert legacy_file.exists()
        assert not (legacy_file.parent / "pjobs.json.bak").exists()
        assert not (zima_home / "history" / "pjobs").exists()

        with pytest.raises(RuntimeError, match="read-only"):
            ro.write_runtime_state("foo", "a1", {})
        with pytest.raises(RuntimeError, match="read-only"):
            ro.update_runtime_state("foo", "a1", status="done")
        with pytest.raises(RuntimeError, match="read-only"):
            ro.clear_history("foo")


class TestEventFiltering:
    def test_parse_event_filter_query_keyed_and_free(self):
        flt = parse_event_filter_query(
            "source:github actor:elling thread:pr#42 type:labeled review"
        )
        assert flt.source == "github"
        assert flt.actor == "elling"
        assert flt.thread_key == "pr#42"
        assert flt.event_type == "labeled"
        assert flt.query == "review"

        empty = parse_event_filter_query("   ")
        assert empty.is_empty

    def test_filter_events_matches_case_insensitively(self):
        events = [
            EventSummary(
                event_id="ev_1",
                source="github",
                event_type="pull_request.labeled",
                thread_key="github:pr:owner/repo#42",
                actor="Elling",
                idempotency_key="k1",
                occurred_at="2026-12-27T00:00:00Z",
                received_at="2026-12-27T00:00:01Z",
            ),
            EventSummary(
                event_id="ev_2",
                source="generic-webhook",
                event_type="alert.fired",
                thread_key="webhook:topic:ops:inc-9",
                actor="pager-bot",
                idempotency_key="k2",
                occurred_at="2026-12-27T00:01:00Z",
                received_at="2026-12-27T00:01:01Z",
            ),
        ]

        by_actor = filter_events(events, EventFilter(actor="elling"))
        assert [e.event_id for e in by_actor] == ["ev_1"]

        by_source_thread = filter_events(
            events, parse_event_filter_query("source:generic thread:inc-9")
        )
        assert [e.event_id for e in by_source_thread] == ["ev_2"]

        by_free = filter_events(events, EventFilter(query="owner/repo"))
        assert [e.event_id for e in by_free] == ["ev_1"]
        assert filter_events(events, EventFilter(actor="elling", limit=0)) == []


class TestRedactedLogTail:
    def test_redacts_secrets_and_respects_bounds(self, tmp_path):
        log_file = tmp_path / "run.log"
        lines = [
            "line 1: normal boot",
            "line 2: token ghp_1234567890abcdefghijklmnop1234 leaked",
            "line 3: Authorization: Bearer super_secret_bearer_token_999",
            "line 4: api_key=my_very_secret_key_12345",
            'line 5: ZIMA_WEBHOOK_SECRET=webhook_env_secret_99999 secret="quoted_secret_88888"',
            "line 6: 中文日志测试结束",
        ]
        log_file.write_text("\n".join(lines) + "\n", encoding="utf-8")

        tail = read_redacted_log_tail(log_file, max_lines=5, max_bytes=4096)
        assert len(tail) == 5
        joined = "\n".join(tail)
        assert "[REDACTED]" in joined
        assert "ghp_1234567890" not in joined
        assert "super_secret_bearer_token_999" not in joined
        assert "my_very_secret_key_12345" not in joined
        assert "webhook_env_secret_99999" not in joined
        assert "quoted_secret_88888" not in joined
        assert "中文日志测试结束" in joined

        assert read_redacted_log_tail(tmp_path / "missing.log") == []
        assert read_redacted_log_tail("") == []

    def test_large_log_file_reads_tail_window_only(self, tmp_path):
        log_file = tmp_path / "big.log"
        with log_file.open("w", encoding="utf-8") as fh:
            for idx in range(2000):
                fh.write(f"entry-{idx:04d} " + ("x" * 60) + "\n")
        tail = read_redacted_log_tail(log_file, max_lines=5, max_bytes=1024)
        assert len(tail) == 5
        assert tail[-1].startswith("entry-1999")


class TestReadOnlyObserver:
    def test_empty_zima_home_has_zero_write_side_effects(self, tmp_path):
        home = tmp_path / "fresh-home"
        home.mkdir()
        # Plant a stale serve.pid to confirm clean_stale_pid=False keeps it untouched.
        pid_file = home / "serve" / "serve.pid"
        pid_file.parent.mkdir(parents=True, exist_ok=True)
        pid_payload = json.dumps({"pid": 99999999, "host": "127.0.0.1", "port": 19999})
        pid_file.write_text(pid_payload, encoding="utf-8")

        seen_clean_flags: list[bool] = []

        def fake_status(**kwargs) -> GatewayStatus:
            seen_clean_flags.append(bool(kwargs.get("clean_stale_pid", True)))
            return GatewayStatus(running=False, host="127.0.0.1", port=19999)

        observer = ReadOnlyObserver(zima_home=home, port=19999, gateway_status_fn=fake_status)
        gw = observer.get_gateway_snapshot()
        events, ev_exists = observer.list_events()
        debug = observer.debug_event_routing("ev_missing")
        tickets, tkt_exists = observer.list_tickets()
        tkt_detail = observer.get_ticket_detail("tkt_missing")
        q_snap = observer.get_queue_and_jobs_snapshot()

        assert seen_clean_flags == [False]
        assert gw.running is False
        assert gw.db_exists is False
        assert events == [] and ev_exists is False
        assert debug is None
        assert tickets == [] and tkt_exists is False
        assert tkt_detail is None
        assert q_snap.db_exists is False
        assert q_snap.stats.total == 0

        # Zero write side effects: no events.db, no configs/routes dir, serve.pid untouched
        assert not (home / "events.db").exists()
        assert not (home / "configs" / "routes").exists()
        assert pid_file.exists()
        assert pid_file.read_text(encoding="utf-8") == pid_payload

    def test_gateway_snapshot_online_with_reserved_pull_cursor_slots(self, tmp_path):
        home = tmp_path / "online-home"
        db_path = get_events_db_path(home)
        ledger = EventLedger(db_path=db_path)
        ledger.record(
            EventEnvelope.create(
                source="github",
                event_type="pull_request.labeled",
                thread_key="github:pr:owner/repo#1",
                actor="elling",
                idempotency_key="gh:1",
                occurred_at=now_utc_iso(),
                payload={"repo": "owner/repo", "pr_number": 1},
            )
        )
        # Simulate future #350 source_cursors table
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("""
                CREATE TABLE source_cursors (
                    source_name TEXT PRIMARY KEY,
                    cursor TEXT,
                    last_poll_at TEXT,
                    last_error TEXT
                )
                """)
            conn.execute(
                "INSERT INTO source_cursors VALUES (?, ?, ?, ?)",
                ("jira-poller", "cur-42", "2026-12-27T04:00:00Z", "timeout"),
            )

        def fake_online(**_kwargs) -> GatewayStatus:
            return GatewayStatus(
                running=True,
                host="127.0.0.1",
                port=8765,
                pid=12345,
                health={
                    "status": "ok",
                    "service": "zima-serve",
                    "pid": 12345,
                    "version": "0.11.0",
                    "uptime_seconds": 3600,
                    "webhook_enabled": True,
                    "routes_count": 11,
                    "smee": {
                        "enabled": True,
                        "status": "connected",
                        "last_activity_age_seconds": 5,
                    },
                    "schedule": {
                        "enabled": True,
                        "code": "nightly",
                        "running": True,
                        "current_cycle": 3,
                        "current_stage": "stage1",
                        "active_pjobs": ["doc-refresh"],
                    },
                    "queue": {
                        "enabled": True,
                        "running": True,
                        "max_concurrency": 4,
                        "in_process_active": 1,
                    },
                },
            )

        observer = ReadOnlyObserver(zima_home=home, gateway_status_fn=fake_online)
        snap = observer.get_gateway_snapshot()
        assert snap.running is True
        assert snap.pid == 12345
        assert snap.routes_count == 11
        assert snap.smee_status == "connected"
        assert snap.schedule_code == "nightly"
        assert snap.queue_max_concurrency == 4

        by_name = {s.name: s for s in snap.sources}
        assert "github" in by_name
        assert by_name["github"].mode == "push"
        assert by_name["github"].status == "active"
        assert by_name["github"].event_count == 1

        # Reserved #350 Pull source cursor & error surfaced automatically
        assert "jira-poller" in by_name
        assert by_name["jira-poller"].mode == "pull"
        assert by_name["jira-poller"].cursor == "cur-42"
        assert by_name["jira-poller"].last_poll_at == "2026-12-27T04:00:00Z"
        assert by_name["jira-poller"].last_error == "timeout"
        assert by_name["jira-poller"].status == "error"

        # JSON-serializable for future Web UI reuse
        serialized = snap.to_dict()
        assert serialized["running"] is True
        assert serialized["queue"]["max_concurrency"] == 4

    def test_route_debugger_isolates_corrupt_yaml_and_reads_audits(self, tmp_path):
        home = tmp_path / "route-home"
        db_path = get_events_db_path(home)
        ledger = EventLedger(db_path=db_path)
        env = EventEnvelope.create(
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#7",
            actor="elling",
            idempotency_key="gh:7",
            occurred_at=now_utc_iso(),
            payload={
                "repo": "owner/repo",
                "pr_number": 7,
                "token": "ghp_1234567890abcdefghijklmnop1234",
            },
        )
        ledger.record(env)

        manager = ConfigManager(config_dir=home / "configs")
        route = RouteConfig.create(
            code="cr-main",
            name="CR Main",
            pjob="zima-cr",
            priority=10,
            match=RouteMatch(source="github", event_types=["pull_request.labeled"]),
            auth=RouteAuth(allowed_actors=["elling"]),
            variables={"repo": "{{ payload.repo }}", "pr_number": "{{ payload.pr_number }}"},
        )
        manager.save_config("route", "cr-main", route.to_dict())
        # Corrupt YAML route alongside valid route
        (home / "configs" / "routes" / "broken-route.yaml").write_text(
            "not: [valid: yaml", encoding="utf-8"
        )

        audit_store = RouteAuditStore(db_path=db_path)
        audit_store.record_decision(
            event_id=env.event_id,
            route_code="cr-main",
            decision="matched",
            reason="matched during test",
            actor="elling",
            target_pjob="zima-cr",
        )

        observer = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )
        result = observer.debug_event_routing(env.event_id)
        assert result is not None
        assert result.outcome == "matched"
        assert len(result.matched) == 1
        assert result.matched[0].pjob_code == "zima-cr"
        assert result.matched[0].variables == {"repo": "owner/repo", "pr_number": "7"}
        assert len(result.route_load_errors) == 1
        assert result.route_load_errors[0].code == "broken-route"
        assert len(result.persisted_audits) == 1
        assert result.event.payload_redacted["token"] == "[REDACTED]"

    def test_tickets_and_queue_snapshots_collapse_audits_and_read_live_pjobs(self, tmp_path):
        home = tmp_path / "full-home"
        db_path = get_events_db_path(home)
        ledger = EventLedger(db_path=db_path)
        ev = EventEnvelope.create(
            source="generic-webhook",
            event_type="incident.updated",
            thread_key="webhook:topic:ops:inc-1",
            actor="elling",
            idempotency_key="gw:inc-1",
            occurred_at=now_utc_iso(),
            payload={"text": "secret sk-1234567890abcdefghij"},
        )
        ledger.record(ev)

        t_store = TicketStore(db_path=db_path)
        tkt = t_store.create_ticket("Incident #1", ticket_id="tkt_inc1")
        t_store.link_thread(
            tkt.ticket_id, "webhook:topic:ops:inc-1", mode="authorize", linked_by="elling"
        )
        t_store.link_thread(
            tkt.ticket_id, "github:pr:owner/repo#9", mode="observe", linked_by="cli"
        )
        m = t_store.issue_mandate(
            ticket_id=tkt.ticket_id,
            granted_by="elling",
            trigger_event_id=ev.event_id,
            thread_key="webhook:topic:ops:inc-1",
            target_pjob="ops-pjob",
        )
        t_store.record_execution(
            mandate_id=m.mandate_id, pjob_code="ops-pjob", execution_id="ex1", status="running"
        )
        t_store.record_execution(
            mandate_id=m.mandate_id, pjob_code="ops-pjob", execution_id="ex1", status="success"
        )

        q_store = DispatchQueueStore(db_path=db_path)
        q_store.enqueue(thread_key="webhook:topic:ops:inc-1", pjob_code="ops-pjob")
        q_store.claim_next_batch(max_concurrency=2)

        log_path = home / "logs" / "ops.log"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("Bearer super_secret_token_999999\n", encoding="utf-8")

        hist = ExecutionHistory(zima_home=home)
        hist.write_runtime_state(
            "ops-pjob",
            "ex1",
            {
                "execution_id": "ex1",
                "pjob_code": "ops-pjob",
                "status": "running",
                "pid": os.getpid(),
                "started_at": now_utc_iso(),
                "log_path": str(log_path),
                "agent": "kimi",
                "workflow": "ops-wf",
            },
        )

        observer = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )
        items, exists = observer.list_tickets()
        assert exists is True
        assert len(items) == 1
        assert items[0].authorize_count == 1
        assert items[0].observe_count == 1
        assert items[0].mandate_count == 1

        detail = observer.get_ticket_detail(tkt.ticket_id)
        assert detail is not None
        assert len(detail.audits) == 1  # collapsed via latest_only=True
        assert detail.audits[0].status == "success"
        assert "[REDACTED]" in detail.projection_markdown
        assert "sk-1234567890abcdefghij" not in detail.projection_markdown

        q_snap = observer.get_queue_and_jobs_snapshot(
            gateway_health={"queue": {"max_concurrency": 3}}
        )
        assert q_snap.max_concurrency == 3
        assert q_snap.stats.running == 1
        assert q_snap.stats.active_threads == ("webhook:topic:ops:inc-1",)
        assert len(q_snap.running_pjobs) == 1
        assert q_snap.running_pjobs[0].alive is True
        assert observer.read_pjob_log_tail(log_path) == ["Bearer [REDACTED]"]

    def test_redacts_route_variables_skipped_reasons_tasks_and_mandate_scope(self, tmp_path):
        home = tmp_path / "redact-all"
        db_path = get_events_db_path(home)
        ledger = EventLedger(db_path=db_path)
        env = EventEnvelope.create(
            source="github",
            event_type="pull_request.labeled",
            thread_key="github:pr:owner/repo#88",
            actor="elling",
            idempotency_key="gh:88",
            occurred_at=now_utc_iso(),
            payload={
                "repo": "owner/repo",
                "api_token": "opaque_secret_value_12345",
            },
        )
        ledger.record(env)

        manager = ConfigManager(config_dir=home / "configs")
        r_match = RouteConfig.create(
            code="r-match",
            name="Match",
            pjob="p1",
            priority=10,
            match=RouteMatch(source="github"),
            auth=RouteAuth(
                allowed_actors=["elling"],
                scope={"access": "write", "webhook_secret": "opaque_scope_secret_999"},
            ),
            variables={"api_token": "{{ payload.api_token }}", "repo": "{{ payload.repo }}"},
        )
        r_skip = RouteConfig.create(
            code="r-skip",
            name="Skip",
            pjob="p2",
            priority=20,
            match=RouteMatch(source="github", payload={"api_token": "different"}),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        manager.save_config("route", "r-match", r_match.to_dict())
        manager.save_config("route", "r-skip", r_skip.to_dict())

        t_store = TicketStore(db_path=db_path)
        tkt = t_store.create_ticket(
            "Alert ZIMA_WEBHOOK_SECRET=secret_in_title_999",
            ticket_id="tkt_sec",
            metadata={"api_key": "opaque_meta_secret_777"},
        )
        t_store.issue_mandate(
            ticket_id=tkt.ticket_id,
            granted_by="elling",
            trigger_event_id=env.event_id,
            thread_key=env.thread_key,
            scope={"token": "opaque_mandate_secret_555"},
        )

        q_store = DispatchQueueStore(db_path=db_path)
        task = q_store.enqueue(
            thread_key=env.thread_key,
            pjob_code="p1",
            variables={"secret": "opaque_task_secret_333", "repo": "owner/repo"},
        )
        q_store.claim_next_batch(max_concurrency=2)
        q_store.mark_failed(task.task_id, error="failed with ZIMA_WEBHOOK_SECRET=err_secret_12345")

        observer = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )

        debug = observer.debug_event_routing(env.event_id)
        assert debug is not None
        assert debug.matched[0].variables["api_token"] == "[REDACTED]"
        assert debug.matched[0].variables["repo"] == "owner/repo"
        assert debug.matched[0].scope["webhook_secret"] == "[REDACTED]"
        assert "opaque_secret_value_12345" not in debug.skipped[0].reason
        assert "[REDACTED]" in debug.skipped[0].reason

        detail = observer.get_ticket_detail(tkt.ticket_id)
        assert detail is not None
        assert "secret_in_title_999" not in detail.ticket.title
        assert detail.ticket.metadata["api_key"] == "[REDACTED]"
        assert detail.mandates[0].scope["token"] == "[REDACTED]"

        q_snap = observer.get_queue_and_jobs_snapshot()
        assert q_snap.tasks[0].variables["secret"] == "[REDACTED]"
        assert "err_secret_12345" not in q_snap.tasks[0].last_error
        assert "[REDACTED]" in q_snap.tasks[0].last_error

    def test_long_running_live_pjob_never_evicted_by_many_finished_runs(self, tmp_path):
        home = tmp_path / "many-runs"
        hist = ExecutionHistory(zima_home=home)
        hist.write_runtime_state(
            "long-job",
            "live-oldest",
            {
                "execution_id": "live-oldest",
                "pjob_code": "long-job",
                "status": "running",
                "pid": os.getpid(),
                "started_at": "2026-12-27T00:00:00Z",
            },
        )
        for i in range(35):
            hist.write_runtime_state(
                "short-job",
                f"done-{i:02d}",
                {
                    "execution_id": f"done-{i:02d}",
                    "pjob_code": "short-job",
                    "status": "success",
                    "pid": 1,
                    "started_at": f"2026-12-27T01:{i:02d}:00Z",
                },
            )

        observer = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )
        snap = observer.get_queue_and_jobs_snapshot(recent_pjob_limit=10)
        assert len(snap.running_pjobs) == 1
        assert snap.recent_pjobs[0].execution_id == "live-oldest"
        assert len(snap.recent_pjobs) == 10


class TestLegacyWebhookHealthFallback:
    def test_is_legacy_webhook_health_payload_accepts_webhook_server_and_rejects_foreign(self):
        valid_payload = {
            "status": "ok",
            "pid": 2396023,
            "version": "0.11.0",
            "uptime_seconds": 120.5,
            "routes_count": 11,
            "smee": {
                "enabled": True,
                "status": "connected",
                "last_activity_age_seconds": 12.0,
            },
        }
        assert is_legacy_webhook_health_payload(valid_payload) is True

        # Reject foreign services or malformed fields
        assert is_legacy_webhook_health_payload({**valid_payload, "service": "other-app"}) is False
        assert is_legacy_webhook_health_payload({**valid_payload, "status": "degraded"}) is False
        assert is_legacy_webhook_health_payload({**valid_payload, "pid": True}) is False
        assert is_legacy_webhook_health_payload({**valid_payload, "pid": 0}) is False
        assert is_legacy_webhook_health_payload({**valid_payload, "routes_count": -1}) is False
        assert is_legacy_webhook_health_payload({**valid_payload, "smee": {}}) is False
        assert is_legacy_webhook_health_payload({"status": "ok"}) is False

    def test_default_observer_falls_back_to_legacy_webhook_health_without_writes(
        self, tmp_path, monkeypatch
    ):
        home = tmp_path / "empty-home"
        legacy_payload = {
            "status": "ok",
            "pid": 2396023,
            "version": "0.11.0",
            "uptime_seconds": 46083.6,
            "routes_count": 11,
            "smee": {
                "enabled": True,
                "status": "connected",
                "last_activity_age_seconds": 23.0,
            },
        }
        monkeypatch.setattr(
            "zima.observe.service.get_gateway_status",
            lambda **_kw: GatewayStatus(running=False, host="127.0.0.1", port=8765),
        )
        monkeypatch.setattr(
            "zima.observe.service._probe_legacy_webhook_health",
            lambda host, port, *, timeout: legacy_payload,
        )

        observer = ReadOnlyObserver(zima_home=home)
        snap = observer.get_gateway_snapshot()

        assert snap.running is True
        assert snap.pid == 2396023
        assert snap.version == "0.11.0"
        assert snap.routes_count == 11
        assert snap.smee_enabled is True
        assert snap.smee_status == "connected"
        assert snap.webhook_enabled is True
        assert any(s.status == "active" for s in snap.sources)
        assert not home.exists()

    def test_probe_legacy_webhook_health_over_real_local_http_server(self):
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        state = {
            "payload": {
                "status": "ok",
                "pid": 4242,
                "version": "0.11.0",
                "uptime_seconds": 10.0,
                "routes_count": 3,
                "smee": {"enabled": False, "status": "disabled", "last_activity_age_seconds": None},
            }
        }

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                if self.path != "/health":
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps(state["payload"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format, *args):  # noqa: A002
                return

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            detected = _probe_legacy_webhook_health("127.0.0.1", port, timeout=1.0)
            assert detected is not None
            assert detected["pid"] == 4242
            assert detected["routes_count"] == 3

            # Non-Zima service payload on /health must be rejected
            state["payload"] = {"status": "ok", "service": "foreign-service", "pid": 4242}
            assert _probe_legacy_webhook_health("127.0.0.1", port, timeout=1.0) is None
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2.0)

    def test_observer_installed_plugins_zero_write_and_corrupt_registry_degradation(
        self, tmp_path, monkeypatch
    ):
        import subprocess

        from zima.plugins.installer import install_plugin
        from zima.plugins.scaffold import init_plugin_repo

        # 1. Empty ZIMA_HOME -> zero directory creation for plugins/ and events.db
        empty_home = tmp_path / "empty-plugins-home"
        obs_empty = ReadOnlyObserver(
            zima_home=empty_home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )
        snap_empty = obs_empty.get_gateway_snapshot()
        assert snap_empty.installed_plugins == ()
        assert snap_empty.plugin_load_error == ""
        assert not (empty_home / "plugins").exists()
        assert not empty_home.exists()

        # 2. Installed push-source plugin appears in both installed_plugins and sources
        home = tmp_path / "plugin-obs-home"
        repo = tmp_path / "push-src"
        init_plugin_repo("feishu-hook", plugin_type="push-cli", target_dir=repo, init_git=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
        subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
        )
        outcome = install_plugin(str(repo), plugins_dir=home / "plugins")

        obs = ReadOnlyObserver(
            zima_home=home,
            gateway_status_fn=lambda **_kw: GatewayStatus(
                running=False, host="127.0.0.1", port=8765
            ),
        )
        snap = obs.get_gateway_snapshot()
        assert len(snap.installed_plugins) == 1
        p = snap.installed_plugins[0]
        assert p.name == "feishu-hook"
        assert p.kind == "push-source"
        assert p.short_sha == outcome.record.short_sha
        assert p.status == "ready"
        assert any(s.name == "feishu-hook" and s.mode == "push" for s in snap.sources)

        # 3. Corrupt installed.json degrades gracefully without crashing
        (home / "plugins" / "installed.json").write_text("{corrupt-json", encoding="utf-8")
        snap_bad = obs.get_gateway_snapshot()
        assert snap_bad.installed_plugins == ()
        assert "Corrupt plugin registry" in snap_bad.plugin_load_error
