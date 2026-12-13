"""Unit tests for the session-finalize journey extractor (issue #279).

The script is loaded by path because `pi/` is a skill directory, not an
installable Python package. Tests cover the pure helpers plus the CLI
boundary; the real `$PI_SESSION_FILE` is never read (not reproducible).
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = _REPO_ROOT / "pi" / "session-finalize" / "scripts" / "session_journey.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("session_journey", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


journey = _load_module()


def _message(rid, role, text="", calls=(), parent=None, ts="2026-01-01T00:00:00Z"):
    content = []
    if text:
        content.append({"type": "text", "text": text})
    for name, args in calls:
        content.append({"type": "toolCall", "name": name, "arguments": args})
    record = {
        "id": rid,
        "type": "message",
        "timestamp": ts,
        "message": {"role": role, "content": content},
    }
    if parent is not None:
        record["parentId"] = parent
    return record


def test_load_records_skips_malformed_lines(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text('{"id": "a"}\nnot json\n{"id": "b"}\n', encoding="utf-8")
    records, skipped = journey.load_records(path)
    assert [record["id"] for record in records] == ["a", "b"]
    assert skipped == 1


def test_load_records_missing_and_empty(tmp_path):
    assert journey.load_records(tmp_path / "missing.jsonl") == ([], 0)
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert journey.load_records(empty) == ([], 0)


def test_select_active_branch_drops_abandoned_branch():
    records = [
        {"id": "a", "type": "session"},
        {"id": "b", "parentId": "a", "type": "message"},
        {"id": "c", "parentId": "b", "type": "message"},
        {"id": "d", "parentId": "b", "type": "message"},
    ]
    branch, fallback = journey.select_active_branch(records)
    assert [record["id"] for record in branch] == ["a", "b", "d"]
    assert fallback is False


def test_select_active_branch_broken_parent_falls_back():
    records = [
        {"id": "a", "type": "session"},
        {"id": "b", "parentId": "missing", "type": "message"},
    ]
    branch, fallback = journey.select_active_branch(records)
    assert [record["id"] for record in branch] == ["a", "b"]
    assert fallback is True


def test_select_active_branch_root_without_parent_is_normal():
    records = [{"id": "a", "type": "session"}, {"id": "b", "parentId": "a"}]
    branch, fallback = journey.select_active_branch(records)
    assert [record["id"] for record in branch] == ["a", "b"]
    assert fallback is False


def test_load_turns_keeps_only_user_and_assistant_text_and_calls():
    records = [
        {
            "id": "s",
            "type": "system",
            "message": {"role": "system", "content": [{"type": "text", "text": "rules"}]},
        },
        _message("u1", "user", "do the thing"),
        _message("a1", "assistant", "done", calls=[("write", {"path": "a.py"})]),
        {
            "id": "t",
            "type": "message",
            "message": {"role": "toolResult", "content": [{"type": "text", "text": "ok"}]},
        },
        {
            "id": "c",
            "type": "custom",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
        },
    ]
    turns = journey.load_turns(records)
    assert [turn.role for turn in turns] == ["user", "assistant"]
    assert turns[0].text == "do the thing"
    assert turns[1].tool_calls == (journey.ToolCall(name="write", target="a.py", is_write=True),)


def test_load_turns_drops_thinking_only_assistant():
    records = [
        _message("u1", "user", "hi"),
        {
            "id": "a1",
            "type": "message",
            "message": {"role": "assistant", "content": [{"type": "thinking", "text": "hmm"}]},
        },
    ]
    assert [turn.role for turn in journey.load_turns(records)] == ["user"]


def test_segment_stages_one_per_user_turn():
    turns = journey.load_turns(
        [
            _message("u1", "user", "first"),
            _message("a1", "assistant", "one"),
            _message("u2", "user", "second"),
            _message("a2", "assistant", "two"),
            _message("u3", "user", "third"),
        ]
    )
    stages = journey.segment_stages(turns)
    assert len(stages) == 3
    assert stages[0].user_text == "first"
    assert [turn.role for turn in stages[0].turns] == ["user", "assistant"]
    assert stages[2].user_text == "third"


def test_segment_stages_merges_shortest_adjacent_pair():
    texts = [
        "x",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
        "ten chars!",
    ]
    turns = [journey.Turn(role="user", timestamp="", text=text) for text in texts]
    stages = journey.segment_stages(turns, max_stages=8)
    assert len(stages) == 8
    assert len(stages[0].turns) == 2


def test_stage_summary_counts_tools_and_dedups_writes():
    stage = journey.Stage(
        index=1,
        user_text="ship it",
        turns=(
            journey.Turn(role="user", timestamp="", text="ship it"),
            journey.Turn(
                role="assistant",
                timestamp="",
                text="done",
                tool_calls=(
                    journey.ToolCall(name="write", target="a.py", is_write=True),
                    journey.ToolCall(name="edit", target="a.py", is_write=True),
                    journey.ToolCall(name="read", target="b.py", is_write=False),
                    journey.ToolCall(name="bash", target="pytest", is_write=False),
                ),
            ),
        ),
    )
    summary = journey.stage_summary(stage)
    assert summary["tool_counts"] == {"write": 1, "edit": 1, "read": 1, "bash": 1}
    assert summary["written_files"] == ["a.py"]
    assert summary["last_assistant_text"] == "done"


def test_render_markdown_has_three_bullets_and_truncates():
    stage = journey.Stage(
        index=1,
        user_text="x" * 200,
        turns=(journey.Turn(role="user", timestamp="", text="x" * 200),),
    )
    meta = {"user_turns": 1, "first_ts": "a", "last_ts": "b", "changed_files": 0}
    text = journey.render_markdown([stage], meta)
    bullets = [line for line in text.splitlines() if line.startswith("- ")]
    assert len(bullets) == 3
    assert all(len(line) <= 130 for line in bullets)


def test_build_journey_meta_and_stages():
    records = [
        _message("u1", "user", "one"),
        _message("a1", "assistant", "two", calls=[("write", {"path": "x.py"})]),
        _message("u2", "user", "three"),
    ]
    meta = {
        "records": 3,
        "skipped_lines": 0,
        "first_ts": "a",
        "last_ts": "b",
        "branch_fallback": False,
    }
    payload = journey.build_journey(records, meta)
    assert payload["meta"]["user_turns"] == 2
    assert payload["meta"]["changed_files"] == 1
    assert len(payload["stages"]) == 2


def test_build_journey_counts_all_writes_before_truncation():
    calls = [("write", {"path": f"f{index}.py"}) for index in range(6)]
    records = [
        _message("u1", "user", "one"),
        _message("a1", "assistant", "done", calls=calls),
    ]
    payload = journey.build_journey(records, {"records": 2})
    assert payload["meta"]["changed_files"] == 6
    assert len(payload["stages"][0]["written_files"]) == 5


def test_main_rejects_non_message_records(tmp_path):
    path = tmp_path / "only-meta.jsonl"
    path.write_text('{"type": "session", "id": "a"}\n', encoding="utf-8")
    assert journey.main(["--file", str(path)]) == 2


def test_load_records_tolerates_invalid_utf8(tmp_path):
    path = tmp_path / "bad.jsonl"
    path.write_bytes(b'{"id": "a", "type": "session"}\n\xff\xfe\n')
    records, skipped = journey.load_records(path)
    assert [record["id"] for record in records] == ["a"]
    assert skipped >= 1


def test_main_exit_codes_and_json(tmp_path, capsys):
    missing = tmp_path / "missing.jsonl"
    assert journey.main(["--file", str(missing)]) == 2
    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    assert journey.main(["--file", str(empty)]) == 2
    valid = tmp_path / "valid.jsonl"
    valid.write_text(
        json.dumps(_message("u1", "user", "hello"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    assert journey.main(["--file", str(valid), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["meta"]["user_turns"] == 1
    assert payload["stages"][0]["user_request"] == "hello"


def test_parse_timestamp_accepts_z_naive_and_rejects_garbage():
    utc = timezone.utc
    assert journey.parse_timestamp("2026-11-27T00:17:36.680Z") == datetime(
        2026, 11, 27, 0, 17, 36, 680000, tzinfo=utc
    )
    assert journey.parse_timestamp("2026-11-27T00:17:36") == datetime(
        2026, 11, 27, 0, 17, 36, tzinfo=utc
    )
    assert journey.parse_timestamp(123) is None
    assert journey.parse_timestamp("garbage") is None
    assert journey.parse_timestamp("") is None


@pytest.mark.parametrize(
    "seconds, expected",
    [
        (0, "0s"),
        (5, "5s"),
        (65, "1m05s"),
        (3600, "1h00m00s"),
        (17426, "4h50m26s"),
        (2937, "48m57s"),
        (-3, "0s"),
    ],
)
def test_humanize_seconds_format_rules(seconds, expected):
    assert journey.humanize_seconds(seconds) == expected


def _entry(rid, entry_type, ts, **extra):
    record = {"id": rid, "type": entry_type, "timestamp": ts}
    record.update(extra)
    return record


def test_compute_time_stats_wall_active_user_bounds_and_custom_excluded():
    t0 = "2026-11-27T00:00:00Z"
    records = [
        _entry("m0", "model_change", t0),
        _message("u1", "user", "start", ts="2026-11-27T00:00:04Z"),
        _message("a1", "assistant", "working", parent="u1", ts="2026-11-27T00:00:10Z"),
        _message("t1", "toolResult", "", parent="a1", ts="2026-11-27T00:00:30Z"),
        _entry("c1", "custom", "2026-11-27T00:01:40Z", customType="auto-rename-state"),
        _message("u2", "user", "back", ts="2026-11-27T01:00:00Z"),
        _message("a2", "assistant", "done", parent="u2", ts="2026-11-27T01:00:10Z"),
    ]
    stats = journey.compute_time_stats(records, 600)
    assert stats["first_ts"] == t0
    assert stats["last_ts"] == "2026-11-27T01:00:10Z"
    assert stats["duration_seconds"] == 3610
    assert stats["duration_human"] == "1h00m10s"
    # gaps between message events: 6 + 20 (active), 3570 (idle), 10 (active)
    assert stats["active_seconds"] == 36
    assert stats["active_human"] == "36s"
    assert stats["max_gap_seconds"] == 3570
    assert stats["max_gap_human"] == "59m30s"
    assert stats["activity_events"] == 5
    assert stats["unparsed_timestamps"] == 0
    assert stats["idle_threshold_seconds"] == 600
    assert stats["first_user_ts"] == "2026-11-27T00:00:04Z"
    assert stats["last_user_ts"] == "2026-11-27T01:00:00Z"


def test_compute_time_stats_threshold_boundary():
    at_threshold = [
        _message("u1", "user", "a", ts="2026-01-01T00:00:00Z"),
        _message("a1", "assistant", "b", parent="u1", ts="2026-01-01T00:10:00Z"),
    ]
    assert journey.compute_time_stats(at_threshold, 600)["active_seconds"] == 600
    over_threshold = [
        _message("u1", "user", "a", ts="2026-01-01T00:00:00Z"),
        _message("a1", "assistant", "b", parent="u1", ts="2026-01-01T00:10:01Z"),
    ]
    assert journey.compute_time_stats(over_threshold, 600)["active_seconds"] == 0


def test_compute_time_stats_single_message_and_empty():
    single = [_message("u1", "user", "only", ts="2026-01-01T00:00:00Z")]
    stats = journey.compute_time_stats(single, 600)
    assert stats["duration_seconds"] == 0
    assert stats["duration_human"] == "0s"
    assert stats["active_seconds"] == 0
    assert stats["max_gap_seconds"] == 0
    assert stats["activity_events"] == 1
    assert stats["first_user_ts"] == stats["last_user_ts"] == "2026-01-01T00:00:00Z"

    empty = journey.compute_time_stats([], 600)
    assert empty["first_ts"] == ""
    assert empty["last_ts"] == ""
    assert empty["duration_seconds"] == 0
    assert empty["activity_events"] == 0
    assert empty["first_user_ts"] == ""
    assert empty["last_user_ts"] == ""


def test_compute_time_stats_cross_day_and_unparseable_counted():
    records = [
        _message("u1", "user", "before midnight", ts="2026-01-01T23:59:00Z"),
        _message("x1", "assistant", "", ts="not-a-date"),
        _message("x2", "assistant", "", ts=123),
        _message("a1", "assistant", "after midnight", ts="2026-01-02T00:01:00Z"),
    ]
    stats = journey.compute_time_stats(records, 600)
    assert stats["duration_seconds"] == 120
    assert stats["active_seconds"] == 120
    assert stats["activity_events"] == 2
    assert stats["unparsed_timestamps"] == 2


def test_format_display_fixed_offset_and_utc():
    dt = datetime(2026, 11, 27, 0, 17, 36, tzinfo=timezone.utc)
    cst = timezone(timedelta(hours=8))
    assert journey.format_display(dt, cst) == "2026-11-27 08:17:36+0800"
    assert journey.format_display(dt, timezone.utc) == "2026-11-27 00:17:36+0000"


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="time.tzset() is POSIX-only")
def test_local_display_follows_tz_dst_rules(monkeypatch):
    original = os.environ.get("TZ")
    try:
        # POSIX rule: EST (UTC-5) in winter, EDT (UTC-4) from the 2nd Sunday of
        # March to the 1st Sunday of November.
        monkeypatch.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")
        time.tzset()
        assert journey.resolve_tz("local") is None
        winter = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
        summer = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)
        assert journey.format_display(winter, None) == "2026-01-15 07:00:00-0500"
        assert journey.format_display(summer, None) == "2026-07-15 08:00:00-0400"
        assert journey.display_timestamp("2026-07-15T12:00:00Z", None) == (
            "2026-07-15 08:00:00-0400"
        )
    finally:
        if original is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = original
        time.tzset()
    assert journey.resolve_tz("utc") is timezone.utc


def test_display_timestamp_tolerates_unparseable():
    cst = timezone(timedelta(hours=8))
    assert journey.display_timestamp("a", cst) == "a"
    assert journey.display_timestamp("", cst) == ""
    assert journey.display_timestamp("2026-11-27T00:17:36Z", cst) == "2026-11-27 08:17:36+0800"


def _write_session(path, records):
    path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n",
        encoding="utf-8",
    )


def test_render_markdown_first_line_uses_human_durations_and_display():
    stage = journey.Stage(index=1, user_text="x", turns=(journey.Turn("user", "", "x"),))
    meta = {
        "user_turns": 1,
        "changed_files": 0,
        "duration_human": "4h50m26s",
        "active_human": "48m57s",
        "first_ts": "2026-11-27T00:17:36.680Z",
        "last_ts": "2026-11-27T05:08:02.833Z",
        "first_ts_display": "2026-11-27 08:17:36+0800",
        "last_ts_display": "2026-11-27 13:08:02+0800",
    }
    first_line = journey.render_markdown([stage], meta).splitlines()[0]
    assert "跨 4h50m26s（活跃 48m57s）" in first_line
    assert "2026-11-27 08:17:36+0800 → 2026-11-27 13:08:02+0800" in first_line


def test_render_markdown_accepts_legacy_meta():
    stage = journey.Stage(index=1, user_text="x", turns=(journey.Turn("user", "", "x"),))
    meta = {"user_turns": 1, "first_ts": "a", "last_ts": "b", "changed_files": 0}
    first_line = journey.render_markdown([stage], meta).splitlines()[0]
    assert "跨 ?（活跃 ?）" in first_line
    assert "a → b" in first_line


def _three_turn_session():
    return [
        _message("u1", "user", "hello", ts="2026-11-27T00:17:40Z"),
        _message("a1", "assistant", "hi", parent="u1", ts="2026-11-27T00:17:50Z"),
        _message("u2", "user", "again", parent="a1", ts="2026-11-27T01:17:50Z"),
    ]


def test_main_json_meta_time_fields_default_local(tmp_path, capsys):
    path = tmp_path / "session.jsonl"
    _write_session(path, _three_turn_session())
    assert journey.main(["--file", str(path), "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)["meta"]
    assert meta["first_ts"] == "2026-11-27T00:17:40Z"
    assert meta["last_ts"] == "2026-11-27T01:17:50Z"
    assert meta["duration_seconds"] == 3610
    assert meta["duration_human"] == "1h00m10s"
    assert meta["active_seconds"] == 10
    assert meta["active_human"] == "10s"
    assert meta["max_gap_seconds"] == 3600
    assert meta["activity_events"] == 3
    assert meta["unparsed_timestamps"] == 0
    assert meta["first_user_ts"] == "2026-11-27T00:17:40Z"
    assert meta["last_user_ts"] == "2026-11-27T01:17:50Z"
    assert meta["tz"] == "local"
    assert meta["idle_threshold_seconds"] == 600
    # local display depends on the host zone, so derive the expectation the same way
    expected_first = journey.format_display(
        datetime(2026, 11, 27, 0, 17, 40, tzinfo=timezone.utc), journey.resolve_tz("local")
    )
    assert meta["first_ts_display"] == expected_first
    assert meta["user_turns"] == 2
    assert meta["branch_fallback"] is False


def test_main_tz_utc_and_idle_threshold_flags(tmp_path, capsys):
    path = tmp_path / "session.jsonl"
    _write_session(path, _three_turn_session())
    assert journey.main(["--file", str(path), "--json", "--tz", "utc"]) == 0
    meta = json.loads(capsys.readouterr().out)["meta"]
    assert meta["first_ts_display"] == "2026-11-27 00:17:40+0000"
    assert meta["last_ts_display"] == "2026-11-27 01:17:50+0000"
    assert meta["tz"] == "utc"
    assert journey.main(["--file", str(path), "--json", "--idle-threshold", "3600"]) == 0
    meta = json.loads(capsys.readouterr().out)["meta"]
    assert meta["active_seconds"] == 3610
    assert meta["idle_threshold_seconds"] == 3600


def test_main_rejects_invalid_idle_threshold_and_tz(tmp_path):
    path = tmp_path / "session.jsonl"
    _write_session(path, [_message("u1", "user", "hello")])
    for argv in (
        ["--idle-threshold", "0"],
        ["--idle-threshold", "-5"],
        ["--tz", "mars"],
    ):
        with pytest.raises(SystemExit) as exc:
            journey.main(["--file", str(path), "--json", *argv])
        assert exc.value.code == 2


def test_main_branch_fallback_stats_use_full_records(tmp_path, capsys):
    path = tmp_path / "session.jsonl"
    # Topology pinned (spec §3.3): X is a disconnected root placed first; the LAST
    # record B's parent chain B -> A -> o -> "missing" triggers the fallback, and
    # the stats must then span ALL records (incl. X), not just the B/A/o chain.
    _write_session(
        path,
        [
            _message("X", "user", "off-chain", ts="2026-11-26T23:00:00Z"),
            _message("o", "user", "orphan", parent="missing", ts="2026-11-27T00:00:00Z"),
            _message("A", "assistant", "a", parent="o", ts="2026-11-27T00:10:00Z"),
            _message("B", "user", "b", parent="A", ts="2026-11-27T00:20:00Z"),
        ],
    )
    assert journey.main(["--file", str(path), "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)["meta"]
    assert meta["branch_fallback"] is True
    assert meta["activity_events"] == 4
    assert meta["duration_seconds"] == 4800
    assert meta["first_ts"] == "2026-11-26T23:00:00Z"


def _agy_user(step_index, prompt, ts="2026-12-13T12:00:00Z", wrapped=True):
    content = (
        f"<USER_REQUEST>\n{prompt}\n</USER_REQUEST>\n"
        "<ADDITIONAL_METADATA>\nlocal time\n</ADDITIONAL_METADATA>"
        if wrapped
        else prompt
    )
    return {
        "step_index": step_index,
        "source": "USER_EXPLICIT",
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": ts,
        "content": content,
    }


def _agy_planner(
    step_index,
    content="",
    tool_calls=(),
    model="gemini-4-neon-high",
    ts="2026-12-13T12:00:05Z",
    thinking=None,
):
    record = {
        "step_index": step_index,
        "source": "MODEL",
        "type": "PLANNER_RESPONSE",
        "status": "DONE",
        "created_at": ts,
        "model": model,
    }
    if content:
        record["content"] = content
    if tool_calls:
        record["tool_calls"] = [
            {
                "name": name,
                "args": {k: json.dumps(v) if isinstance(v, str) else v for k, v in args.items()},
            }
            for name, args in tool_calls
        ]
    if thinking is not None:
        record["thinking"] = thinking
    return record


def _agy_generic(step_index, content="OK", ts="2026-12-13T12:00:08Z"):
    return {
        "step_index": step_index,
        "source": "MODEL",
        "type": "GENERIC",
        "status": "DONE",
        "created_at": ts,
        "content": content,
    }


def test_detect_format_distinguishes_pi_and_antigravity():
    assert journey.detect_format([_message("u1", "user", "hi")]) == "pi"
    assert journey.detect_format([_agy_user(0, "hi")]) == "antigravity"
    assert journey.detect_format([_agy_generic(0, "ok")]) == "antigravity"
    assert journey.detect_format([]) == "pi"


def test_decode_arg_str_unwraps_json_encoded_string_and_keeps_plain():
    assert journey._decode_arg_str('"/tmp/a.py"') == "/tmp/a.py"
    assert journey._decode_arg_str('"/tmp/with \\"quote\\".py"') == '/tmp/with "quote".py'
    assert journey._decode_arg_str("/tmp/plain.py") == "/tmp/plain.py"
    assert journey._decode_arg_str('"unclosed') == '"unclosed'
    assert journey._decode_arg_str(123) == ""


def test_extract_antigravity_user_text_strips_wrapper_tags():
    wrapped = "<USER_REQUEST>\n修复 bug #296\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x</ADDITIONAL_METADATA>"
    assert journey._extract_antigravity_user_text(wrapped) == "修复 bug #296"
    assert journey._extract_antigravity_user_text("  plain prompt  ") == "plain prompt"
    assert journey._extract_antigravity_user_text(None) == ""


def test_antigravity_load_turns_tools_and_thinking_filter():
    records = [
        _agy_user(0, "实现 Antigravity 解析"),
        _agy_planner(1, thinking="internal thought only"),
        _agy_planner(
            2,
            tool_calls=[
                ("read_file", {"Path": "/repo/a.py"}),
                ("edit_file", {"Path": "/repo/a.py"}),
                ("write_file", {"Path": "/repo/b.py"}),
                ("run_command", {"CommandLine": "pytest"}),
            ],
        ),
        _agy_generic(3, "37 passed"),
        _agy_planner(4, content="全部通过。"),
    ]
    turns = journey.load_turns(records)
    assert [turn.role for turn in turns] == ["user", "assistant", "assistant"]
    assert turns[0].text == "实现 Antigravity 解析"
    assert turns[1].tool_calls == (
        journey.ToolCall(name="read_file", target="/repo/a.py", is_write=False),
        journey.ToolCall(name="edit_file", target="/repo/a.py", is_write=True),
        journey.ToolCall(name="write_file", target="/repo/b.py", is_write=True),
        journey.ToolCall(name="run_command", target="pytest", is_write=False),
    )
    assert turns[2].text == "全部通过。"


def test_antigravity_main_json_meta_time_stats_and_model(tmp_path, capsys):
    path = tmp_path / "transcript.jsonl"
    records = [
        _agy_user(0, "第一轮调研", ts="2026-12-13T12:00:00Z"),
        _agy_planner(
            1,
            tool_calls=[("write_file", {"Path": "/repo/x.py"})],
            model="gemini-4-neon-high",
            ts="2026-12-13T12:00:10Z",
        ),
        _agy_generic(2, "Created file.", ts="2026-12-13T12:00:20Z"),
        _agy_planner(3, content="调研完成", model="gemini-4-neon-high", ts="2026-12-13T12:00:30Z"),
        _agy_user(4, "继续第二轮", ts="2026-12-13T13:00:30Z"),
        _agy_planner(5, content="第二轮结束", model="gemini-4-pro", ts="2026-12-13T13:00:45Z"),
    ]
    _write_session(path, records)
    assert journey.main(["--file", str(path), "--json", "--tz", "utc"]) == 0
    payload = json.loads(capsys.readouterr().out)
    meta = payload["meta"]
    assert meta["format"] == "antigravity"
    assert meta["agent_model"] == "gemini-4-pro"
    assert meta["branch_fallback"] is False
    assert meta["user_turns"] == 2
    assert meta["changed_files"] == 1
    assert meta["duration_seconds"] == 3645
    assert meta["duration_human"] == "1h00m45s"
    # Active gaps: 10 + 10 + 10 = 30s, then 3600s idle (>600s), then 15s active => 45s
    assert meta["active_seconds"] == 45
    assert meta["active_human"] == "45s"
    assert meta["max_gap_seconds"] == 3600
    assert meta["activity_events"] == 6
    assert meta["first_ts_display"] == "2026-12-13 12:00:00+0000"
    assert meta["last_ts_display"] == "2026-12-13 13:00:45+0000"
    assert payload["stages"][0]["written_files"] == ["/repo/x.py"]
    assert payload["stages"][0]["user_request"] == "第一轮调研"


def test_antigravity_explicit_format_and_empty_conversational_rejected(tmp_path):
    only_generic = tmp_path / "only-generic.jsonl"
    _write_session(only_generic, [_agy_generic(0, "ok")])
    assert journey.main(["--file", str(only_generic), "--format", "antigravity"]) == 2
    pi_file = tmp_path / "pi.jsonl"
    _write_session(pi_file, [_message("u1", "user", "hi")])
    assert journey.main(["--file", str(pi_file), "--format", "antigravity"]) == 2


def test_antigravity_stage_refs_and_offline_gh_titles(tmp_path, capsys):
    path = tmp_path / "transcript-refs.jsonl"
    records = [
        _agy_user(
            0, "检查 zhuxixi/zima-blue-cli#296 并确认 PR #298 状态", ts="2026-12-13T12:00:00Z"
        ),
        _agy_planner(
            1,
            tool_calls=[
                (
                    "run_command",
                    {
                        "CommandLine": "gh issue view 296 --repo zhuxixi/zima-blue-cli --json number,title"
                    },
                ),
                (
                    "run_command",
                    {
                        "CommandLine": "gh pr view 298 --repo zhuxixi/zima-blue-cli --json number,title"
                    },
                ),
            ],
            ts="2026-12-13T12:00:05Z",
        ),
        _agy_generic(
            2,
            '{"number": 296, "title": "feat(workflow): Antigravity lightweight loop"}',
            ts="2026-12-13T12:00:06Z",
        ),
        _agy_generic(
            3,
            '{"number": 298, "title": "feat(workflow): add Antigravity loop (#296)"}',
            ts="2026-12-13T12:00:07Z",
        ),
        _agy_planner(4, content="已核对 #296 与 PR #298。", ts="2026-12-13T12:00:10Z"),
    ]
    _write_session(path, records)
    assert journey.main(["--file", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    refs = payload["stages"][0]["refs"]
    by_num = {item["number"]: item for item in refs}
    assert 296 in by_num
    assert by_num[296]["title"] == "feat(workflow): Antigravity lightweight loop"
    assert by_num[296]["repo"] == "zima-blue-cli"
    assert 298 in by_num
    assert by_num[298]["title"] == "feat(workflow): add Antigravity loop (#296)"
    assert by_num[298]["kind"] == "pr"


def test_strip_skill_blocks_removes_closed_unclosed_and_keeps_plain():
    assert journey.strip_skill_blocks('<skill name="a">#309</skill>\n#244').strip() == "#244"
    multiline = (
        '<skill name="github-issue-driven" location="/x">\nline1\n#309\nline2\n</skill>\n#244'
    )
    assert journey.strip_skill_blocks(multiline).strip() == "#244"
    multi_block = '<skill name="a">#111</skill> middle <skill name="b">\n#222\n</skill> #244'
    assert journey.strip_skill_blocks(multi_block).strip() == "middle  #244"
    unclosed = 'keep #10 <skill name="x">\nline1\n#309'
    assert journey.strip_skill_blocks(unclosed).strip() == "keep #10"
    plain = "plain text #244 without skill tags"
    assert journey.strip_skill_blocks(plain) == plain


def test_extract_text_refs_handles_urls_slugs_and_filters_noise():
    text = (
        "先看 #244，还有看#245 和 #246帮我查，范围 #2–#10，"
        "跨仓 zhuxixi/zima-blue-cli#295，"
        "PR https://github.com/o/r/pull/294，"
        "评论 https://github.com/o/r/issues/306#issuecomment-75。\n"
        "### 标题\n"
        "颜色 #0969DA 和 #fff，标识符 foo#123，实体 &#123;，行号 #L107-L109。"
    )
    refs = journey.extract_text_refs(text)
    assert [(item["number"], item["ref"], item["kind"], item["repo"]) for item in refs] == [
        (244, "#244", None, None),
        (245, "#245", None, None),
        (246, "#246", None, None),
        (2, "#2", None, None),
        (10, "#10", None, None),
        (295, "zhuxixi/zima-blue-cli#295", None, "zima-blue-cli"),
        (294, "o/r#294", "pr", "r"),
        (306, "o/r#306", "issue", "r"),
    ]

    # A GitHub URL followed by Chinese punctuation or an ASCII comma must not
    # swallow the subsequent #N ref: the URL tail is bounded to URL characters.
    punct = "https://github.com/o/r/pull/294（关联#244）"
    assert [(item["number"], item["ref"]) for item in journey.extract_text_refs(punct)] == [
        (294, "o/r#294"),
        (244, "#244"),
    ]
    comma = "https://github.com/o/r/issues/10,#20"
    assert [(item["number"], item["ref"]) for item in journey.extract_text_refs(comma)] == [
        (10, "o/r#10"),
        (20, "#20"),
    ]


def test_parse_gh_command_extracts_repo_kind_and_skips_list_or_heredoc():
    c1 = journey.parse_gh_command("cd /a/zima-blue-cli && gh issue view 244 --json title")
    assert c1["is_gh_query"] is True
    assert c1["repo"] == "zima-blue-cli"
    assert c1["kind"] == "issue"
    assert [(r["number"], r["kind"], r["repo"]) for r in c1["refs"]] == [
        (244, "issue", "zima-blue-cli")
    ]

    c2 = journey.parse_gh_command(
        "cd /a/zima-blue-cli/.pi/worktrees/issue-295-slug && gh pr view 294"
    )
    assert c2["is_gh_query"] is True
    assert c2["repo"] == "zima-blue-cli"
    assert c2["kind"] == "pr"
    assert [(r["number"], r["kind"], r["repo"]) for r in c2["refs"]] == [
        (294, "pr", "zima-blue-cli")
    ]

    c3 = journey.parse_gh_command("cd .pi/worktrees/issue-295-slug && gh pr view 294")
    assert c3["is_gh_query"] is True
    assert c3["repo"] is None
    assert [(r["number"], r["kind"], r["repo"]) for r in c3["refs"]] == [(294, "pr", None)]

    c4 = journey.parse_gh_command("gh -R o/r pr merge 294 --squash")
    assert c4["is_gh_query"] is True
    assert c4["repo"] == "r"
    assert c4["kind"] == "pr"
    assert [(r["number"], r["kind"], r["repo"]) for r in c4["refs"]] == [(294, "pr", "r")]

    c5 = journey.parse_gh_command("gh pr view 323 --repo=o/r")
    assert c5["is_gh_query"] is True
    assert c5["repo"] == "r"
    assert [(r["number"], r["kind"], r["repo"]) for r in c5["refs"]] == [(323, "pr", "r")]

    c6 = journey.parse_gh_command(
        "cd \"$WT\" && gh issue comment 244 --body-file - <<'EOF'\n#213\ngh issue view 999\nEOF"
    )
    assert c6["is_gh_query"] is True
    assert c6["repo"] is None
    assert [(r["number"], r["kind"], r["repo"]) for r in c6["refs"]] == [(244, "issue", None)]

    c7 = journey.parse_gh_command("gh issue list --limit 20")
    assert c7["is_gh_query"] is True
    assert c7["kind"] == "issue"
    assert c7["refs"] == []

    c8 = journey.parse_gh_command("echo hello")
    assert c8 == {"is_gh_query": False, "repo": None, "kind": None, "refs": []}

    # Bare owner/repo#N slugs are not GitHub URLs: they must not turn a
    # non-gh command into a gh query, nor leak into gh command refs.
    c9 = journey.parse_gh_command('git commit -m "fix zhuxixi/zima-blue-cli#295"')
    assert c9["is_gh_query"] is False
    assert c9["refs"] == []

    c10 = journey.parse_gh_command('gh issue comment 244 -b "see o/r#213"')
    assert c10["is_gh_query"] is True
    assert [(r["number"], r["kind"], r["repo"]) for r in c10["refs"]] == [(244, "issue", None)]

    # Bash here-strings (<<<) must not trigger heredoc stripping on later lines.
    c11 = journey.parse_gh_command('grep -q x <<< "hello"\ngh issue view 244 --json title')
    assert c11["is_gh_query"] is True
    assert [(r["number"], r["kind"], r["repo"]) for r in c11["refs"]] == [(244, "issue", None)]


def _tool_result(rid, call_id, text, *, tool_name="bash", is_error=False, parent=None):
    record = {
        "id": rid,
        "type": "message",
        "timestamp": "2026-01-01T00:00:05Z",
        "message": {
            "role": "toolResult",
            "toolCallId": call_id,
            "toolName": tool_name,
            "isError": is_error,
            "content": [{"type": "text", "text": text}],
        },
    }
    if parent is not None:
        record["parentId"] = parent
    return record


def _assistant_call(rid, call_id, name, arguments, *, text="", parent=None):
    content = []
    if text:
        content.append({"type": "text", "text": text})
    content.append({"type": "toolCall", "id": call_id, "name": name, "arguments": arguments})
    record = {
        "id": rid,
        "type": "message",
        "timestamp": "2026-01-01T00:00:02Z",
        "message": {"role": "assistant", "content": content},
    }
    if parent is not None:
        record["parentId"] = parent
    return record


def test_parse_gh_titles_json_single_array_nested_and_missing_number():
    cmd_issue = journey.parse_gh_command("gh issue view 244 --json number,title,state")
    mixed = (
        'exit=0\n---\n{"number":244,"state":"OPEN",'
        '"title":"fix(executor): 超时不杀子进程"}\nexit=0\n'
    )
    assert journey.parse_gh_titles(mixed, cmd_issue) == [
        {
            "number": 244,
            "title": "fix(executor): 超时不杀子进程",
            "kind": "issue",
            "repo": None,
        }
    ]

    cmd_pr_no_num = journey.parse_gh_command("gh pr view 323 --json title,body")
    no_num_json = '{"title":"feat: decode data frames","body":"details"}'
    assert journey.parse_gh_titles(no_num_json, cmd_pr_no_num) == [
        {"number": 323, "title": "feat: decode data frames", "kind": "pr", "repo": None}
    ]

    cmd_list = journey.parse_gh_command("gh issue list --json number,title")
    arr_json = '[{"number":282,"title":"fix: time stats"},{"number":279,"title":"feat: finalize"}]'
    assert [
        (x["number"], x["title"], x["kind"]) for x in journey.parse_gh_titles(arr_json, cmd_list)
    ] == [
        (282, "fix: time stats", "issue"),
        (279, "feat: finalize", "issue"),
    ]

    cmd_api = journey.parse_gh_command("gh api repos/o/r/pulls/11")
    nested = '{"data":{"item":{"number":11,"title":"feat: api nested","html_url":"https://github.com/o/r/pull/11"}}}'
    assert journey.parse_gh_titles(nested, cmd_api) == [
        {"number": 11, "title": "feat: api nested", "kind": "pr", "repo": "r"}
    ]

    # A null pull_request must not flip the kind, and a nested milestone
    # object must never contribute its own (number, title) as an issue/PR.
    cmd_milestone = journey.parse_gh_command(
        "gh issue view 244 --json number,title,pull_request,milestone"
    )
    milestone_json = (
        '{"number":244,"title":"fix(executor): 超时不杀子进程","pull_request":null,'
        '"milestone":{"number":5,"title":"v0.10.0",'
        '"html_url":"https://github.com/o/r/milestone/5"}}'
    )
    assert journey.parse_gh_titles(milestone_json, cmd_milestone) == [
        {
            "number": 244,
            "title": "fix(executor): 超时不杀子进程",
            "kind": "issue",
            "repo": None,
        }
    ]


def test_parse_gh_titles_plain_view_tsv_list_and_truncated_json():
    cmd_plain = journey.parse_gh_command("cd /work/vocabo-desktop && gh issue view 2")
    plain_text = "title:\t[A3] api.rs 数据源切换\nstate:\tOPEN\nauthor:\tzhuxixi\n"
    assert journey.parse_gh_titles(plain_text, cmd_plain) == [
        {
            "number": 2,
            "title": "[A3] api.rs 数据源切换",
            "kind": "issue",
            "repo": "vocabo-desktop",
        }
    ]

    cmd_ilist = journey.parse_gh_command("gh issue list --limit 20")
    tsv_issues = "10\tOPEN\t[C4] 窗口状态\tenhancement\t2026-12-06T08:59:58Z\n"
    assert journey.parse_gh_titles(tsv_issues, cmd_ilist) == [
        {"number": 10, "title": "[C4] 窗口状态", "kind": "issue", "repo": None}
    ]

    cmd_plist = journey.parse_gh_command("gh pr list --limit 5")
    tsv_prs = "11\tfeat: dict schema\tissue-1-schema\tMERGED\t2026-12-07T00:15:37Z\n"
    assert journey.parse_gh_titles(tsv_prs, cmd_plist) == [
        {"number": 11, "title": "feat: dict schema", "kind": "pr", "repo": None}
    ]

    cmd_trunc = journey.parse_gh_command("gh issue view 244 --json body,number,state,title")
    truncated = (
        '{"body":"quoted \\"title\\":\\"fake\\" inside body",'
        '"number":244,"state":"OPEN","title":"real title","tail":'
    )
    assert journey.parse_gh_titles(truncated, cmd_trunc) == [
        {"number": 244, "title": "real title", "kind": "issue", "repo": None}
    ]

    # Truncated JSON with GraphQL milestone (no url/html_url) must neither leak
    # the milestone via Layer 1 nor drop a same-numbered real issue via Layer 4.
    cmd_ms_trunc = journey.parse_gh_command("gh issue view 1 --json number,title,milestone")
    truncated_graphql_ms = (
        '{"milestone":{"number":5,"title":"v0.10.0"},' '"number":244,"title":"real issue","tail":'
    )
    assert journey.parse_gh_titles(truncated_graphql_ms, cmd_ms_trunc) == [
        {"number": 244, "title": "real issue", "kind": "issue", "repo": None}
    ]
    truncated_same_num_ms = (
        '{"number":1,"milestone":{"number":1,"title":"v1.0"},' '"title":"real issue one","tail":'
    )
    assert journey.parse_gh_titles(truncated_same_num_ms, cmd_ms_trunc) == [
        {"number": 1, "title": "real issue one", "kind": "issue", "repo": None}
    ]


def test_extract_title_index_merges_longest_skips_errors_and_bounds_scan():
    records = [
        _assistant_call("a1", "c1", "bash", {"command": "gh issue view 244 --json number,title"}),
        _tool_result("t1", "c1", '{"number":244,"title":"fix(executor): full title"}'),
        # Truncated compatible title later must not overwrite longer full title
        _assistant_call("a2", "c2", "bash", {"command": "gh issue view 244 --json number,title"}),
        _tool_result("t2", "c2", '{"number":244,"title":"fix(executor): full…"}'),
        # isError=True must be skipped
        _assistant_call("a3", "c3", "bash", {"command": "gh issue view 500 --json number,title"}),
        _tool_result("t3", "c3", '{"number":500,"title":"should skip"}', is_error=True),
        # Rename (incompatible title) must pick latest
        _assistant_call("a4", "c4", "bash", {"command": "gh issue view 10 --json number,title"}),
        _tool_result("t4", "c4", '{"number":10,"title":"old title"}'),
        _assistant_call("a5", "c5", "bash", {"command": "gh issue view 10 --json number,title"}),
        _tool_result("t5", "c5", '{"number":10,"title":"renamed title"}'),
        # Cross-repo separation for same number
        _assistant_call(
            "a6", "c6", "bash", {"command": "cd /r/repo-a && gh issue view 7 --json number,title"}
        ),
        _tool_result("t6", "c6", '{"number":7,"title":"repo A issue 7"}'),
        _assistant_call(
            "a7", "c7", "bash", {"command": "cd /r/repo-b && gh issue view 7 --json number,title"}
        ),
        _tool_result("t7", "c7", '{"number":7,"title":"repo B issue 7"}'),
        # Non-gh command must be ignored
        _assistant_call("a8", "c8", "bash", {"command": "cat payload.json"}),
        _tool_result("t8", "c8", '{"number":88,"title":"not from gh"}'),
        # Oversized text > 200KB is bounded safely
        _assistant_call("a9", "c9", "bash", {"command": "gh issue view 99 --json number,title"}),
        _tool_result("t9", "c9", ("{" * 250_000) + '{"number":99,"title":"past limit"}'),
    ]
    index = journey.extract_title_index(records)
    assert index[(None, 244)]["title"] == "fix(executor): full title"
    assert (None, 500) not in index
    assert index[(None, 10)]["title"] == "renamed title"
    assert index[("repo-a", 7)]["title"] == "repo A issue 7"
    assert index[("repo-b", 7)]["title"] == "repo B issue 7"
    assert (None, 88) not in index
    assert (None, 99) not in index


def test_lookup_title_priority_and_cross_repo_ambiguity():
    index = {
        (None, 1): {"title": "default #1", "kind": "issue", "repo": None},
        ("a", 1): {"title": "repo-a #1", "kind": "issue", "repo": "a"},
        ("a", 2): {"title": "repo-a #2", "kind": "pr", "repo": "a"},
        ("a", 3): {"title": "alpha title", "kind": "issue", "repo": "a"},
        ("b", 3): {"title": "beta title", "kind": "issue", "repo": "b"},
        ("a", 4): {"title": "shared prefix…", "kind": "issue", "repo": "a"},
        ("b", 4): {"title": "shared prefix full title", "kind": "issue", "repo": "b"},
    }
    # 1) Exact (repo, number) wins over (None, number)
    assert journey.lookup_title(index, 1, "a")["title"] == "repo-a #1"
    # 2) Explicit repo falls back to (None, number)
    assert journey.lookup_title(index, 1, "other")["title"] == "default #1"
    # 3) repo=None uses cross-repo unique fallback
    hit2 = journey.lookup_title(index, 2, None)
    assert hit2 is not None and hit2["title"] == "repo-a #2" and hit2["repo"] == "a"
    # 4) Explicit repo="c" must NOT borrow ("a", 2)
    assert journey.lookup_title(index, 2, "c") is None
    # 5) Incompatible cross-repo titles return None (fail-closed)
    assert journey.lookup_title(index, 3, None) is None
    # 6) Prefix-compatible cross-repo titles return longest
    hit4 = journey.lookup_title(index, 4, None)
    assert hit4 is not None and hit4["title"] == "shared prefix full title" and hit4["repo"] == "b"


def test_extract_stage_refs_priority_assistant_threshold_and_caps():
    title_index = {
        (None, 244): {"title": "fix: timeout kill", "kind": "issue", "repo": None},
        (None, 294): {"title": "feat: pr fix", "kind": "pr", "repo": None},
        (None, 282): {"title": "fix: time stats", "kind": "issue", "repo": None},
    }
    stage_records = [
        _message("u1", "user", '<skill name="s">#309</skill>\n看 #244 和 #101 和 #102'),
        _assistant_call(
            "a1",
            "c1",
            "bash",
            {"command": "gh pr view 294 --json title"},
            text="参考 #213，另外 #282 提了两次，再提一次 #282，还有 #103 #103，以及 https://github.com/o/r/issues/306",
        ),
        {
            "id": "a2",
            "type": "message",
            "timestamp": "2026-01-01T00:00:03Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "text": "internal #999 #999 #999"},
                    {"type": "text", "text": "继续讨论 #244"},
                ],
            },
        },
    ]
    refs = journey.extract_stage_refs(stage_records, title_index)
    assert len(refs) == 5
    assert [(r["number"], r["source"], r["kind"], r["title"]) for r in refs] == [
        (244, "user", "issue", "fix: timeout kill"),
        (101, "user", "issue", None),
        (102, "user", "issue", None),
        (294, "command", "pr", "feat: pr fix"),
        (306, "assistant", "issue", None),
    ]
    # Verify assistant >=2 threshold and thinking exclusion when under cap
    stage_records_small = [
        _message("u2", "user", "继续"),
        {
            "id": "a3",
            "type": "message",
            "timestamp": "2026-01-01T00:00:04Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "text": "#999 #999"},
                    {"type": "text", "text": "提一次 #213，提两次 #282 和 #282"},
                ],
            },
        },
    ]
    refs_small = journey.extract_stage_refs(stage_records_small, title_index)
    assert [(r["number"], r["source"], r["title"]) for r in refs_small] == [
        (282, "assistant", "fix: time stats")
    ]

    # A single assistant slug mention (owner/repo#N) must pass the >= 2
    # threshold exactly like bare #N; only a genuine GitHub URL bypasses it.
    stage_records_slug = [
        _message("u3", "user", "再看看"),
        {
            "id": "a4",
            "type": "message",
            "timestamp": "2026-01-01T00:00:05Z",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": "顺带一提 o/r#777，详见 https://github.com/o/r/issues/888",
                    },
                ],
            },
        },
    ]
    refs_slug = journey.extract_stage_refs(stage_records_slug, title_index)
    assert [(r["number"], r["source"]) for r in refs_slug] == [(888, "assistant")]

    # Deduplicating a bare user #N against a same-stage gh command must merge
    # missing kind ('pr') and repo hints while keeping source='user' and ref='#N'.
    multi_repo_index = {
        ("repo-a", 7): {"title": "repo A issue 7", "kind": "issue", "repo": "repo-a"},
        ("repo-b", 7): {"title": "repo B issue 7", "kind": "issue", "repo": "repo-b"},
    }
    stage_records_merge = [
        _message("u4", "user", "合并 #294 并看 #7"),
        _assistant_call("a5", "c5", "bash", {"command": "gh pr merge 294 --squash"}),
        _assistant_call(
            "a6", "c6", "bash", {"command": "cd /r/repo-a && gh issue view 7 --json number,title"}
        ),
    ]
    refs_merge = journey.extract_stage_refs(stage_records_merge, multi_repo_index)
    assert [
        (r["number"], r["ref"], r["source"], r["kind"], r["repo"], r["title"]) for r in refs_merge
    ] == [
        (294, "#294", "user", "pr", None, None),
        (7, "#7", "user", "issue", "repo-a", "repo A issue 7"),
    ]


def test_build_journey_populates_stage_refs_across_merges_and_leading_turns():
    # Case 1: leading assistant turn + cross-stage reuse + stage with no refs
    records = [
        _message("a0", "assistant", "boot #500 #500"),
        _message("u1", "user", "#244 帮我看一下"),
        _assistant_call("a1", "c1", "bash", {"command": "gh issue view 244 --json number,title"}),
        _tool_result("t1", "c1", '{"number":244,"title":"fix: timeout kill"}'),
        _message("u2", "user", "继续修 #244"),
        _message("u3", "user", "纯闲聊无编号"),
    ]
    payload = journey.build_journey(records, {"records": len(records)})
    assert [r["number"] for r in payload["stages"][0]["refs"]] == [500]
    assert payload["stages"][1]["refs"][0]["title"] == "fix: timeout kill"
    assert payload["stages"][2]["refs"][0]["title"] == "fix: timeout kill"
    assert payload["stages"][3]["refs"] == []
    assert payload["meta"]["user_turns"] == 3

    # Case 2: 10 user turns merged to max_stages=8 preserves union of refs
    merged_records = []
    for i in range(1, 11):
        text = f"#{i}" if i <= 2 else f"longer prompt for turn {i} with padding"
        merged_records.append(_message(f"u{i}", "user", text, ts=f"2026-01-01T00:0{i % 10}:00Z"))
    merged_payload = journey.build_journey(
        merged_records, {"records": len(merged_records)}, max_stages=8
    )
    assert len(merged_payload["stages"]) == 8
    first_nums = [r["number"] for r in merged_payload["stages"][0]["refs"]]
    assert first_nums == [1, 2]

    # Case 3: missing record["id"] falls back to ts without crashing
    no_id_records = [
        {
            "type": "message",
            "timestamp": "2026-01-01T00:00:01Z",
            "message": {"role": "user", "content": [{"type": "text", "text": "看 #77"}]},
        }
    ]
    no_id_payload = journey.build_journey(no_id_records, {"records": 1})
    assert [r["number"] for r in no_id_payload["stages"][0]["refs"]] == [77]


def test_render_markdown_renders_resolved_refs_in_heading_only():
    meta = {
        "user_turns": 1,
        "changed_files": 0,
        "duration_human": "1m00s",
        "active_human": "1m00s",
        "first_ts_display": "2026-12-13 10:00:00+0800",
        "last_ts_display": "2026-12-13 10:01:00+0800",
    }
    long_title = "a" * 80
    stages = [
        journey.Stage(
            index=1,
            user_text="#244",
            turns=(journey.Turn("user", "", "#244"),),
            refs=(
                {
                    "ref": "#244",
                    "kind": "issue",
                    "number": 244,
                    "repo": None,
                    "title": "fix: timeout kill",
                    "source": "user",
                },
            ),
        ),
        journey.Stage(
            index=2,
            user_text="合并",
            turns=(journey.Turn("user", "", "合并"),),
            refs=(
                {
                    "ref": "#294",
                    "kind": "pr",
                    "number": 294,
                    "repo": None,
                    "title": long_title,
                    "source": "command",
                },
                {
                    "ref": "#244",
                    "kind": "issue",
                    "number": 244,
                    "repo": None,
                    "title": "second title",
                    "source": "user",
                },
                {
                    "ref": "#999",
                    "kind": "issue",
                    "number": 999,
                    "repo": None,
                    "title": "third omitted",
                    "source": "assistant",
                },
            ),
        ),
        journey.Stage(
            index=3,
            user_text="跨仓",
            turns=(journey.Turn("user", "", "跨仓"),),
            refs=(
                {
                    "ref": "o/vocabo-desktop#5",
                    "kind": "issue",
                    "number": 5,
                    "repo": "vocabo-desktop",
                    "title": "slug issue title",
                    "source": "user",
                },
                {
                    "ref": "o/vocabo-desktop#6",
                    "kind": "pr",
                    "number": 6,
                    "repo": "vocabo-desktop",
                    "title": "slug pr title",
                    "source": "user",
                },
            ),
        ),
        journey.Stage(
            index=4,
            user_text="兜底",
            turns=(journey.Turn("user", "", "兜底"),),
            refs=(
                {
                    "ref": "#132",
                    "kind": "issue",
                    "number": 132,
                    "repo": "boktionary",
                    "title": "fallback repo title",
                    "source": "user",
                },
            ),
        ),
        journey.Stage(
            index=5,
            user_text="无标题 #88",
            turns=(journey.Turn("user", "", "无标题 #88"),),
            refs=(
                {
                    "ref": "#88",
                    "kind": "issue",
                    "number": 88,
                    "repo": None,
                    "title": None,
                    "source": "user",
                },
            ),
        ),
        journey.Stage(
            index=6,
            user_text="旧 stage",
            turns=(journey.Turn("user", "", "旧 stage"),),
        ),
    ]
    md = journey.render_markdown(stages, meta)
    headings = [line for line in md.splitlines() if line.startswith("### ")]
    assert headings[0] == "### 阶段 1 — #244（#244 fix: timeout kill）"
    assert headings[1].startswith(
        "### 阶段 2 — 合并（PR #294 " + "a" * 59 + "…；#244 second title）"
    )
    assert "third omitted" not in headings[1]
    assert (
        headings[2]
        == "### 阶段 3 — 跨仓（vocabo-desktop#5 slug issue title；vocabo-desktop PR #6 slug pr title）"
    )
    assert headings[3] == "### 阶段 4 — 兜底（boktionary#132 fallback repo title）"
    assert headings[4] == "### 阶段 5 — 无标题 #88"
    assert headings[5] == "### 阶段 6 — 旧 stage"
    bullets = [line for line in md.splitlines() if line.startswith("- ")]
    assert len(bullets) == len(stages) * 3
    assert all(len(line) <= 130 for line in bullets)


def test_main_json_and_text_include_resolved_refs(tmp_path, capsys):
    path = tmp_path / "refs.jsonl"
    _write_session(
        path,
        [
            _message("u1", "user", "#244 帮我看一下", ts="2026-12-08T00:21:55Z"),
            _assistant_call(
                "a1",
                "c1",
                "bash",
                {"command": "gh issue view 244 --json number,title,state"},
                parent="u1",
            ),
            _tool_result(
                "t1",
                "c1",
                'exit=0\n---\n{"number":244,"state":"OPEN","title":"fix(executor): 超时不杀子进程"}\n',
                parent="a1",
            ),
            _message(
                "u2",
                "user",
                '<skill name="github-issue-driven">\n例：issue #309\n</skill>\n#244 开始处理',
                parent="t1",
                ts="2026-12-08T00:25:00Z",
            ),
        ],
    )
    assert journey.main(["--file", str(path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["stages"][0]["refs"][0]["title"] == "fix(executor): 超时不杀子进程"
    assert [r["number"] for r in payload["stages"][1]["refs"]] == [244]
    assert all(r["number"] != 309 for stage in payload["stages"] for r in stage["refs"])

    assert journey.main(["--file", str(path)]) == 0
    md = capsys.readouterr().out
    assert "### 阶段 1 — #244 帮我看一下（#244 fix(executor): 超时不杀子进程）" in md
