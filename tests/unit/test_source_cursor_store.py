"""Unit tests for SQLite WAL SourceCursorStore (`source_cursors`, #350)."""

from __future__ import annotations

import sqlite3

import pytest

from zima.sources.cursor_store import SourceCursorStore


class TestSourceCursorStore:
    def test_read_only_zero_create_and_blocks_writes(self, tmp_path):
        db_path = tmp_path / "events.db"
        ro = SourceCursorStore(db_path=db_path, read_only=True)
        assert ro.get("jira-ops") is None
        assert ro.list_all() == []
        assert not db_path.exists()

        with pytest.raises(RuntimeError, match="read-only"):
            ro.record_success("jira-ops", cursor="c1")
        with pytest.raises(RuntimeError, match="read-only"):
            ro.record_error("jira-ops", error="boom")
        with pytest.raises(RuntimeError, match="read-only"):
            ro.set_cursor("jira-ops", "c1")

    def test_record_success_error_and_set_cursor_lifecycle(self, tmp_path):
        db_path = tmp_path / "events.db"
        store = SourceCursorStore(db_path=db_path)

        # First error before any cursor exists
        r1 = store.record_error(
            "jira-ops",
            error="connection timeout",
            next_poll_at="2026-12-27T10:00:05Z",
        )
        assert r1.cursor is None
        assert r1.consecutive_errors == 1
        assert r1.last_error == "connection timeout"
        assert r1.last_success_at is None
        assert r1.next_poll_at == "2026-12-27T10:00:05.000000Z"

        # Success advances cursor and clears error state
        r2 = store.record_success(
            "jira-ops",
            cursor="offset:42",
            next_poll_at="2026-12-27T10:00:35Z",
        )
        assert r2.cursor == "offset:42"
        assert r2.consecutive_errors == 0
        assert r2.last_error == ""
        assert r2.last_success_at is not None

        # Subsequent error preserves cursor=offset:42 and increments errors
        r3 = store.record_error("jira-ops", error="http 503")
        assert r3.cursor == "offset:42"
        assert r3.consecutive_errors == 1
        assert r3.last_error == "http 503"
        assert r3.last_success_at == r2.last_success_at

        r4 = store.record_error("jira-ops", error="http 503 again")
        assert r4.cursor == "offset:42"
        assert r4.consecutive_errors == 2

        # Success with cursor_provided=False preserves existing cursor
        r5 = store.record_success("jira-ops", cursor=None, cursor_provided=False)
        assert r5.cursor == "offset:42"
        assert r5.consecutive_errors == 0
        assert r5.last_error == ""

        # Administrative reset clears cursor and errors
        r6 = store.set_cursor("jira-ops", None)
        assert r6.cursor is None
        assert r6.consecutive_errors == 0
        assert r6.last_error == ""

    def test_migrates_legacy_four_column_source_cursors_table(self, tmp_path):
        db_path = tmp_path / "events.db"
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
                ("legacy-pull", "cur-7", "2026-12-27T01:00:00Z", "old err"),
            )

        # Read-only tolerates legacy 4-column schema without altering DB
        ro = SourceCursorStore(db_path=db_path, read_only=True)
        rec_ro = ro.get("legacy-pull")
        assert rec_ro is not None
        assert rec_ro.cursor == "cur-7"
        assert rec_ro.consecutive_errors == 0
        assert rec_ro.last_error == "old err"

        # Writable open safely migrates missing columns preserving existing row
        rw = SourceCursorStore(db_path=db_path)
        rec_after = rw.get("legacy-pull")
        assert rec_after is not None
        assert rec_after.cursor == "cur-7"
        updated = rw.record_success("legacy-pull", cursor="cur-8")
        assert updated.cursor == "cur-8"
        assert updated.consecutive_errors == 0
