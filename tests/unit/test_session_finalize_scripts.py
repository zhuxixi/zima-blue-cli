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
