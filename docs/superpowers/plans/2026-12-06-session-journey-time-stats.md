# session-journey 时长统计 + 本地时区 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让 `pi/session-finalize/scripts/session_journey.py` 直接输出墙钟跨度、活跃时长、首末条用户消息时间与本地时区显示，SKILL.md 模板改为引用这些字段，模型不再自行用 UTC 原始时间戳相减（issue #282）。

**Architecture:** 全部新增逻辑是纯函数（解析 → 活动事件 → 统计 → 人性化 → 显示格式 / 时区解析），只有 `main` 多两个 argparse 参数并把统计结果并入 `meta`；`render_markdown` 只改首行。SKILL.md 第 1 段模板与纪律同步，CHANGELOG 登记，契约测试加锁。`first_ts` / `last_ts` 的值与语义不变。

**Tech Stack:** Python 3.10+ 标准库（`datetime` / `argparse` / `json`）、pytest（`parametrize` / `monkeypatch` / `raises`）、`time.tzset()`（POSIX，带 `skipif`）。

## Global Constraints

- 设计文档：`docs/superpowers/specs/2026-12-06-session-journey-time-stats-design.md`（spec v3，sha256 `e0316632a5df8d3ebf6130444d990e519abe48ed6b01de17b53b6b14ad7eb0e7`）；本 plan 的验收 ID 与 spec §5 一一对应。
- 改动面只在 `pi/session-finalize/scripts/session_journey.py`、`pi/session-finalize/SKILL.md`、`tests/unit/test_session_finalize_scripts.py`、`tests/unit/test_session_finalize_contracts.py`、`CHANGELOG.md`。**不改** `first_ts` / `last_ts`、不改 `load_turns` / `segment_stages` / `stage_summary` / `build_journey` / `select_active_branch` / `load_records`、不改 `pi/README.md`、不改 zima 包代码。
- 脚本保持 **stdlib-only**（SKILL.md 用裸 `python3` 调用它，不经 uv venv）；时间戳解析必须把末尾 `Z` 手动替换成 `+00:00`（仓 `requires-python >= 3.10`，`datetime.fromisoformat` 直接吃 `Z` 要 3.11+）。
- SKILL.md 禁止出现硬编码模型名（`deepseek-v4` / `zai-coding-cn`）与本机绝对路径（`/home/elling`）。
- 新增 `meta` 键名固定：`duration_seconds` / `duration_human` / `active_seconds` / `active_human` / `max_gap_seconds` / `max_gap_human` / `activity_events` / `unparsed_timestamps` / `idle_threshold_seconds` / `first_user_ts` / `last_user_ts` / `first_ts_display` / `last_ts_display` / `tz`。
- 活跃度只按 `type == "message"` 记录算；相邻活动事件间隔 `> idle_threshold` 整段计空闲，`≤` 整段计活跃。
- 测试不读真实 `$PI_SESSION_FILE`；除 `test_local_display_follows_tz_dst_rules` 外不依赖机器时区（固定偏移 `timezone(timedelta(hours=8))` 注入）。
- 终审修订：`resolve_tz("local") → None`（逐时间点 `astimezone(None)`，DST 正确）；回退测试拓扑为 `[X, o, A, B]`。
- 所有命令在 worktree 根目录执行：`WT=/home/elling/git-repo/github/zima-blue-cli/.pi/worktrees/issue-282-session-journey-duration-tz`（下文所有相对路径以 `$WT` 为根；**禁碰 main**）。
- 每个实现 task 按 TDD：先写失败测试 → 跑红 → 最小实现 → 跑绿 → 按文件 `git add`（不用 `git add -A`）→ commit（conventional commits）。
- 回归命令沿用 CI：`uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60`、`uv run ruff check zima/ tests/`、`uv run black --check zima/ tests/ --line-length 100`；`pi/` 下的脚本额外跑 `uv run ruff check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_*.py` 与 `uv run black --check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_*.py --line-length 100`。

---

### Task 1: 时间戳解析 + 人性化 + 活动事件 + 统计纯函数

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py`（imports；`DEFAULT_IDLE_THRESHOLD` 常量；在 `select_active_branch` 之后、`_truncate` 之前新增 5 个函数）
- Test: `tests/unit/test_session_finalize_scripts.py`（新增 `import os` / `import time` / `from datetime import datetime, timedelta, timezone` / `import pytest`，新增 6 个测试）

**Interfaces:**
- Produces: `DEFAULT_IDLE_THRESHOLD: int = 600`；`parse_timestamp(value: Any) -> datetime | None`；`humanize_seconds(seconds: int) -> str`；`activity_events(records: Iterable[dict]) -> list[datetime]`；`user_message_bounds(records: Iterable[dict]) -> tuple[str, str]`；`compute_time_stats(records: list[dict], idle_threshold: int) -> dict`（返回 §4 契约中除 `first_ts_display` / `last_ts_display` / `tz` 之外的 13 个键：`first_ts` / `last_ts` / `duration_seconds` / `duration_human` / `active_seconds` / `active_human` / `max_gap_seconds` / `max_gap_human` / `activity_events` / `unparsed_timestamps` / `idle_threshold_seconds` / `first_user_ts` / `last_user_ts`）。

- [ ] **Step 1: 写失败测试**（追加到 `tests/unit/test_session_finalize_scripts.py` 末尾；文件顶部 import 区改为下面这样——注意 `os` / `time` / `timedelta` 只有 Task 2 的测试用到，为避免 ruff F401，**Task 1 只加 `from datetime import datetime, timezone` 与 `import pytest`，Task 2 再补 `import os` / `import time` / `timedelta`**；脚本侧 Task 1 只需 `from datetime import datetime, timezone`，Task 2 因 `tzinfo` 注解再加 `tzinfo`）

```python
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
```

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -k "parse_timestamp or humanize or time_stats" -q`
Expected: FAIL（`AttributeError: module 'session_journey' has no attribute 'parse_timestamp'` 等；收集到 1 + 7 + 4 = 12 个用例全部 ERROR/FAIL）

- [ ] **Step 3: 最小实现**

`pi/session-finalize/scripts/session_journey.py` 顶部 import 区加一行，常量区加一个常量：

```python
import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable

MAX_TEXT = 120
MAX_STAGES = 8
MAX_FILES = 5
DEFAULT_IDLE_THRESHOLD = 600
WRITE_TOOLS = frozenset({"write", "edit"})
```

在 `select_active_branch` 函数之后、`_truncate` 之前插入：

```python
def parse_timestamp(value: Any) -> datetime | None:
    """Parse a session entry timestamp (ISO 8601, normally UTC with a ``Z`` suffix).

    Returns an aware datetime; naive strings are treated as UTC. Anything that is
    not a non-empty string, or does not parse, returns ``None``. The trailing
    ``Z`` is rewritten by hand because ``datetime.fromisoformat`` only accepts it
    from Python 3.11 while the repo supports 3.10.
    """
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def humanize_seconds(seconds: int) -> str:
    """Format whole seconds as ``4h50m26s`` / ``48m57s`` / ``1m05s`` / ``5s`` / ``0s``."""
    total = max(int(seconds), 0)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h{minutes:02d}m{secs:02d}s"
    if minutes:
        return f"{minutes}m{secs:02d}s"
    return f"{secs}s"


def activity_events(records: Iterable[dict]) -> list[datetime]:
    """Timestamps of ``type == "message"`` entries, sorted ascending.

    Only message entries count as activity: ``custom`` / ``session_info`` and
    friends are written by extensions on their own schedule and must not split
    idle gaps.
    """
    events = []
    for record in records:
        if record.get("type") != "message":
            continue
        parsed = parse_timestamp(record.get("timestamp"))
        if parsed is not None:
            events.append(parsed)
    events.sort()
    return events


def user_message_bounds(records: Iterable[dict]) -> tuple[str, str]:
    """Raw ``first_user_ts`` / ``last_user_ts`` strings; ``("", "")`` when absent."""
    first = ""
    last = ""
    for record in records:
        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        raw = record.get("timestamp")
        if not isinstance(raw, str) or parse_timestamp(raw) is None:
            continue
        if not first:
            first = raw
        last = raw
    return first, last


def compute_time_stats(records: list[dict], idle_threshold: int) -> dict:
    """Wall-clock span, active time and idle diagnostics for a record list.

    ``first_ts`` / ``last_ts`` keep their original meaning: the first and last
    record in file order that carries a timestamp, as raw strings. ``duration``
    spans every parseable timestamp. ``active`` sums only the gaps between
    consecutive message entries that are ``<= idle_threshold``; larger gaps count
    as idle for their whole length.
    """
    raw_stamps = [str(record["timestamp"]) for record in records if record.get("timestamp")]
    parsed_all = [
        parsed for parsed in (parse_timestamp(raw) for raw in raw_stamps) if parsed is not None
    ]
    unparsed = len(raw_stamps) - len(parsed_all)
    duration = int((max(parsed_all) - min(parsed_all)).total_seconds()) if parsed_all else 0
    events = activity_events(records)
    gaps = [(events[i + 1] - events[i]).total_seconds() for i in range(len(events) - 1)]
    active = int(sum(gap for gap in gaps if gap <= idle_threshold))
    max_gap = int(max(gaps)) if gaps else 0
    first_user_ts, last_user_ts = user_message_bounds(records)
    return {
        "first_ts": raw_stamps[0] if raw_stamps else "",
        "last_ts": raw_stamps[-1] if raw_stamps else "",
        "duration_seconds": duration,
        "duration_human": humanize_seconds(duration),
        "active_seconds": active,
        "active_human": humanize_seconds(active),
        "max_gap_seconds": max_gap,
        "max_gap_human": humanize_seconds(max_gap),
        "activity_events": len(events),
        "unparsed_timestamps": unparsed,
        "idle_threshold_seconds": idle_threshold,
        "first_user_ts": first_user_ts,
        "last_user_ts": last_user_ts,
    }
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -q`
Expected: PASS（原 16 个 + 新 12 个 = 28 passed）

- [ ] **Step 5: Commit**

```bash
cd $WT && git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "fix(session-finalize): compute wall-clock, active and user-message time stats"
```

---

### Task 2: 显示格式 + 时区解析

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py`（紧接 Task 1 的函数之后新增 3 个函数）
- Test: `tests/unit/test_session_finalize_scripts.py`（新增 3 个测试）

**Interfaces:**
- Consumes: `parse_timestamp(value: Any) -> datetime | None`（Task 1）。
- Produces: `format_display(dt: datetime, tz: tzinfo | None) -> str`；`display_timestamp(raw: str, tz: tzinfo | None) -> str`；`resolve_tz(name: str) -> tzinfo | None`（`"utc"` → `timezone.utc`，`"local"` → `None`）。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -k "display or resolve_tz" -q`
Expected: FAIL（3 个用例 `AttributeError`）

- [ ] **Step 3: 最小实现**（紧接 `compute_time_stats` 之后）

```python
def format_display(dt: datetime, tz: tzinfo | None) -> str:
    """Render an aware datetime as ``YYYY-MM-DD HH:MM:SS+HHMM``.

    ``tz=None`` means the system local zone, resolved **per instant** through
    ``astimezone(None)`` so daylight-saving transitions are honoured; a fixed
    offset taken from "now" would be wrong for timestamps on the other side of
    a transition.
    """
    return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M:%S%z")


def display_timestamp(raw: str, tz: tzinfo | None) -> str:
    """Display form of a raw entry timestamp; unparseable input is returned as-is."""
    parsed = parse_timestamp(raw)
    if parsed is None:
        return raw
    return format_display(parsed, tz)


def resolve_tz(name: str) -> tzinfo | None:
    """Map the ``--tz`` choice: ``utc`` → ``timezone.utc``, ``local`` → ``None``.

    ``None`` is the sentinel ``format_display`` turns into a per-instant
    ``astimezone(None)`` (system local rules, DST-aware).
    """
    if name == "utc":
        return timezone.utc
    return None
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -k "display or resolve_tz" -q`
Expected: PASS（3 passed）

- [ ] **Step 5: Commit**

```bash
cd $WT && git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "fix(session-finalize): add local/utc timestamp display helpers"
```

---

### Task 3: `main` 接线（`--idle-threshold` / `--tz`）+ `render_markdown` 首行

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py`（`render_markdown` 的 `lines` 列表头部；`main` 整个函数替换）
- Test: `tests/unit/test_session_finalize_scripts.py`（新增 6 个测试 + 1 个 `_write_session` helper）

**Interfaces:**
- Consumes: `compute_time_stats` / `display_timestamp` / `resolve_tz` / `DEFAULT_IDLE_THRESHOLD`（Task 1–2）；既有 `select_active_branch` / `build_journey` / `segment_stages` / `load_turns` 不变。
- Produces: `main(argv)` 的 `--json` 输出 `meta` 新增 14 个键（spec §4：Task 1 的 11 个新统计键 + `first_ts_display` / `last_ts_display` / `tz`；`first_ts` / `last_ts` 为既有键，值不变），旧键 `file` / `records` / `skipped_lines` / `first_ts` / `last_ts` / `branch_fallback` / `user_turns` / `changed_files` 不变；`render_markdown` 首行格式 `本会话共 <N> 轮、跨 <duration_human>（活跃 <active_human>），<first_ts_display> → <last_ts_display>，改动 <M> 个文件。`，缺字段回退：`duration_human` / `active_human` → `?`，`*_display` → 对应原文 → `?`。

- [ ] **Step 1: 写失败测试**

```python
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
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -k "render_markdown or main" -q`
Expected: FAIL（新增 6 个：`KeyError: 'duration_seconds'` / 首行断言不满足 / `SystemExit` 由未知参数 `--tz` 触发但 `code` 为 2 却在 `main` 内未到断言——总之不为 PASS；既有 3 个仍 PASS）

- [ ] **Step 3: 最小实现**

`render_markdown` 开头的 `lines = [...]` 整块替换为：

```python
def render_markdown(stages: list[Stage], meta: dict) -> str:
    first_display = meta.get("first_ts_display") or meta.get("first_ts") or "?"
    last_display = meta.get("last_ts_display") or meta.get("last_ts") or "?"
    lines = [
        f"本会话共 {meta.get('user_turns', 0)} 轮、"
        f"跨 {meta.get('duration_human') or '?'}"
        f"（活跃 {meta.get('active_human') or '?'}），"
        f"{first_display} → {last_display}，"
        f"改动 {meta.get('changed_files', 0)} 个文件。"
    ]
```

（函数其余部分不变。）

`main` 整个函数替换为：

```python
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a pi session journey")
    parser.add_argument("--file", required=True)
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--max-stages", type=int, default=MAX_STAGES)
    parser.add_argument(
        "--idle-threshold",
        type=int,
        default=DEFAULT_IDLE_THRESHOLD,
        help=(
            "seconds; a gap between consecutive messages longer than this counts as "
            "idle (default: %(default)s)"
        ),
    )
    parser.add_argument("--tz", choices=("local", "utc"), default="local")
    args = parser.parse_args(argv)
    if args.idle_threshold <= 0:
        parser.error("--idle-threshold must be a positive number of seconds")

    path = Path(args.file).expanduser()
    records, skipped = load_records(path)
    if not records or not any(record.get("type") == "message" for record in records):
        print(f"no session records: {path}", file=sys.stderr)
        return 2

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    branch, fallback = select_active_branch(records)
    tz = resolve_tz(args.tz)
    meta = compute_time_stats(branch, args.idle_threshold)
    meta.update(
        {
            "file": str(path),
            "records": len(branch),
            "skipped_lines": skipped,
            "branch_fallback": fallback,
            "tz": args.tz,
            "first_ts_display": display_timestamp(meta["first_ts"], tz),
            "last_ts_display": display_timestamp(meta["last_ts"], tz),
        }
    )
    payload = build_journey(branch, meta, args.max_stages)
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        stages = segment_stages(load_turns(branch), args.max_stages)
        print(render_markdown(stages, payload["meta"]), end="")
    return 0
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_scripts.py -q`
Expected: PASS（31 + 6 = 37 passed）

- [ ] **Step 5: Commit**

```bash
cd $WT && git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "fix(session-finalize): wire --idle-threshold/--tz into main and the journey header"
```

---

### Task 4: SKILL.md 第 1 段模板与纪律 + CHANGELOG + 契约测试

**Files:**
- Modify: `pi/session-finalize/SKILL.md`（仅 `## 第 1 段：旅程回放` 节内的模板代码块与「纪律」列表）
- Modify: `CHANGELOG.md`（`## [Unreleased]` 末尾、`## [0.9.0]` 之前新增 `### Fixes`）
- Test: `tests/unit/test_session_finalize_contracts.py`（新增 2 个测试）

**Interfaces:**
- Consumes: Task 3 的 `meta` 键名与 CLI 参数名（文档只能引用这些名字）。
- Produces: 契约：第 1 段不含「跨 <时长>」、含 `<duration_human>` / `<active_human>` / `--idle-threshold` / `--tz` 与「不要…自行相减」纪律；CHANGELOG `[Unreleased]` 含 `#282`。

- [ ] **Step 1: 写失败测试**（追加到 `tests/unit/test_session_finalize_contracts.py` 末尾）

```python
def test_journey_template_reads_script_duration_fields():
    text = _text(SKILL)
    section = text.split("## 第 1 段：旅程回放", 1)[1].split("## 第 2 段：主线判定", 1)[0]
    assert "跨 <时长>" not in section
    assert "<duration_human>" in section
    assert "<active_human>" in section
    assert "<first_ts_display>" in section
    assert "<last_ts_display>" in section
    assert "自行相减" in section and "不要" in section
    assert "--idle-threshold" in section
    assert "--tz" in section


def test_changelog_registers_issue_282_fix():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    fixes = unreleased.split("### Fixes", 1)[1]
    assert "#282" in fixes
    assert "session-finalize" in fixes
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_contracts.py -q`
Expected: FAIL（新增 2 个：`AssertionError` / `IndexError: substring not found`；既有 8 个 PASS）

- [ ] **Step 3: 改 SKILL.md 与 CHANGELOG**

`pi/session-finalize/SKILL.md` 的 `## 第 1 段：旅程回放` 节——模板代码块首行替换为：

```markdown
本会话共 <N> 轮、跨 <duration_human>（活跃 <active_human>），<first_ts_display> → <last_ts_display>，改动 <M> 个文件。
```

同一代码块下方的「纪律：」列表，在既有三条之后追加三条：

```markdown
- 首行的轮数、时长、时间范围直接取 `meta.user_turns` / `meta.duration_human` / `meta.active_human` / `meta.first_ts_display` / `meta.last_ts_display`；**不要**用 `meta.first_ts` / `meta.last_ts` 自行相减或换算——它们是 UTC 原文，只供机器对账。
- 「跨」是墙钟跨度（含离开的空档），「活跃」是扣除空闲后的时长：相邻两条消息记录间隔 ≤ 600 秒计活跃、超过的整段计空闲；两者差距大时可用 `meta.max_gap_human` 说明「其中离开了多久」。
- 可选参数：`--idle-threshold <秒>`（默认 600）、`--tz local|utc`（默认 `local`，按运行脚本那台机器的时区显示）。
```

`CHANGELOG.md` 的 `## [Unreleased]` 段末尾（紧接 `## [0.8.2] - 2026-09-04` 之前；注意本文件 `[Unreleased]` 排在 `[0.9.0]` 之后）新增：

```markdown
### Fixes

- **skill (session-finalize)**: `session_journey.py` now reports `duration_*` / `active_*` (idle gaps
  removed via `--idle-threshold`, default 600s) / `first_user_ts` / `last_user_ts` / `max_gap_*` and
  renders timestamps in local time by default (`--tz local|utc`); the SKILL.md journey template reads
  these fields instead of having the model subtract raw UTC timestamps (#282)
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_session_finalize_contracts.py tests/unit/test_session_finalize_scripts.py -q`
Expected: PASS（10 + 37 = 47 passed；`test_no_hardcoded_models_or_machine_paths` 仍绿——新增文本不含 banned 字面量）

- [ ] **Step 5: Commit**

```bash
cd $WT && git add pi/session-finalize/SKILL.md CHANGELOG.md tests/unit/test_session_finalize_contracts.py
git commit -m "docs(session-finalize): journey template reads script time stats; changelog (#282)"
```

---

### Task 5: 验收逐项对账 + 全仓回归 + lint / 格式

**Files:** 无新增（只跑命令；若 lint / 格式报错则在对应文件修正并单独 commit）

**Interfaces:** 消费 Task 1–4 的全部产物。

- [ ] **Step 1: 自动化验收 A1–A7 逐项对账**（每条记录实际收集数与结果）

```bash
cd $WT
uv run pytest tests/unit/test_session_finalize_scripts.py -k parse_timestamp -q --collect-only | tail -1   # A1 期望 1
uv run pytest tests/unit/test_session_finalize_scripts.py -k humanize -q --collect-only | tail -1         # A2 期望 7
uv run pytest tests/unit/test_session_finalize_scripts.py -k time_stats -q --collect-only | tail -1        # A3 期望 4
uv run pytest tests/unit/test_session_finalize_scripts.py -k "display or resolve_tz" -q --collect-only | tail -1  # A4 期望 ≥3（实际 4：render_markdown 的 display 测试也被命中，选择器重叠可接受）
uv run pytest tests/unit/test_session_finalize_scripts.py -k render_markdown -q --collect-only | tail -1   # A5 期望 3
uv run pytest tests/unit/test_session_finalize_scripts.py -k main -q --collect-only | tail -1              # A6 期望 6
uv run pytest tests/unit/test_session_finalize_contracts.py -q --collect-only | tail -1                    # A7 期望 10
```

Expected: 7 行末尾分别含 `1 test`、`7 tests`、`4 tests`、`4 tests`、`3 tests`、`6 tests`、`10 tests`；然后不带 `--collect-only` 各跑一遍，全部 PASS。

- [ ] **Step 2: 全仓回归 + lint + 格式（A8）**

```bash
cd $WT
uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60
uv run ruff check zima/ tests/
uv run black --check zima/ tests/ --line-length 100
uv run ruff check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py tests/unit/test_session_finalize_contracts.py
uv run black --check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py tests/unit/test_session_finalize_contracts.py --line-length 100
```

Expected: 全部通过；pytest 末行 `passed` 且 `TOTAL ... Required test coverage of 60% reached`；ruff `All checks passed!`；black `files would be left unchanged`。若有格式差异：`uv run black <文件> --line-length 100` 后重跑，再 `git add <文件> && git commit -m "style(session-finalize): apply black/ruff"`。

- [ ] **Step 3: 记录对账结果**（写进 PR 描述「验收逐项对账」表：A1–A7 实际收集数 / 结果，A8 的 pytest 汇总行、覆盖率数字、ruff / black 结果）

---

### Task 6: U1 用户实测——复现文件数字对账（合并前可在 worktree 执行）

脚本以裸 `python3` 运行、不经 pi 加载路径，所以 U1 在 worktree 内即可执行。

- [ ] **Step 1: 默认参数跑复现文件**

```bash
python3 $WT/pi/session-finalize/scripts/session_journey.py \
  --file ~/.pi/agent/agent-board/sessions/view_c45c92948d.jsonl --json \
  | python3 -c "import sys,json; m=json.load(sys.stdin)['meta']; print({k:m[k] for k in ('duration_human','active_human','max_gap_human','first_user_ts','first_ts_display','last_ts_display','activity_events','unparsed_timestamps','branch_fallback','tz')})"
```

Expected（文件在 issue 写成后又追加了记录，墙钟允许比 `4h50m26s` 更大）：`duration_human` ≥ `4h50m26s`；`active_human` 在 `48m`–`50m` 之间；`max_gap_human` ≈ `4h01m25s`；`first_user_ts == "2026-11-27T00:17:40.553Z"`；`first_ts_display` 形如 `2026-11-27 08:17:36+0800`（本机 Asia/Shanghai）；`activity_events == 249`；`unparsed_timestamps == 0`；`branch_fallback == False`；`tz == "local"`。

- [ ] **Step 2: `--tz utc` 再跑一次**

同上去掉 `--json` 管道、加 `--tz utc --json`。Expected：`first_ts_display == "2026-11-27 00:17:36+0000"`，其余数字不变。

- [ ] **Step 3: 把两组输出写进 PR 描述的「U1」行**（实际值 + 通过判定）

---

### Task 7: U2 用户实测——真实 skill 端到端（**post-merge**）

- [ ] **Step 1: 合并后在主 checkout 拉取**：`cd /home/elling/git-repo/github/zima-blue-cli && git checkout main && git pull && git log -1 --oneline`（确认 main 已含本 PR 的合并 commit；pi 经 `~/.pi/agent/settings.json` 从该主 checkout 路径加载 `pi/` 技能包，不拉取会跑在旧 SKILL.md 上）。
- [ ] **Step 2: 从主 checkout 发起新会话**（SKILL.md 在会话启动时读取），进行一段含 ≥ 10 分钟空档的长会话。
- [ ] **Step 3: 触发 `session-finalize`**，观察旅程首行。Expected：首行形如「本会话共 N 轮、跨 Xh YYm（活跃 Zm），2026-12-0x hh:mm:ss+0800 → …，改动 M 个文件。」，墙钟 > 活跃，模型没有自行用 `first_ts` / `last_ts` 相减；用户看到的本地时间与墙钟一致。
- [ ] **Step 4: 结果评论回 issue #282**（PR 用 `Closes #282` 时 U2 结果以评论留痕；若 PR 合并前 U2 无法执行，PR 描述中 U2 标 `pending` 并写明执行时机）。

---

## 验收归属（plan ↔ spec 双向追溯）

| spec 验收 ID | plan task | 自动化验证命令 / 实测步骤 |
|---|---|---|
| A1 时间戳解析 | Task 1 | `-k parse_timestamp`（1 个） |
| A2 `humanize_seconds` | Task 1 | `-k humanize`（7 个） |
| A3 统计纯函数（含 `custom` 排除 / 阈值边界 / 跨日 / 不可解析 / 单条 / 空） | Task 1 | `-k time_stats`（4 个） |
| A4 显示格式 / 时区 DST 规则 / 容错 | Task 2 | `-k "display or resolve_tz"`（4 个，含 render_markdown 的 display 测试，选择器重叠可接受） |
| A5 `render_markdown` 首行 + 旧 meta 容错 | Task 3 | `-k render_markdown`（3 个，含既有 1 个） |
| A6 CLI `--json` 新字段 / `--tz` / `--idle-threshold` / 非法值 / 分支回退 | Task 3 | `-k main`（6 个，含既有 2 个） |
| A7 SKILL.md 模板契约 + CHANGELOG + 既有 8 个契约 | Task 4 | `tests/unit/test_session_finalize_contracts.py`（10 个） |
| A8 失败分支不变 + 全仓回归 + lint + 格式 | Task 5 | 全仓 pytest / ruff / black |
| U1 复现文件数字对账 | Task 6 | worktree 内裸 `python3` 跑脚本，默认 + `--tz utc` |
| U2 真实 skill 端到端 | Task 7 | post-merge 主 checkout 新会话触发 `session-finalize` |

每个实现 task（1–4）都有验收归属；每个验收 ID 都有对应 task。
