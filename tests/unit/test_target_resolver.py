"""Unit tests for target_resolver and generic non-PR target dedup/FailureGuard (#318)."""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from zima.config.manager import ConfigManager
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.execution.failure_guard import (
    FailureGuard,
    FailureGuardStore,
    FailureTarget,
    classify_execution_result,
    normalize_generic_target,
    normalize_target,
)
from zima.execution.history import ExecutionHistory
from zima.execution.target_resolver import (
    reconcile_post_exec_pr_env,
    resolve_execution_target,
)
from zima.models.agent import AgentConfig
from zima.models.pjob import Overrides, PJobConfig
from zima.models.workflow import WorkflowConfig


class TestGenericFailureTarget:
    def test_pr_target_key_and_dict_preserved_unchanged(self):
        pr_target = normalize_target("zima-cr", "Owner/Repo", "#42", "ABC123")
        assert pr_target.key() == "zima-cr--owner__repo--42--abc123"
        assert pr_target.to_dict() == {
            "pjob": "zima-cr",
            "repo": "owner/repo",
            "pr_number": "42",
            "head_sha": "abc123",
        }

    def test_generic_target_key_uses_distinct_namespace_and_handles_long_keys(self):
        generic = FailureTarget.from_generic("feishu-bot", "Feishu:Thread:oc_1:om_2", "Evt_99")
        assert generic.key() == "feishu-bot--target--feishu__thread__oc_1__om_2--evt_99"
        assert generic.to_dict() == {
            "pjob": "feishu-bot",
            "target_key": "feishu:thread:oc_1:om_2",
            "revision": "evt_99",
        }

        huge = normalize_generic_target("bot", "feishu:thread:" + "x" * 300, "rev1")
        assert len(huge.key()) <= 200
        assert (
            huge.key()
            != normalize_generic_target("bot", "feishu:thread:" + "x" * 301, "rev1").key()
        )

    def test_generic_target_cooldown_and_non_review_success_clears_streak(self, tmp_path: Path):
        now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
        guard = FailureGuard(
            FailureGuardStore(tmp_path),
            threshold=2,
            cooldown_minutes=30,
            now=lambda: now,
        )
        target = normalize_generic_target("im-worker", "feishu:thread:oc_1:om_1", "msg-1")

        fail_outcome = classify_execution_result(
            status="failed", returncode=1, stdout="err", expect_review_verdict=False
        )
        guard.record(target, fail_outcome, execution_id="e1")
        assert guard.check(target) is None
        guard.record(target, fail_outcome, execution_id="e2")
        reason = guard.check(target)
        assert reason is not None
        assert "target=feishu:thread:oc_1:om_1" in reason
        assert "revision=msg-1" in reason

        # Non-PR success (no <zima-review> XML required) clears the streak.
        ok_outcome = classify_execution_result(
            status="success", returncode=0, stdout="plain reply", expect_review_verdict=False
        )
        assert ok_outcome.clears_streak is True
        guard.record(target, ok_outcome, execution_id="e3")
        assert guard.check(target) is None


class TestResolveExecutionTarget:
    def test_resolves_pr_target_from_valid_scan(self):
        target = resolve_execution_target(
            pjob_code="cr-job",
            dynamic_vars={"repo": "zhuxixi/zima-blue-cli", "pr_number": "318"},
            scan_valid=True,
            runtime_overrides=Overrides(variable_values={"head_sha": "DEADbeef"}),
            bundle_overrides=Overrides(variable_values={"head_sha": "DEADbeef"}),
        )
        assert target is not None
        assert target.kind == "pr"
        assert target.expect_review_verdict is True
        assert target.has_failure_guard_key is True
        assert target.to_scan_pr_result() == {
            "repo": "zhuxixi/zima-blue-cli",
            "pr_number": "318",
            "head_sha": "deadbeef",
        }
        assert target.to_failure_target().key() == "cr-job--zhuxixi__zima-blue-cli--318--deadbeef"

    def test_resolves_generic_target_from_target_key_or_thread_key(self):
        t1 = resolve_execution_target(
            pjob_code="im-job",
            dynamic_vars={},
            scan_valid=True,
            runtime_overrides=Overrides(
                variable_values={"thread_key": "feishu:thread:oc_1:om_1", "event_id": "evt-7"}
            ),
            bundle_overrides=Overrides(),
        )
        assert t1 is not None
        assert t1.kind == "generic"
        assert t1.target_key == "feishu:thread:oc_1:om_1"
        assert t1.revision == "evt-7"
        assert t1.expect_review_verdict is False
        assert t1.has_failure_guard_key is True
        assert t1.to_scan_pr_result() is None

        # target_key takes precedence over thread_key
        t2 = resolve_execution_target(
            pjob_code="im-job",
            dynamic_vars={},
            scan_valid=True,
            runtime_overrides=Overrides(
                variable_values={"target_key": "custom:42", "thread_key": "ignored:1"}
            ),
            bundle_overrides=Overrides(),
        )
        assert t2 is not None
        assert t2.target_key == "custom:42"

    def test_returns_none_when_no_pr_or_generic_target_present(self):
        target = resolve_execution_target(
            pjob_code="plain-job",
            dynamic_vars={},
            scan_valid=True,
            runtime_overrides=Overrides(variable_values={"topic": "daily"}),
            bundle_overrides=Overrides(),
        )
        assert target is None

    def test_reconcile_post_exec_pr_env_fixes_stale_pr_and_repo(self):
        action_env = {"pr_number": "1", "pr": "1", "repo": "wrong/repo"}
        reconcile_post_exec_pr_env(action_env, {"pr_number": "42", "repo": "right/repo"})
        assert action_env["pr_number"] == "42"
        assert action_env["pr"] == "42"
        assert action_env["repo"] == "right/repo"


class TestHistoryGenericTargetDedup:
    def test_find_recent_duplicate_target_respects_revision_and_window(self, isolated_zima_home):
        history = ExecutionHistory()
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        history.write_runtime_state(
            "im-job",
            "exec-1",
            {
                "execution_id": "exec-1",
                "pjob_code": "im-job",
                "status": "success",
                "started_at": now_iso,
                "target_key": "feishu:thread:oc_1:om_1",
                "target_revision": "msg-1",
            },
        )

        # Same target_key + same revision -> duplicate
        dup = history.find_recent_duplicate_target(
            "im-job", "feishu:thread:oc_1:om_1", "msg-1", exclude_execution_id="exec-2"
        )
        assert dup is not None and dup["execution_id"] == "exec-1"

        # Same target_key + different revision -> allowed
        assert (
            history.find_recent_duplicate_target(
                "im-job", "feishu:thread:oc_1:om_1", "msg-2", exclude_execution_id="exec-2"
            )
            is None
        )

        # Missing revision on caller side -> conservative duplicate
        dup_missing = history.find_recent_duplicate_target(
            "im-job", "feishu:thread:oc_1:om_1", "", exclude_execution_id="exec-2"
        )
        assert dup_missing is not None

        # Expired running record is ignored
        old_iso = (datetime.now(timezone.utc) - timedelta(minutes=120)).isoformat()
        history.write_runtime_state(
            "im-job",
            "exec-stale",
            {
                "execution_id": "exec-stale",
                "pjob_code": "im-job",
                "status": "running",
                "started_at": old_iso,
                "target_key": "feishu:thread:oc_2:om_9",
                "target_revision": "msg-9",
            },
        )
        assert (
            history.find_recent_duplicate_target(
                "im-job", "feishu:thread:oc_2:om_9", "msg-9", exclude_execution_id="exec-new"
            )
            is None
        )


class TestExecutorGenericNonPrTargetEndToEnd:
    def _seed_generic_pjob(self, tmp_path: Path, script_body: str, code: str = "generic-job"):
        script = tmp_path / f"{code}.py"
        script.write_text(script_body, encoding="utf-8")
        manager = ConfigManager()
        agent = AgentConfig.create(code=f"{code}-agent", name="Generic Agent", agent_type="pi")
        agent_data = agent.to_dict()
        agent_data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(script)]
        manager.save_config("agent", f"{code}-agent", agent_data)

        wf = WorkflowConfig.create(
            code=f"{code}-wf",
            name="Generic WF",
            template="target={{ thread_key }}",
            variables=[{"name": "thread_key", "type": "string", "required": False}],
        )
        manager.save_config("workflow", f"{code}-wf", wf.to_dict())

        pjob = PJobConfig.create(
            code=code, name="Generic Job", agent=f"{code}-agent", workflow=f"{code}-wf"
        )
        manager.save_config("pjob", code, pjob.to_dict())

    def test_generic_pjob_supports_dedup_without_pr_fields(self, isolated_zima_home, tmp_path):
        self._seed_generic_pjob(tmp_path, "import sys; sys.stdin.read(); print('done')\n")
        executor = PJobExecutor()

        ov = Overrides(variable_values={"thread_key": "feishu:thread:c1:m1", "revision": "r1"})
        res1 = executor.execute("generic-job", overrides=ov, execution_id="run-1")
        assert res1.status == ExecutionStatus.SUCCESS
        assert res1.target_key == "feishu:thread:c1:m1"
        assert res1.scan_pr_result is None
        # Mark run-1 as success in history (normally done by background_runner)
        ExecutionHistory().update_runtime_state("generic-job", "run-1", status="success")

        # Duplicate execution on same (thread_key, revision) is skipped
        res2 = executor.execute("generic-job", overrides=ov, execution_id="run-2")
        assert res2.status == ExecutionStatus.SKIPPED
        assert "dedup:" in res2.stderr

        # New revision runs cleanly
        ov_new = Overrides(variable_values={"thread_key": "feishu:thread:c1:m1", "revision": "r2"})
        res3 = executor.execute("generic-job", overrides=ov_new, execution_id="run-3")
        assert res3.status == ExecutionStatus.SUCCESS

    def test_generic_pjob_failure_guard_cooldown_and_override(self, isolated_zima_home, tmp_path):
        self._seed_generic_pjob(
            tmp_path,
            "import sys; sys.stdin.read(); print('boom', file=sys.stderr); sys.exit(1)\n",
            code="flaky-job",
        )
        executor = PJobExecutor()
        ov = Overrides(variable_values={"target_key": "alert:cpu-high", "revision": "inc-1"})

        # Two consecutive failures trigger default threshold=2 cooldown
        r1 = executor.execute("flaky-job", overrides=ov, execution_id="f1")
        assert r1.status == ExecutionStatus.FAILED
        ExecutionHistory().update_runtime_state("flaky-job", "f1", status="failed")

        r2 = executor.execute("flaky-job", overrides=ov, execution_id="f2")
        assert r2.status == ExecutionStatus.FAILED
        ExecutionHistory().update_runtime_state("flaky-job", "f2", status="failed")

        # Third run is skipped by FailureGuard even with --dedup-off
        r3 = executor.execute("flaky-job", overrides=ov, dedup_off=True, execution_id="f3")
        assert r3.status == ExecutionStatus.SKIPPED
        assert "failure-guard: cooldown active" in r3.stderr
        assert "target=alert:cpu-high" in r3.stderr

        # Explicit failure_guard_off bypasses cooldown
        ov_bypass = Overrides(
            variable_values={"target_key": "alert:cpu-high", "revision": "inc-1"},
            failure_guard_off=True,
        )
        r4 = executor.execute("flaky-job", overrides=ov_bypass, dedup_off=True, execution_id="f4")
        assert r4.status == ExecutionStatus.FAILED

    def test_generic_pjob_uses_trigger_event_id_as_dedup_revision(
        self, isolated_zima_home, tmp_path
    ):
        """Distinct trigger_event_id messages on the same thread_key must not false-dedup."""
        self._seed_generic_pjob(tmp_path, "import sys; sys.stdin.read(); print('ok')\n")
        executor = PJobExecutor()

        ov1 = Overrides(
            variable_values={
                "thread_key": "webhook:topic:ops-alerts:inc-42",
                "trigger_event_id": "evt_001",
            }
        )
        res1 = executor.execute("generic-job", overrides=ov1, execution_id="run-ev1")
        assert res1.status == ExecutionStatus.SUCCESS
        ExecutionHistory().update_runtime_state("generic-job", "run-ev1", status="success")

        # Same thread_key + same trigger_event_id is deduplicated
        res_dup = executor.execute("generic-job", overrides=ov1, execution_id="run-ev1-dup")
        assert res_dup.status == ExecutionStatus.SKIPPED
        assert "dedup:" in res_dup.stderr

        # Same thread_key + NEW trigger_event_id must execute cleanly
        ov2 = Overrides(
            variable_values={
                "thread_key": "webhook:topic:ops-alerts:inc-42",
                "trigger_event_id": "evt_002",
            }
        )
        res2 = executor.execute("generic-job", overrides=ov2, execution_id="run-ev2")
        assert res2.status == ExecutionStatus.SUCCESS

    def test_executor_scrubs_inherited_webhook_secret_from_agent_env(
        self, isolated_zima_home, tmp_path, monkeypatch
    ):
        """Gateway-only ZIMA_WEBHOOK_SECRET must never leak implicitly into agent subprocesses."""
        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "gateway-top-secret")
        self._seed_generic_pjob(
            tmp_path,
            "import os, sys; sys.stdin.read(); print('SECRET=' + os.environ.get('ZIMA_WEBHOOK_SECRET', 'ABSENT'))\n",
            code="env-check-job",
        )
        executor = PJobExecutor()
        res = executor.execute("env-check-job", execution_id="env-1")
        assert res.status == ExecutionStatus.SUCCESS
        assert "SECRET=ABSENT" in res.stdout
        assert "gateway-top-secret" not in res.stdout

        # Explicit operator override still takes precedence if intentionally set
        res_override = executor.execute(
            "env-check-job",
            overrides=Overrides(env_vars={"ZIMA_WEBHOOK_SECRET": "explicit-override"}),
            dedup_off=True,
            execution_id="env-2",
        )
        assert res_override.status == ExecutionStatus.SUCCESS
        assert "SECRET=explicit-override" in res_override.stdout
