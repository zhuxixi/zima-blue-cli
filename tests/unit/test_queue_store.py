"""Unit tests for persistent SQLite WAL DispatchQueueStore (#317)."""

from __future__ import annotations

import os
import sqlite3
import stat
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from zima.events.ledger import EventLedger
from zima.queue.store import (
    DEFAULT_MAX_ATTEMPTS,
    DispatchQueueStore,
)
from zima.serve.process import _build_child_argv
from zima.serve.runtime import GatewayConfig, validate_gateway_config
from zima.webhook.server import PjobRoute


class TestDispatchQueueStoreLifecycle:
    def test_enqueue_claim_and_mark_done(self, tmp_path):
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        task = store.enqueue(
            thread_key="github:pr:owner/repo#42",
            pjob_code="zima-cr",
            variables={"repo": "owner/repo", "pr_number": "42"},
            event_id="evt_abc123",
        )
        assert task.status == "pending"
        assert task.attempts == 0
        assert task.max_attempts == DEFAULT_MAX_ATTEMPTS
        assert task.variables == {"repo": "owner/repo", "pr_number": "42"}

        claimed = store.claim_next_batch(max_concurrency=2)
        assert len(claimed) == 1
        assert claimed[0].task_id == task.task_id
        assert claimed[0].status == "running"
        assert claimed[0].attempts == 1
        assert claimed[0].started_at is not None

        assert store.set_running_pid(task.task_id, 12345, execution_id="exec01") is True
        fetched = store.get_task(task.task_id)
        assert fetched is not None
        assert fetched.pid == 12345
        assert fetched.execution_id == "exec01"

        assert store.mark_done(task.task_id) is True
        done_task = store.get_task(task.task_id)
        assert done_task is not None
        assert done_task.status == "done"
        assert done_task.finished_at is not None

        stats = store.get_stats()
        assert stats.done == 1
        assert stats.running == 0
        assert stats.total == 1

    def test_claim_enforces_per_thread_exclusion_and_global_limit(self, tmp_path):
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        t1_a = store.enqueue(thread_key="github:pr:o/r#1", pjob_code="cr")
        t1_b = store.enqueue(thread_key="github:pr:o/r#1", pjob_code="cr")
        t2 = store.enqueue(thread_key="github:pr:o/r#2", pjob_code="cr")
        t3 = store.enqueue(thread_key="github:pr:o/r#3", pjob_code="cr")

        # Global cap = 2: claims t1_a and t2 (skips t1_b because thread #1 is now running, stops at 2).
        batch1 = store.claim_next_batch(max_concurrency=2)
        assert [t.task_id for t in batch1] == [t1_a.task_id, t2.task_id]

        # Already at cap = 2 -> claims nothing.
        assert store.claim_next_batch(max_concurrency=2) == []

        # Finish t2 -> slot opens, claims t3 (still cannot claim t1_b while t1_a is running).
        assert store.mark_done(t2.task_id) is True
        batch2 = store.claim_next_batch(max_concurrency=2)
        assert [t.task_id for t in batch2] == [t3.task_id]

        # Finish t1_a -> thread #1 lock released -> t1_b can now be claimed.
        assert store.mark_done(t1_a.task_id) is True
        batch3 = store.claim_next_batch(max_concurrency=2)
        assert [t.task_id for t in batch3] == [t1_b.task_id]

    def test_sqlite_partial_unique_index_blocks_two_running_same_thread(self, tmp_path):
        db_path = tmp_path / "events.db"
        store = DispatchQueueStore(db_path=db_path)
        t1 = store.enqueue(thread_key="github:pr:o/r#7", pjob_code="cr")
        t2 = store.enqueue(thread_key="github:pr:o/r#7", pjob_code="cr")
        store.claim_next_batch(max_concurrency=2)
        assert store.get_task(t1.task_id).status == "running"  # type: ignore[union-attr]

        with closing(sqlite3.connect(str(db_path))) as conn:
            with pytest.raises(sqlite3.IntegrityError):
                conn.execute(
                    "UPDATE dispatch_queue SET status = 'running' WHERE task_id = ?",
                    (t2.task_id,),
                )

    def test_backoff_requeue_and_dead_letter(self, tmp_path):
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        task = store.enqueue(thread_key="t:1", pjob_code="cr", max_attempts=2)

        # Attempt 1 -> transient launch failure -> pending with future next_attempt_at
        claimed1 = store.claim_next_batch(max_concurrency=1)
        assert len(claimed1) == 1 and claimed1[0].attempts == 1
        outcome1 = store.requeue_or_dead_letter(task.task_id, error="ENOENT", backoff_seconds=30.0)
        assert outcome1 == "pending"

        # Immediate claim respects backoff window (not due yet)
        assert store.claim_next_batch(max_concurrency=1) == []

        # Advance time past backoff -> Attempt 2 claimed -> exhausted -> dead_letter
        future_iso = (
            (datetime.now(timezone.utc) + timedelta(seconds=60))
            .isoformat(timespec="microseconds")
            .replace("+00:00", "Z")
        )
        claimed2 = store.claim_next_batch(max_concurrency=1, now_iso=future_iso)
        assert len(claimed2) == 1 and claimed2[0].attempts == 2
        outcome2 = store.requeue_or_dead_letter(
            task.task_id, error="ENOENT again", backoff_seconds=60.0
        )
        assert outcome2 == "dead_letter"

        final = store.get_task(task.task_id)
        assert final is not None
        assert final.status == "dead_letter"
        assert final.finished_at is not None
        assert "ENOENT again" in final.last_error

    def test_recover_stale_running_splits_dead_and_alive_pids(self, tmp_path):
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        dead_task = store.enqueue(thread_key="t:dead", pjob_code="cr")
        alive_task = store.enqueue(thread_key="t:alive", pjob_code="cr")
        nopid_task = store.enqueue(thread_key="t:nopid", pjob_code="cr")
        store.claim_next_batch(max_concurrency=3)
        store.set_running_pid(dead_task.task_id, 99999991)
        store.set_running_pid(alive_task.task_id, os.getpid())
        # nopid_task intentionally left with pid=None (crashed before PID persisted)

        recovered, still_alive = store.recover_stale_running(
            is_pid_alive=lambda pid: pid == os.getpid()
        )
        assert {t.task_id for t in recovered} == {dead_task.task_id, nopid_task.task_id}
        assert [t.task_id for t in still_alive] == [alive_task.task_id]
        assert store.get_task(dead_task.task_id).status == "failed"  # type: ignore[union-attr]
        assert store.get_task(nopid_task.task_id).status == "failed"  # type: ignore[union-attr]
        assert store.get_task(alive_task.task_id).status == "running"  # type: ignore[union-attr]

    def test_validation_rejects_bad_inputs(self, tmp_path):
        store = DispatchQueueStore(db_path=tmp_path / "events.db")
        with pytest.raises(ValueError):
            store.enqueue(thread_key="", pjob_code="cr")
        with pytest.raises(ValueError):
            store.enqueue(thread_key="t:1\n", pjob_code="cr")
        with pytest.raises(ValueError):
            store.enqueue(thread_key="t:1", pjob_code="cr", max_attempts=0)
        with pytest.raises(ValueError):
            store.enqueue(thread_key="t:1", pjob_code="cr", max_attempts=True)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            store.claim_next_batch(max_concurrency=0)
        with pytest.raises(ValueError):
            store.list_tasks(status="invalid")
        with pytest.raises(ValueError):
            store.list_tasks(limit=0)


class TestDispatchQueueStoreReadOnly:
    def test_readonly_missing_db_returns_empty_without_creating_file(self, tmp_path):
        db_path = tmp_path / "missing.db"
        ro = DispatchQueueStore(db_path=db_path, read_only=True)
        assert ro.get_stats().total == 0
        assert ro.list_tasks() == []
        assert ro.get_task("tsk_none") is None
        assert not db_path.exists()
        with pytest.raises(RuntimeError, match="read-only"):
            ro.enqueue(thread_key="t:1", pjob_code="cr")

    def test_readonly_on_events_db_without_queue_table_returns_empty(self, tmp_path):
        db_path = tmp_path / "events.db"
        EventLedger(db_path=db_path)  # creates events table only, no dispatch_queue table
        ro = DispatchQueueStore(db_path=db_path, read_only=True)
        assert ro.get_stats().total == 0
        assert ro.list_tasks() == []
        assert ro.get_task("tsk_none") is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX chmod 0444 read-only semantics")
    def test_readonly_works_on_chmod_0444_db(self, tmp_path):
        db_dir = tmp_path / "ro_dir"
        db_dir.mkdir()
        db_path = db_dir / "events.db"
        store = DispatchQueueStore(db_path=db_path)
        t = store.enqueue(thread_key="github:pr:o/r#1", pjob_code="cr")

        # Checkpoint WAL then lock down both file and directory as read-only
        with closing(sqlite3.connect(str(db_path))) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        os.chmod(db_path, stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        os.chmod(db_dir, stat.S_IRUSR | stat.S_IXUSR)
        try:
            ro = DispatchQueueStore(db_path=db_path, read_only=True)
            assert ro.get_stats().pending == 1
            tasks = ro.list_tasks()
            assert len(tasks) == 1 and tasks[0].task_id == t.task_id
        finally:
            os.chmod(db_dir, stat.S_IRWXU)
            os.chmod(db_path, stat.S_IRUSR | stat.S_IWUSR)


class TestGatewayMaxConcurrencyConfig:
    def test_gateway_config_validation_and_child_argv(self, tmp_path):
        bad_cfg = GatewayConfig(
            routes=[PjobRoute("zima-cr")],
            secret="s",
            max_concurrency=0,
        )
        errors = validate_gateway_config(bad_cfg)
        assert any("max-concurrency" in e for e in errors)

        bool_cfg = GatewayConfig(
            routes=[PjobRoute("zima-cr")],
            secret="s",
            max_concurrency=True,  # type: ignore[arg-type]
        )
        assert any("max-concurrency" in e for e in validate_gateway_config(bool_cfg))

        ok_cfg = GatewayConfig(
            routes=[PjobRoute("zima-cr")],
            secret="s",
            max_concurrency=3,
        )
        assert validate_gateway_config(ok_cfg) == []
        argv = _build_child_argv(ok_cfg, pid_file=tmp_path / "serve.pid")
        assert "--max-concurrency" in argv
        assert argv[argv.index("--max-concurrency") + 1] == "3"
