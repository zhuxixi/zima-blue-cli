#!/usr/bin/env python3
"""Render a readable journey from a Pi or Antigravity session JSONL file.

The extractor keeps three layers apart: record loading (IO), pure
normalisation/segmentation, and rendering. Only `load_records` and `main`
touch the filesystem, which keeps the rest unit-testable with plain dicts.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime, timezone, tzinfo
from pathlib import Path
from typing import Any, Iterable

MAX_TEXT = 120
MAX_STAGES = 8
MAX_FILES = 5
DEFAULT_IDLE_THRESHOLD = 600
WRITE_TOOLS = frozenset({"write", "edit", "write_file", "edit_file"})
ANTIGRAVITY_ACTIVITY_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE", "GENERIC"})
ANTIGRAVITY_TURN_TYPES = frozenset({"USER_INPUT", "PLANNER_RESPONSE"})
_USER_REQUEST_RE = re.compile(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", re.DOTALL)
_TARGET_KEYS = (
    "path",
    "Path",
    "file_path",
    "command",
    "CommandLine",
    "pattern",
    "query",
    "url",
    "focus",
)


@dataclass(frozen=True)
class ToolCall:
    name: str
    target: str
    is_write: bool


@dataclass(frozen=True)
class Turn:
    role: str
    timestamp: str
    text: str
    tool_calls: tuple[ToolCall, ...] = ()


@dataclass(frozen=True)
class Stage:
    index: int
    user_text: str
    turns: tuple[Turn, ...] = ()


def load_records(path: Path) -> tuple[list[dict], int]:
    """Parse a JSONL session file, skipping malformed lines."""
    records: list[dict] = []
    skipped = 0
    if not path.is_file():
        return [], 0
    with path.open(encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                skipped += 1
                continue
            if isinstance(record, dict):
                records.append(record)
            else:
                skipped += 1
    return records, skipped


def detect_format(records: Iterable[dict]) -> str:
    """Auto-detect whether ``records`` come from Pi or Antigravity.

    Pi logs emit ``type == "message"`` (and ``id``/``parentId`` tree nodes).
    Antigravity ``transcript.jsonl`` logs emit ``USER_INPUT`` /
    ``PLANNER_RESPONSE`` / ``GENERIC`` records with ``step_index`` and
    ``created_at``. Defaults to ``"pi"`` when ambiguous.
    """
    has_step_index = False
    for record in records:
        rtype = record.get("type")
        if rtype == "message":
            return "pi"
        if rtype in ANTIGRAVITY_TURN_TYPES:
            return "antigravity"
        if "step_index" in record and "created_at" in record:
            has_step_index = True
    return "antigravity" if has_step_index else "pi"


def has_session_records(records: Iterable[dict], fmt: str) -> bool:
    """Return True if ``records`` contain at least one conversational entry."""
    if fmt == "antigravity":
        return any(record.get("type") in ANTIGRAVITY_TURN_TYPES for record in records)
    return any(record.get("type") == "message" for record in records)


def _raw_timestamp(record: dict) -> Any:
    """Return the raw timestamp value from either Pi or Antigravity records."""
    if record.get("timestamp"):
        return record["timestamp"]
    if record.get("created_at"):
        return record["created_at"]
    return None


def select_active_branch(records: list[dict], fmt: str | None = None) -> tuple[list[dict], bool]:
    """Keep the parent chain that ends at the last record.

    Antigravity transcripts are strictly linear (ordered by ``step_index``) and
    never branch, so they are returned as-is with ``fallback=False``.

    For Pi trees, a root record (missing or null ``parentId``) is a normal
    terminus. A ``parentId`` that points at a record absent from the file means
    the tree is incomplete: fall back to file order and report it via the
    boolean.
    """
    if not records:
        return [], False
    resolved_fmt = fmt or detect_format(records)
    if resolved_fmt == "antigravity":
        return list(records), False
    by_id = {record["id"]: record for record in records if isinstance(record.get("id"), str)}
    last_id = records[-1].get("id")
    if not isinstance(last_id, str) or last_id not in by_id:
        return list(records), True
    wanted: set[str] = set()
    current: str | None = last_id
    while current is not None:
        if current in wanted or current not in by_id:
            return list(records), True
        wanted.add(current)
        parent = by_id[current].get("parentId")
        if parent is None:
            break
        if not isinstance(parent, str):
            return list(records), True
        current = parent
    return [record for record in records if record.get("id") in wanted], False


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


def activity_events(records: Iterable[dict], fmt: str | None = None) -> list[datetime]:
    """Timestamps of conversational/tool activity entries, sorted ascending.

    For Pi logs, only ``type == "message"`` entries count as activity (``custom``
    / ``session_info`` are excluded). For Antigravity transcripts,
    ``USER_INPUT``, ``PLANNER_RESPONSE``, and ``GENERIC`` (tool results) count
    as activity.
    """
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    events = []
    for record in record_list:
        if resolved_fmt == "antigravity":
            if record.get("type") not in ANTIGRAVITY_ACTIVITY_TYPES:
                continue
        elif record.get("type") != "message":
            continue
        parsed = parse_timestamp(_raw_timestamp(record))
        if parsed is not None:
            events.append(parsed)
    events.sort()
    return events


def user_message_bounds(records: Iterable[dict], fmt: str | None = None) -> tuple[str, str]:
    """Raw ``first_user_ts`` / ``last_user_ts`` strings; ``("", "")`` when absent."""
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    first = ""
    last = ""
    for record in record_list:
        if resolved_fmt == "antigravity":
            if record.get("type") != "USER_INPUT":
                continue
        else:
            if record.get("type") != "message":
                continue
            message = record.get("message")
            if not isinstance(message, dict) or message.get("role") != "user":
                continue
        raw = _raw_timestamp(record)
        if not isinstance(raw, str) or parse_timestamp(raw) is None:
            continue
        if not first:
            first = raw
        last = raw
    return first, last


def compute_time_stats(records: list[dict], idle_threshold: int, fmt: str | None = None) -> dict:
    """Wall-clock span, active time and idle diagnostics for a record list.

    ``first_ts`` / ``last_ts`` keep their original meaning: the first and last
    record in file order that carries a timestamp, as raw strings. ``duration``
    spans every parseable timestamp. ``active`` sums only the gaps between
    consecutive activity entries that are ``<= idle_threshold``; larger gaps
    count as idle for their whole length.
    """
    resolved_fmt = fmt or detect_format(records)
    raw_stamps = [str(val) for val in (_raw_timestamp(record) for record in records) if val]
    parsed_all = [
        parsed for parsed in (parse_timestamp(raw) for raw in raw_stamps) if parsed is not None
    ]
    unparsed = len(raw_stamps) - len(parsed_all)
    duration = int((max(parsed_all) - min(parsed_all)).total_seconds()) if parsed_all else 0
    events = activity_events(records, fmt=resolved_fmt)
    gaps = [(events[i + 1] - events[i]).total_seconds() for i in range(len(events) - 1)]
    active = int(sum(gap for gap in gaps if gap <= idle_threshold))
    max_gap = int(max(gaps)) if gaps else 0
    first_user_ts, last_user_ts = user_message_bounds(records, fmt=resolved_fmt)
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


def _truncate(value: str, limit: int = MAX_TEXT) -> str:
    text = " ".join(value.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _block_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if isinstance(block, dict) and block.get("type") == "text":
            text = block.get("text")
            if isinstance(text, str) and text.strip():
                parts.append(text)
    return "\n".join(parts)


def _tool_calls(content: Any) -> tuple[ToolCall, ...]:
    if not isinstance(content, list):
        return ()
    calls = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") != "toolCall":
            continue
        name = block.get("name")
        if not isinstance(name, str):
            continue
        args = block.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        target = ""
        for key in ("path", "file_path", "command", "pattern", "url"):
            value = args.get(key)
            if isinstance(value, str) and value:
                target = value
                break
        calls.append(ToolCall(name=name, target=_truncate(target), is_write=name in WRITE_TOOLS))
    return tuple(calls)


def _decode_arg_str(value: Any) -> str:
    """Unwrap one layer of JSON string encoding used by Antigravity tool args."""
    if not isinstance(value, str):
        return ""
    stripped = value.strip()
    if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return value
        if isinstance(decoded, str):
            return decoded
    return value


def _extract_antigravity_user_text(raw: Any) -> str:
    """Extract clean user prompt text from Antigravity ``USER_INPUT`` content."""
    if not isinstance(raw, str):
        return ""
    match = _USER_REQUEST_RE.search(raw)
    if match:
        return match.group(1).strip()
    return raw.strip()


def _antigravity_tool_calls(raw_calls: Any) -> tuple[ToolCall, ...]:
    if not isinstance(raw_calls, list):
        return ()
    calls = []
    for block in raw_calls:
        if not isinstance(block, dict):
            continue
        name = block.get("name")
        if not isinstance(name, str) or not name:
            continue
        args = block.get("args") or {}
        if not isinstance(args, dict):
            args = {}
        target = ""
        for key in _TARGET_KEYS:
            value = _decode_arg_str(args.get(key))
            if value:
                target = value
                break
        calls.append(ToolCall(name=name, target=_truncate(target), is_write=name in WRITE_TOOLS))
    return tuple(calls)


def extract_agent_model(records: Iterable[dict], fmt: str | None = None) -> str:
    """Return the last recorded model identifier, or ``""`` when unavailable."""
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    for record in reversed(record_list):
        if resolved_fmt == "antigravity":
            if record.get("type") != "PLANNER_RESPONSE":
                continue
            model = record.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
        else:
            if record.get("type") != "message":
                continue
            message = record.get("message")
            if not isinstance(message, dict) or message.get("role") != "assistant":
                continue
            model = message.get("model")
            provider = message.get("provider")
            if isinstance(model, str) and model.strip():
                if isinstance(provider, str) and provider.strip():
                    return f"{provider.strip()}/{model.strip()}"
                return model.strip()
    return ""


def _load_antigravity_turns(records: Iterable[dict]) -> list[Turn]:
    turns: list[Turn] = []
    for record in records:
        rtype = record.get("type")
        if rtype == "USER_INPUT":
            text = _extract_antigravity_user_text(record.get("content"))
            if not text:
                continue
            turns.append(
                Turn(
                    role="user",
                    timestamp=str(_raw_timestamp(record) or ""),
                    text=text,
                )
            )
        elif rtype == "PLANNER_RESPONSE":
            raw_content = record.get("content")
            text = raw_content.strip() if isinstance(raw_content, str) else ""
            calls = _antigravity_tool_calls(record.get("tool_calls"))
            if not text and not calls:
                continue
            turns.append(
                Turn(
                    role="assistant",
                    timestamp=str(_raw_timestamp(record) or ""),
                    text=text,
                    tool_calls=calls,
                )
            )
    return turns


def load_turns(records: Iterable[dict], fmt: str | None = None) -> list[Turn]:
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    if resolved_fmt == "antigravity":
        return _load_antigravity_turns(record_list)
    turns: list[Turn] = []
    for record in record_list:
        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content")
        text = _block_text(content).strip()
        calls = _tool_calls(content) if role == "assistant" else ()
        if not text and not calls:
            continue
        turns.append(
            Turn(
                role=role,
                timestamp=str(record.get("timestamp") or ""),
                text=text,
                tool_calls=calls,
            )
        )
    return turns


def segment_stages(turns: list[Turn], max_stages: int = MAX_STAGES) -> list[Stage]:
    groups: list[list[Turn]] = []
    for turn in turns:
        if turn.role == "user" or not groups:
            groups.append([turn])
        else:
            groups[-1].append(turn)
    while len(groups) > max_stages and len(groups) > 1:
        lengths = [sum(len(turn.text) for turn in group) for group in groups]
        best = min(range(len(groups) - 1), key=lambda i: (lengths[i] + lengths[i + 1], i))
        groups[best : best + 2] = [groups[best] + groups[best + 1]]
    stages = []
    for index, group in enumerate(groups, start=1):
        user_text = next((turn.text for turn in group if turn.role == "user"), "")
        stages.append(Stage(index=index, user_text=user_text, turns=tuple(group)))
    return stages


def stage_summary(stage: Stage) -> dict:
    tool_counts: dict[str, int] = {}
    written: list[str] = []
    for turn in stage.turns:
        for call in turn.tool_calls:
            tool_counts[call.name] = tool_counts.get(call.name, 0) + 1
            if call.is_write and call.target and call.target not in written:
                written.append(call.target)
    last_text = ""
    for turn in reversed(stage.turns):
        if turn.role == "assistant" and turn.text.strip():
            last_text = _truncate(turn.text)
            break
    return {
        "index": stage.index,
        "user_request": _truncate(stage.user_text),
        "tool_counts": tool_counts,
        "written_files": written[:MAX_FILES],
        "last_assistant_text": last_text,
    }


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
    for stage in stages:
        summary = stage_summary(stage)
        request = summary["user_request"] or "（无用户消息）"
        actions = "、".join(
            f"{name} ×{count}" for name, count in sorted(summary["tool_counts"].items())
        )
        detail = actions or "无工具调用"
        if summary["written_files"]:
            detail += "；写入 " + " / ".join(summary["written_files"])
        lines.extend(
            [
                "",
                f"### 阶段 {stage.index} — {request}",
                f"- 诉求：{request}",
                f"- 动作：{detail}",
                f"- 结论：{summary['last_assistant_text'] or '（无）'}",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def build_journey(
    records: Iterable[dict], meta: dict, max_stages: int = MAX_STAGES, fmt: str | None = None
) -> dict:
    turns = load_turns(records, fmt=fmt)
    stages = segment_stages(turns, max_stages=max_stages)
    summaries = [stage_summary(stage) for stage in stages]
    written = {
        call.target for turn in turns for call in turn.tool_calls if call.is_write and call.target
    }
    payload_meta = dict(meta)
    payload_meta["user_turns"] = sum(1 for turn in turns if turn.role == "user")
    payload_meta["changed_files"] = len(written)
    return {"meta": payload_meta, "stages": summaries}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render a Pi or Antigravity session journey")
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
    parser.add_argument(
        "--format",
        choices=("auto", "pi", "antigravity"),
        default="auto",
        dest="log_format",
        help="session transcript format (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    if args.idle_threshold <= 0:
        parser.error("--idle-threshold must be a positive number of seconds")

    path = Path(args.file).expanduser()
    records, skipped = load_records(path)
    fmt = detect_format(records) if args.log_format == "auto" else args.log_format
    if not records or not has_session_records(records, fmt):
        print(f"no session records: {path}", file=sys.stderr)
        return 2

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    branch, fallback = select_active_branch(records, fmt=fmt)
    tz = resolve_tz(args.tz)
    meta = compute_time_stats(branch, args.idle_threshold, fmt=fmt)
    meta.update(
        {
            "file": str(path),
            "format": fmt,
            "agent_model": extract_agent_model(branch, fmt=fmt),
            "records": len(branch),
            "skipped_lines": skipped,
            "branch_fallback": fallback,
            "tz": args.tz,
            "first_ts_display": display_timestamp(meta["first_ts"], tz),
            "last_ts_display": display_timestamp(meta["last_ts"], tz),
        }
    )
    payload = build_journey(branch, meta, args.max_stages, fmt=fmt)
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        stages = segment_stages(load_turns(branch, fmt=fmt), args.max_stages)
        print(render_markdown(stages, payload["meta"]), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
