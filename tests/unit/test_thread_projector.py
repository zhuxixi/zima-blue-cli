"""Unit tests for read-only ThreadProjector (#320)."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from zima.events.envelope import EventEnvelope
from zima.events.ledger import EventLedger
from zima.projection.projector import (
    DEFAULT_MAX_BYTES,
    ThreadProjector,
    redact_string,
    redact_value,
    truncate_utf8_bytes,
)


def _make_event(
    *,
    event_id: str,
    thread_key: str = "github:pr:owner/repo#42",
    source: str = "github",
    event_type: str = "pr.review_requested",
    actor: str = "alice",
    occurred_at: str = "2026-12-25T10:00:00.000000Z",
    received_at: str = "2026-12-25T10:00:01.000000Z",
    payload: dict | None = None,
) -> EventEnvelope:
    return EventEnvelope(
        event_id=event_id,
        source=source,
        event_type=event_type,
        thread_key=thread_key,
        actor=actor,
        idempotency_key=f"idem:{event_id}",
        occurred_at=occurred_at,
        received_at=received_at,
        payload=payload if payload is not None else {"repo": "owner/repo", "pr_number": 42},
        raw_payload={"raw": event_id},
    )


class TestRedactionAndTruncation:
    def test_truncate_utf8_bytes_preserves_multibyte_boundaries(self):
        text = "你好世界🚀测试文本"
        for limit in range(0, len(text.encode("utf-8")) + 3):
            out = truncate_utf8_bytes(text, limit)
            encoded = out.encode("utf-8")
            assert len(encoded) <= limit
            assert encoded.decode("utf-8") == out

    def test_redact_string_masks_common_tokens(self):
        sample = (
            "ghp_1234567890abcdefghijklmnop "
            "github_pat_1234567890_abcdefghijklmnop "
            "sk-proj_1234567890abcdef "
            "Bearer eyJhbGciOiJIUzI1NiJ9.abcdef "
            "api_key=supersecretvalue999"
        )
        cleaned = redact_string(sample)
        assert "ghp_" not in cleaned
        assert "github_pat_" not in cleaned
        assert "sk-proj_" not in cleaned
        assert "eyJhbGci" not in cleaned
        assert "supersecretvalue999" not in cleaned
        assert "[REDACTED]" in cleaned

    def test_redact_value_recursive_keys_and_inline_secrets(self):
        payload = {
            "repo": "owner/repo",
            "api_token": "plain-token",
            "X-Api-Key": "hyphen-secret",
            "nested": {
                "private_key": "-----BEGIN KEY-----",
                "authorization": "Bearer abcdef1234567890",
                "notes": [
                    "clean note",
                    "leaked ghp_abcdefghijklmnopqrstuvwxyz1234 here",
                ],
            },
        }
        redacted = redact_value(payload)
        assert redacted["repo"] == "owner/repo"
        assert redacted["api_token"] == "[REDACTED]"
        assert redacted["X-Api-Key"] == "[REDACTED]"
        assert redacted["nested"]["private_key"] == "[REDACTED]"
        assert redacted["nested"]["authorization"] == "[REDACTED]"
        assert redacted["nested"]["notes"][0] == "clean note"
        assert "ghp_" not in redacted["nested"]["notes"][1]
        assert "[REDACTED]" in redacted["nested"]["notes"][1]


class TestThreadProjector:
    def test_missing_db_returns_empty_projection_without_creating_db(self, tmp_path: Path):
        db_path = tmp_path / "nonexistent" / "events.db"
        projector = ThreadProjector(db_path=db_path)

        proj = projector.project_thread("github:pr:owner/repo#1")
        assert not db_path.exists()
        assert not db_path.parent.exists()
        assert proj.total_events == 0
        assert proj.included_events == 0
        assert proj.omitted_events == 0
        assert proj.truncated is False
        assert proj.json_data["events"] == []
        assert "No normalized events recorded" in proj.markdown

    def test_chronological_order_and_thread_isolation(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        ev2 = _make_event(
            event_id="ev-2",
            event_type="pr.synchronize",
            received_at="2026-12-25T10:02:00.000000Z",
            occurred_at="2026-12-25T10:02:00.000000Z",
            payload={"step": 2, "secret_token": "should-hide"},
        )
        ev_other = _make_event(
            event_id="ev-other",
            thread_key="github:pr:owner/repo#99",
            received_at="2026-12-25T10:01:30.000000Z",
            payload={"step": "other"},
        )
        ev1 = _make_event(
            event_id="ev-1",
            event_type="pr.opened",
            received_at="2026-12-25T10:01:00.000000Z",
            occurred_at="2026-12-25T10:01:00.000000Z",
            payload={"step": 1},
        )
        ev3 = _make_event(
            event_id="ev-3",
            event_type="pr.review_requested",
            received_at="2026-12-25T10:03:00.000000Z",
            occurred_at="2026-12-25T10:03:00.000000Z",
            payload={"step": 3},
        )
        for ev in (ev2, ev_other, ev1, ev3):
            ledger.record(ev)

        projector = ThreadProjector(db_path=db_path)
        proj = projector.project_thread("github:pr:owner/repo#42")

        assert proj.total_events == 3
        assert proj.included_events == 3
        assert proj.omitted_events == 0
        assert proj.truncated is False
        assert proj.latest_event_id == "ev-3"

        ids = [e["event_id"] for e in proj.json_data["events"]]
        assert ids == ["ev-1", "ev-2", "ev-3"]
        assert (
            proj.markdown.index("## pr.opened (`ev-1`)")
            < proj.markdown.index("## pr.synchronize (`ev-2`)")
            < proj.markdown.index("## pr.review_requested (`ev-3`)")
        )
        assert "ev-other" not in proj.markdown
        assert "should-hide" not in proj.markdown
        assert "should-hide" not in proj.json_text
        assert "[REDACTED]" in proj.markdown
        assert "ev-3`)[LATEST/TRIGGER]" not in proj.markdown
        assert "[LATEST/TRIGGER]" in proj.markdown

    def test_idempotent_byte_for_byte_replay(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        for i in range(1, 5):
            ledger.record(
                _make_event(
                    event_id=f"ev-{i}",
                    received_at=f"2026-12-25T10:0{i}:00.000000Z",
                    payload={"idx": i, "text": f"事件内容-{i}"},
                )
            )

        projector = ThreadProjector(db_path=db_path)
        p1 = projector.project_thread("github:pr:owner/repo#42")
        p2 = projector.project_thread("github:pr:owner/repo#42")

        assert p1.markdown == p2.markdown
        assert p1.json_text == p2.json_text
        assert p1.markdown.encode("utf-8") == p2.markdown.encode("utf-8")
        assert p1.json_text.encode("utf-8") == p2.json_text.encode("utf-8")

        out_dir_a = tmp_path / "out_a"
        out_dir_b = tmp_path / "out_b"
        md_a, json_a = p1.write_to_dir(out_dir_a)
        md_b, json_b = p2.write_to_dir(out_dir_b)
        assert md_a.read_bytes() == md_b.read_bytes()
        assert json_a.read_bytes() == json_b.read_bytes()

    def test_utf8_byte_cap_preserves_latest_and_valid_utf8_for_cjk_and_emoji(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        for i in range(1, 7):
            ledger.record(
                _make_event(
                    event_id=f"ev-{i}",
                    received_at=f"2026-12-25T10:0{i}:00.000000Z",
                    payload={"idx": i, "body": ("中文内容🚀测试" * 40)},
                )
            )

        projector = ThreadProjector(db_path=db_path)
        cap = 900
        proj = projector.project_thread("github:pr:owner/repo#42", max_bytes=cap)

        md_bytes = proj.markdown.encode("utf-8")
        assert len(md_bytes) <= cap
        assert md_bytes.decode("utf-8") == proj.markdown
        assert proj.truncated is True
        assert proj.included_events >= 1
        assert proj.omitted_events == proj.total_events - proj.included_events
        assert proj.json_data["events"][-1]["event_id"] == "ev-6"
        assert "ev-6" in proj.markdown
        assert "older event(s) omitted" in proj.markdown
        # JSON output remains valid parseable JSON.
        parsed = json.loads(proj.json_text)
        assert parsed["truncated"] is True
        assert parsed["trigger_event_id"] == "ev-6"

    def test_utf8_byte_cap_packs_multiple_recent_events_and_honors_explicit_trigger(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        for i in range(1, 6):
            ledger.record(
                _make_event(
                    event_id=f"ev-{i}",
                    received_at=f"2026-12-25T10:0{i}:00.000000Z",
                    payload={"idx": i, "msg": f"event-body-{i}-" + ("abc" * 20)},
                )
            )

        projector = ThreadProjector(db_path=db_path)
        # Budget large enough for header + ~2-3 events, smaller than all 5 events.
        proj = projector.project_thread(
            "github:pr:owner/repo#42",
            max_bytes=1200,
            trigger_event_id="ev-4",
        )
        assert len(proj.markdown.encode("utf-8")) <= 1200
        assert proj.truncated is True
        assert 2 <= proj.included_events < 5
        assert proj.latest_event_id == "ev-4"
        ids = [e["event_id"] for e in proj.json_data["events"]]
        assert "ev-4" in ids
        assert "ev-5" in ids
        assert "ev-1" not in ids
        # Chronological order preserved among retained events.
        assert ids == sorted(ids)

    def test_single_oversized_trigger_event_still_honors_max_bytes(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        ledger.record(
            _make_event(
                event_id="ev-huge",
                payload={"summary": "汉字🎉" * 500},
            )
        )

        projector = ThreadProjector(db_path=db_path)
        cap = 450
        proj = projector.project_thread("github:pr:owner/repo#42", max_bytes=cap)
        assert len(proj.markdown.encode("utf-8")) <= cap
        assert proj.truncated is True
        assert proj.included_events == 1
        assert "ev-huge" in proj.markdown

    def test_max_events_limit_keeps_newest_events(self, tmp_path: Path):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        for i in range(1, 6):
            ledger.record(
                _make_event(
                    event_id=f"ev-{i}",
                    received_at=f"2026-12-25T10:0{i}:00.000000Z",
                )
            )

        projector = ThreadProjector(db_path=db_path)
        proj = projector.project_thread("github:pr:owner/repo#42", max_events=2)
        assert proj.total_events == 5
        assert proj.included_events == 2
        assert proj.omitted_events == 3
        assert proj.truncated is True
        assert [e["event_id"] for e in proj.json_data["events"]] == ["ev-4", "ev-5"]

    def test_explicit_trigger_outside_max_events_window_is_fetched_and_preserved(
        self, tmp_path: Path
    ):
        db_path = tmp_path / "events.db"
        ledger = EventLedger(db_path=db_path)
        for i in range(1, 5):
            ledger.record(
                _make_event(
                    event_id=f"ev-{i}",
                    received_at=f"2026-12-25T10:0{i}:00.000000Z",
                    payload={"idx": i},
                )
            )

        projector = ThreadProjector(db_path=db_path)
        proj = projector.project_thread(
            "github:pr:owner/repo#42",
            max_events=2,
            trigger_event_id="ev-1",
        )
        assert proj.total_events == 4
        assert proj.included_events == 2
        assert proj.omitted_events == 2
        assert proj.truncated is True
        assert proj.latest_event_id == "ev-1"
        assert proj.json_data["trigger_event_id"] == "ev-1"
        assert proj.json_data["trigger_not_found"] is False
        assert [e["event_id"] for e in proj.json_data["events"]] == ["ev-1", "ev-4"]
        assert "## pr.review_requested (`ev-1`) [LATEST/TRIGGER]" in proj.markdown
        assert "## pr.review_requested (`ev-4`) [LATEST/TRIGGER]" not in proj.markdown

        # max_events=1 with out-of-window trigger keeps only the requested trigger.
        proj_one = projector.project_thread(
            "github:pr:owner/repo#42",
            max_events=1,
            trigger_event_id="ev-1",
        )
        assert [e["event_id"] for e in proj_one.json_data["events"]] == ["ev-1"]
        assert proj_one.latest_event_id == "ev-1"

        # Nonexistent explicit trigger keeps caller ID and flags trigger_not_found=True.
        proj_missing = projector.project_thread(
            "github:pr:owner/repo#42",
            max_events=2,
            trigger_event_id="ev-does-not-exist",
        )
        assert proj_missing.latest_event_id == "ev-does-not-exist"
        assert proj_missing.json_data["trigger_event_id"] == "ev-does-not-exist"
        assert proj_missing.json_data["trigger_not_found"] is True
        assert "(not found in thread)" in proj_missing.markdown
        assert "[LATEST/TRIGGER]" not in proj_missing.markdown

    @pytest.mark.skipif(
        os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
        reason="POSIX read-only directory permission test",
    )
    def test_read_only_directory_db_opens_without_writes(self, tmp_path: Path):
        ro_dir = tmp_path / "ro_zima"
        ro_dir.mkdir()
        db_path = ro_dir / "events.db"
        ledger = EventLedger(db_path=db_path)
        ledger.record(_make_event(event_id="ev-ro", payload={"ok": True}))
        # Checkpoint WAL into main file so read-only dir fallback can read it cleanly.
        import sqlite3

        with sqlite3.connect(db_path) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

        db_path.chmod(stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH)
        ro_dir.chmod(stat.S_IRUSR | stat.S_IXUSR | stat.S_IRGRP | stat.S_IXGRP)
        try:
            proj = ThreadProjector(db_path=db_path).project_thread("github:pr:owner/repo#42")
            assert proj.total_events == 1
            assert proj.json_data["events"][0]["event_id"] == "ev-ro"
        finally:
            ro_dir.chmod(0o755)
            db_path.chmod(0o644)

    def test_invalid_arguments_raise_value_error(self, tmp_path: Path):
        projector = ThreadProjector(db_path=tmp_path / "events.db")
        with pytest.raises(ValueError, match="thread_key"):
            projector.project_thread("   ")
        with pytest.raises(ValueError, match="max_events"):
            projector.project_thread("github:pr:o/r#1", max_events=0)
        with pytest.raises(ValueError, match="max_events"):
            projector.project_thread("github:pr:o/r#1", max_events=True)
        with pytest.raises(ValueError, match="max_bytes"):
            projector.project_thread("github:pr:o/r#1", max_bytes=100)
        with pytest.raises(ValueError, match="max_bytes"):
            projector.project_thread("github:pr:o/r#1", max_bytes=DEFAULT_MAX_BYTES * 100)
