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
from dataclasses import dataclass, replace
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
MAX_REFS = 5
MAX_ASSISTANT_REFS = 3
MAX_HEADING_REFS = 2
MAX_REF_TITLE = 60
MAX_SCAN_CHARS = 200_000
MAX_JSON_DECODES = 2_000

_SKILL_CLOSED_RE = re.compile(r"<skill\b[^>]*>.*?</skill\s*>", re.S)
_SKILL_UNCLOSED_RE = re.compile(r"<skill\b[^>]*>.*\Z", re.S)
_GITHUB_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/(\d+)"
    r"(?:[/?#][A-Za-z0-9._~:/?#@!$&*+;=%-]*)?",
    re.I,
)
_SLUG_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)(?![A-Za-z0-9_])"
)
_BARE_REF_RE = re.compile(r"(?<![A-Za-z0-9_&])#(\d+)(?![A-Za-z0-9_])")
_HEREDOC_START_RE = re.compile(r"(?<!<)<<(?!<)-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_GH_QUERY_RE = re.compile(r"\bgh\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*(issue|pr|api)\b")
_GH_REPO_FLAG_RE = re.compile(
    r"(?:^|\s)(?:-R\s+|--repo(?:=|\s+))([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\b"
)
_CD_RE = re.compile(r"(?:^|[;&\n])\s*cd\s+([^\s;&|\n]+)")
_SAFE_CD_PATH_RE = re.compile(r"^[~A-Za-z0-9_./-]+$")
_GH_SUBCMD_RE = re.compile(
    r"\bgh\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*"
    r"(?:(issue)\s+(?:view|edit|comment|close|reopen|develop|pin|unpin|lock|unlock|transfer)"
    r"|(pr)\s+(?:view|edit|comment|close|reopen|merge|checkout|checks|diff|ready|review))"
    r"(?:\s+(?:-R|--repo)(?:=|\s+)\S+)*\s+(\d+)\b"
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
    record_id: str = ""


@dataclass(frozen=True)
class Stage:
    index: int
    user_text: str
    turns: tuple[Turn, ...] = ()
    refs: tuple[dict[str, Any], ...] = ()


def _record_key(record: dict) -> str:
    rid = record.get("id")
    if isinstance(rid, str) and rid:
        return rid
    step_index = record.get("step_index")
    if isinstance(step_index, int) and not isinstance(step_index, bool):
        return f"step:{step_index}"
    return f"ts:{_raw_timestamp(record) or ''}"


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


def strip_skill_blocks(text: str) -> str:
    """Remove injected `<skill ...>...</skill>` blocks (closed or unclosed, multiline)."""
    if not text or "<skill" not in text:
        return text
    cleaned = _SKILL_CLOSED_RE.sub("", text)
    return _SKILL_UNCLOSED_RE.sub("", cleaned)


def extract_text_refs(text: str) -> list[dict[str, Any]]:
    """Extract GitHub issue/PR references from text while filtering noise."""
    if not text:
        return []
    hits: list[tuple[int, dict[str, Any]]] = []
    occupied: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(s < end and start < e for s, e in occupied)

    for match in _GITHUB_URL_RE.finditer(text):
        owner, repo, kind_raw, num_str = match.groups()
        kind = "pr" if kind_raw.lower() == "pull" else "issue"
        number = int(num_str)
        if number <= 0:
            continue
        occupied.append(match.span())
        hits.append(
            (
                match.start(),
                {
                    "ref": f"{owner}/{repo}#{number}",
                    "kind": kind,
                    "number": number,
                    "repo": repo.lower(),
                },
            )
        )

    for match in _SLUG_REF_RE.finditer(text):
        if _overlaps(*match.span()):
            continue
        owner, repo, num_str = match.groups()
        number = int(num_str)
        if number <= 0:
            continue
        occupied.append(match.span())
        hits.append(
            (
                match.start(),
                {
                    "ref": f"{owner}/{repo}#{number}",
                    "kind": None,
                    "number": number,
                    "repo": repo.lower(),
                },
            )
        )

    for match in _BARE_REF_RE.finditer(text):
        if _overlaps(*match.span()):
            continue
        number = int(match.group(1))
        if number <= 0:
            continue
        hits.append(
            (
                match.start(),
                {
                    "ref": f"#{number}",
                    "kind": None,
                    "number": number,
                    "repo": None,
                },
            )
        )

    hits.sort(key=lambda pair: pair[0])
    return [item for _, item in hits]


def _extract_github_url_refs(text: str) -> list[dict[str, Any]]:
    """Refs that come from genuine github.com issue/PR URLs only.

    Unlike `extract_text_refs` this never yields bare `#N` or `owner/repo#N`
    slug refs, so callers can treat a hit as proof the author pasted a real
    URL (e.g. to bypass the assistant mention threshold).
    """
    refs: list[dict[str, Any]] = []
    for match in _GITHUB_URL_RE.finditer(text):
        owner, repo, kind_raw, num_str = match.groups()
        number = int(num_str)
        if number <= 0:
            continue
        kind = "pr" if kind_raw.lower() == "pull" else "issue"
        refs.append(
            {
                "ref": f"{owner}/{repo}#{number}",
                "kind": kind,
                "number": number,
                "repo": repo.lower(),
            }
        )
    return refs


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc body lines so example commands or issue bodies are not parsed as shell ops."""
    if "<<" not in command:
        return command
    kept: list[str] = []
    delimiter: str | None = None
    for line in command.splitlines():
        if delimiter is not None:
            if line.strip() == delimiter:
                delimiter = None
            continue
        kept.append(line)
        match = _HEREDOC_START_RE.search(line)
        if match:
            delimiter = match.group(1)
    return "\n".join(kept)


def _repo_from_cd_path(path_text: str) -> str | None:
    """Extract lowercase repo short name from a plain `cd <path>` target."""
    if not _SAFE_CD_PATH_RE.match(path_text):
        return None
    normalized = path_text.rstrip("/")
    if not normalized or normalized in (".", "..", "~"):
        return None
    wt_parts = re.split(r"(?:^|/)(?:\.pi/)?\.?worktrees(?:/|$)", normalized, maxsplit=1)
    if len(wt_parts) == 2:
        prefix = wt_parts[0].rstrip("/")
        if not prefix or prefix in (".", "..", "~"):
            return None
        name = prefix.rsplit("/", 1)[-1].lower()
        return name if name not in ("", ".", "..", "~") else None
    name = normalized.rsplit("/", 1)[-1].lower()
    return name if name not in ("", ".", "..", "~") else None


def parse_gh_command(command: str) -> dict[str, Any]:
    """Parse a shell command for `gh` query intent, repo hint, kind, and single-ref ops."""
    if not isinstance(command, str) or not command.strip():
        return {"is_gh_query": False, "repo": None, "kind": None, "refs": []}
    cleaned = _strip_heredoc_bodies(command)
    gh_match = _GH_QUERY_RE.search(cleaned)
    url_refs = _extract_github_url_refs(cleaned)
    if gh_match is None and not url_refs:
        return {"is_gh_query": False, "repo": None, "kind": None, "refs": []}

    cmd_kind: str | None = None
    if gh_match is not None:
        token = gh_match.group(1).lower()
        if token in ("issue", "pr"):
            cmd_kind = token
        elif token == "api":
            if "/pulls" in cleaned:
                cmd_kind = "pr"
            elif "/issues" in cleaned:
                cmd_kind = "issue"
    elif url_refs:
        cmd_kind = url_refs[0]["kind"]

    repo: str | None = None
    flag_match = _GH_REPO_FLAG_RE.search(cleaned)
    if flag_match is not None:
        repo = flag_match.group(1).rsplit("/", 1)[-1].lower()
    elif url_refs and url_refs[0]["repo"]:
        repo = url_refs[0]["repo"]
    elif gh_match is not None:
        prefix = cleaned[: gh_match.start()]
        cd_matches = list(_CD_RE.finditer(prefix))
        if cd_matches:
            repo = _repo_from_cd_path(cd_matches[-1].group(1))

    refs: list[dict[str, Any]] = []
    seen_numbers: set[int] = set()
    for match in _GH_SUBCMD_RE.finditer(cleaned):
        issue_kw, pr_kw, num_str = match.groups()
        number = int(num_str)
        if number <= 0 or number in seen_numbers:
            continue
        seen_numbers.add(number)
        kind = "pr" if pr_kw else "issue"
        refs.append({"ref": f"#{number}", "kind": kind, "number": number, "repo": repo})
    for item in url_refs:
        if item["number"] in seen_numbers:
            continue
        seen_numbers.add(item["number"])
        refs.append(item)

    return {"is_gh_query": True, "repo": repo, "kind": cmd_kind, "refs": refs}


_PLAIN_TITLE_RE = re.compile(r"^title:\t(.+)$", re.M)
_TSV_ISSUE_RE = re.compile(r"^(\d+)\t(OPEN|CLOSED|MERGED)\t([^\t\r\n]+)", re.M)
_TSV_PR_RE = re.compile(r"^(\d+)\t([^\t\r\n]+)\t[^\t\r\n]+\t(OPEN|CLOSED|MERGED|DRAFT)\b", re.M)
_TRUNC_NUM_RE = re.compile(r'(?<!\\)"number"\s*:\s*(\d+)')
_TRUNC_TITLE_RE = re.compile(r'(?<!\\)"title"\s*:\s*"((?:[^"\\]|\\.)*)"')
_MILESTONE_KEY_RE = re.compile(r'(?<!\\)"milestone"\s*:\s*\{')


def _find_milestone_spans(scan: str, decoder: json.JSONDecoder) -> list[tuple[int, int]]:
    """Locate character spans `(start, end)` of nested `"milestone": { ... }` objects."""
    spans: list[tuple[int, int]] = []
    for match in _MILESTONE_KEY_RE.finditer(scan):
        brace_start = match.end() - 1
        try:
            _, end = decoder.raw_decode(scan, brace_start)
        except json.JSONDecodeError:
            end = len(scan)
        spans.append((brace_start, end))
    return spans


def _span_end_for(offset: int, spans: list[tuple[int, int]]) -> int | None:
    for start, end in spans:
        if start <= offset < end:
            return end
    return None


def _mask_spans(text: str, spans: list[tuple[int, int]]) -> str:
    if not spans:
        return text
    parts: list[str] = []
    cursor = 0
    for start, end in spans:
        if end <= cursor:
            continue
        seg_start = max(start, cursor)
        parts.append(text[cursor:seg_start])
        parts.append("{}")
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


def _normalize_title(value: str) -> str:
    return " ".join(value.split())


def _titles_compatible(first: str, second: str) -> bool:
    a = first.strip().rstrip("…").rstrip(".").strip()
    b = second.strip().rstrip("…").rstrip(".").strip()
    if not a or not b:
        return False
    return a.startswith(b) or b.startswith(a)


def _infer_json_kind_and_repo(
    obj: dict[str, Any], default_kind: str, default_repo: str | None
) -> tuple[str, str | None]:
    kind = default_kind
    repo = default_repo
    for key in ("html_url", "url"):
        val = obj.get(key)
        if isinstance(val, str):
            match = _GITHUB_URL_RE.search(val)
            if match:
                repo = match.group(2).lower()
                kind = "pr" if match.group(3).lower() == "pull" else "issue"
                return kind, repo
    if obj.get("pull_request"):
        kind = "pr"
    return kind, repo


def _is_milestone_object(node: dict[str, Any]) -> bool:
    """True when the object's own url/html_url points at a GitHub milestone."""
    for key in ("url", "html_url"):
        val = node.get(key)
        if isinstance(val, str) and "/milestone" in val.lower():
            return True
    return False


def _walk_json_titles(
    node: Any,
    default_kind: str,
    default_repo: str | None,
    fallback_number: int | None,
    results: list[dict[str, Any]],
) -> None:
    if isinstance(node, list):
        for item in node:
            _walk_json_titles(item, default_kind, default_repo, None, results)
        return
    if not isinstance(node, dict):
        return
    raw_title = node.get("title")
    raw_num = node.get("number")
    number: int | None = None
    if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num > 0:
        number = raw_num
    elif fallback_number is not None and isinstance(raw_title, str) and raw_title.strip():
        number = fallback_number
    if number is not None and isinstance(raw_title, str) and not _is_milestone_object(node):
        title = _normalize_title(raw_title)
        if title:
            kind, repo = _infer_json_kind_and_repo(node, default_kind, default_repo)
            results.append({"number": number, "title": title, "kind": kind, "repo": repo})
    for key, value in node.items():
        # Milestone objects carry their own number/title pair; recursing into
        # them would misreport the milestone as an issue/PR.
        if key == "milestone" or not isinstance(value, (dict, list)):
            continue
        _walk_json_titles(value, default_kind, default_repo, None, results)


def parse_gh_titles(text: str, cmd_info: dict[str, Any]) -> list[dict[str, Any]]:
    """Parse issue/PR titles from a single `gh` toolResult across 4 offline formats."""
    if not isinstance(text, str) or not text.strip():
        return []
    scan = text[:MAX_SCAN_CHARS]
    default_kind = cmd_info.get("kind") or "issue"
    default_repo = cmd_info.get("repo")
    cmd_refs = cmd_info.get("refs") or []
    fallback_number = cmd_refs[0]["number"] if len(cmd_refs) == 1 else None

    entries: list[dict[str, Any]] = []
    captured_numbers: set[int] = set()

    # Layer 1: embedded JSON objects / arrays via bounded raw_decode scan
    decoder = json.JSONDecoder()
    milestone_spans = _find_milestone_spans(scan, decoder)
    pos = 0
    attempts = 0
    length = len(scan)
    while pos < length and attempts < MAX_JSON_DECODES:
        brace = scan.find("{", pos)
        bracket = scan.find("[", pos)
        if brace == -1 and bracket == -1:
            break
        if brace == -1:
            start = bracket
        elif bracket == -1:
            start = brace
        else:
            start = min(brace, bracket)
        milestone_end = _span_end_for(start, milestone_spans)
        if milestone_end is not None:
            pos = max(milestone_end, start + 1)
            continue
        attempts += 1
        try:
            obj, end = decoder.raw_decode(scan, start)
        except json.JSONDecodeError:
            pos = start + 1
            continue
        found: list[dict[str, Any]] = []
        _walk_json_titles(obj, default_kind, default_repo, fallback_number, found)
        for item in found:
            entries.append(item)
            captured_numbers.add(item["number"])
        pos = max(end, start + 1)

    # Layer 2: `gh issue/pr view` plain text (`title:\t...`)
    if fallback_number is not None and fallback_number not in captured_numbers:
        plain_match = _PLAIN_TITLE_RE.search(scan)
        if plain_match is not None:
            title = _normalize_title(plain_match.group(1))
            if title:
                entries.append(
                    {
                        "number": fallback_number,
                        "title": title,
                        "kind": default_kind,
                        "repo": default_repo,
                    }
                )
                captured_numbers.add(fallback_number)

    # Layer 3: `gh issue/pr list` plain TSV
    tsv_seen_lines: set[int] = set()
    if default_kind != "pr":
        for match in _TSV_ISSUE_RE.finditer(scan):
            number = int(match.group(1))
            title = _normalize_title(match.group(3))
            if number > 0 and title and number not in captured_numbers:
                entries.append(
                    {"number": number, "title": title, "kind": "issue", "repo": default_repo}
                )
                captured_numbers.add(number)
                tsv_seen_lines.add(match.start())
    for match in _TSV_PR_RE.finditer(scan):
        if match.start() in tsv_seen_lines:
            continue
        number = int(match.group(1))
        title = _normalize_title(match.group(2))
        if number > 0 and title and number not in captured_numbers:
            entries.append({"number": number, "title": title, "kind": "pr", "repo": default_repo})
            captured_numbers.add(number)

    # Layer 4: truncated JSON regex fallback (for numbers not captured in layer 1).
    # Mask milestone spans first so neither milestone numbers nor milestone titles
    # bleed into the outer issue's regex window, even when issue and milestone share a number.
    masked_scan = _mask_spans(scan, milestone_spans)
    num_matches = list(_TRUNC_NUM_RE.finditer(masked_scan))
    for idx, nmatch in enumerate(num_matches):
        number = int(nmatch.group(1))
        if number <= 0 or number in captured_numbers:
            continue
        seg_end = num_matches[idx + 1].start() if idx + 1 < len(num_matches) else len(masked_scan)
        segment = masked_scan[nmatch.end() : seg_end]
        tmatch = _TRUNC_TITLE_RE.search(segment)
        if tmatch is None:
            continue
        try:
            decoded = json.loads('"' + tmatch.group(1) + '"')
        except json.JSONDecodeError:
            continue
        title = _normalize_title(decoded)
        if title:
            entries.append(
                {"number": number, "title": title, "kind": default_kind, "repo": default_repo}
            )
            captured_numbers.add(number)

    return entries


def extract_title_index(
    records: Iterable[dict],
    fmt: str | None = None,
) -> dict[tuple[str | None, int], dict[str, Any]]:
    """Build an offline `(repo, number) -> {title, kind, repo}` index from `gh` tool outputs."""
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    calls_by_id: dict[str, dict[str, Any]] = {}
    history: dict[tuple[str | None, int], list[dict[str, Any]]] = {}

    if resolved_fmt == "antigravity":
        pending_queries: list[dict[str, Any] | None] = []
        for record in record_list:
            rtype = record.get("type")
            if rtype == "PLANNER_RESPONSE":
                pending_queries = []
                raw_calls = record.get("tool_calls")
                if isinstance(raw_calls, list):
                    for block in raw_calls:
                        info: dict[str, Any] | None = None
                        if isinstance(block, dict) and block.get("name") == "run_command":
                            args = block.get("args")
                            if isinstance(args, dict):
                                cmd = _decode_arg_str(args.get("CommandLine"))
                                if cmd:
                                    parsed = parse_gh_command(cmd)
                                    if parsed["is_gh_query"]:
                                        info = parsed
                        pending_queries.append(info)
            elif rtype == "GENERIC":
                if not pending_queries:
                    continue
                cmd_info = pending_queries.pop(0)
                if cmd_info is None or record.get("status") != "DONE":
                    continue
                text = record.get("content")
                if isinstance(text, str):
                    for item in parse_gh_titles(text, cmd_info):
                        key = (item["repo"], item["number"])
                        history.setdefault(key, []).append(item)
            elif rtype == "USER_INPUT":
                pending_queries = []
    else:
        for record in record_list:
            if record.get("type") != "message":
                continue
            message = record.get("message")
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = message.get("content")
            if role == "assistant" and isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "toolCall":
                        continue
                    call_id = block.get("id")
                    name = block.get("name")
                    args = block.get("arguments")
                    if not isinstance(call_id, str) or not call_id or name != "bash":
                        continue
                    if isinstance(args, dict) and isinstance(args.get("command"), str):
                        info = parse_gh_command(args["command"])
                        if info["is_gh_query"]:
                            calls_by_id[call_id] = info
            elif role == "toolResult":
                if message.get("isError") is True:
                    continue
                call_id = message.get("toolCallId")
                if not isinstance(call_id, str) or call_id not in calls_by_id:
                    continue
                text = _block_text(content)
                for item in parse_gh_titles(text, calls_by_id[call_id]):
                    key = (item["repo"], item["number"])
                    history.setdefault(key, []).append(item)

    index: dict[tuple[str | None, int], dict[str, Any]] = {}
    for key, items in history.items():
        latest = items[-1]
        compatible = [item for item in items if _titles_compatible(item["title"], latest["title"])]
        best_title = latest["title"]
        for item in compatible:
            if len(item["title"]) >= len(best_title):
                best_title = item["title"]
        index[key] = {
            "title": best_title,
            "kind": latest["kind"],
            "repo": key[0],
        }
    return index


def lookup_title(
    title_index: dict[tuple[str | None, int], dict[str, Any]],
    number: int,
    repo: str | None,
) -> dict[str, Any] | None:
    """Resolve a reference title: exact -> `(None, N)` -> cross-repo unique (only if repo is None)."""
    if repo is not None and (repo, number) in title_index:
        return title_index[(repo, number)]
    if (None, number) in title_index:
        return title_index[(None, number)]
    if repo is not None:
        return None
    matches = [entry for (_, num), entry in title_index.items() if num == number]
    if not matches:
        return None
    for i, first in enumerate(matches):
        for second in matches[i + 1 :]:
            if not _titles_compatible(first["title"], second["title"]):
                return None
    best = matches[0]
    for entry in matches[1:]:
        if len(entry["title"]) >= len(best["title"]):
            best = entry
    return best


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
                    record_id=_record_key(record),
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
                    record_id=_record_key(record),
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
                record_id=_record_key(record),
            )
        )
    return turns


def group_records_by_stage(
    records: Iterable[dict], fmt: str | None = None
) -> dict[str, list[dict]]:
    """Bucket activity-branch records by qualifying non-empty user message boundary."""
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    buckets: dict[str, list[dict]] = {}
    current_key = ""
    for record in record_list:
        if resolved_fmt == "antigravity":
            if record.get("type") == "USER_INPUT":
                if _extract_antigravity_user_text(record.get("content")):
                    current_key = _record_key(record)
        elif record.get("type") == "message":
            message = record.get("message")
            if isinstance(message, dict) and message.get("role") == "user":
                if _block_text(message.get("content")).strip():
                    current_key = _record_key(record)
        buckets.setdefault(current_key, []).append(record)
    return buckets


def extract_stage_refs(
    stage_records: Iterable[dict],
    title_index: dict[tuple[str | None, int], dict[str, Any]],
    fmt: str | None = None,
) -> list[dict[str, Any]]:
    """Discover per-stage issue/PR refs by priority (user > command > assistant) and resolve titles."""
    record_list = list(stage_records)
    resolved_fmt = fmt or detect_format(record_list)
    user_candidates: list[dict[str, Any]] = []
    cmd_candidates: list[dict[str, Any]] = []
    asst_url_candidates: list[dict[str, Any]] = []
    asst_bare_counts: dict[int, int] = {}
    asst_bare_first: dict[int, tuple[int, dict[str, Any]]] = {}
    asst_seq = 0

    def _collect_assistant_text(text: str) -> None:
        nonlocal asst_seq
        for item in _extract_github_url_refs(text):
            asst_url_candidates.append({**item, "source": "assistant"})
        for item in extract_text_refs(text):
            if item["kind"] is not None:
                # Genuine github.com URL (slug/bare refs carry kind=None);
                # already captured above, so do not double count it.
                continue
            num = item["number"]
            asst_bare_counts[num] = asst_bare_counts.get(num, 0) + 1
            if num not in asst_bare_first:
                asst_bare_first[num] = (asst_seq, {**item, "source": "assistant"})
                asst_seq += 1

    for record in record_list:
        if resolved_fmt == "antigravity":
            rtype = record.get("type")
            if rtype == "USER_INPUT":
                stripped = strip_skill_blocks(_extract_antigravity_user_text(record.get("content")))
                for item in extract_text_refs(stripped):
                    user_candidates.append({**item, "source": "user"})
            elif rtype == "PLANNER_RESPONSE":
                raw_content = record.get("content")
                if isinstance(raw_content, str) and raw_content:
                    _collect_assistant_text(raw_content)
                raw_calls = record.get("tool_calls")
                if isinstance(raw_calls, list):
                    for block in raw_calls:
                        if not isinstance(block, dict):
                            continue
                        name = block.get("name")
                        args = block.get("args")
                        if not isinstance(args, dict):
                            continue
                        if name == "run_command":
                            cmd = _decode_arg_str(args.get("CommandLine"))
                            if cmd:
                                cmd_info = parse_gh_command(cmd)
                                for item in cmd_info["refs"]:
                                    cmd_candidates.append({**item, "source": "command"})
                        url_val = _decode_arg_str(args.get("url") or args.get("Url"))
                        if url_val:
                            for item in _extract_github_url_refs(url_val):
                                cmd_candidates.append({**item, "source": "command"})
            continue

        if record.get("type") != "message":
            continue
        message = record.get("message")
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        content = message.get("content")
        if role == "user":
            stripped = strip_skill_blocks(_block_text(content))
            for item in extract_text_refs(stripped):
                user_candidates.append({**item, "source": "user"})
        elif role == "assistant":
            _collect_assistant_text(_block_text(content))
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict) or block.get("type") != "toolCall":
                        continue
                    name = block.get("name")
                    args = block.get("arguments")
                    if not isinstance(args, dict):
                        continue
                    if name == "bash" and isinstance(args.get("command"), str):
                        cmd_info = parse_gh_command(args["command"])
                        for item in cmd_info["refs"]:
                            cmd_candidates.append({**item, "source": "command"})
                    url_val = args.get("url")
                    if isinstance(url_val, str):
                        for item in _extract_github_url_refs(url_val):
                            cmd_candidates.append({**item, "source": "command"})
                    urls_val = args.get("urls")
                    if isinstance(urls_val, list):
                        for entry in urls_val:
                            if isinstance(entry, str):
                                for item in _extract_github_url_refs(entry):
                                    cmd_candidates.append({**item, "source": "command"})

    frequent_bare = sorted(
        (
            (-asst_bare_counts[num], first_idx, item)
            for num, (first_idx, item) in asst_bare_first.items()
            if asst_bare_counts[num] >= 2
        ),
        key=lambda row: (row[0], row[1]),
    )
    asst_ordered = asst_url_candidates + [item for _, _, item in frequent_bare]

    selected: list[dict[str, Any]] = []
    selected_by_num: dict[int, dict[str, Any]] = {}

    def _add(candidates: list[dict[str, Any]], cap: int | None = None) -> None:
        added = 0
        for cand in candidates:
            num = cand["number"]
            existing = selected_by_num.get(num)
            if existing is not None:
                if existing["repo"] is None and cand["repo"] is not None:
                    existing["repo"] = cand["repo"]
                if cand["kind"] == "pr":
                    existing["kind"] = "pr"
                elif existing["kind"] is None and cand["kind"] is not None:
                    existing["kind"] = cand["kind"]
                continue
            if len(selected) >= MAX_REFS:
                continue
            if cap is not None and added >= cap:
                continue
            entry_copy = dict(cand)
            selected_by_num[num] = entry_copy
            selected.append(entry_copy)
            added += 1

    _add(user_candidates)
    _add(cmd_candidates)
    _add(asst_ordered, cap=MAX_ASSISTANT_REFS)

    resolved: list[dict[str, Any]] = []
    for item in selected:
        number = item["number"]
        repo_hint = item["repo"]
        kind_hint = item["kind"]
        entry = lookup_title(title_index, number, repo_hint)
        title = entry["title"] if entry is not None else None
        final_repo = repo_hint if repo_hint is not None else (entry["repo"] if entry else None)
        if kind_hint == "pr":
            final_kind = "pr"
        elif entry is not None and entry.get("kind") in ("issue", "pr"):
            final_kind = entry["kind"]
        else:
            final_kind = kind_hint or "issue"
        resolved.append(
            {
                "ref": item["ref"],
                "kind": final_kind,
                "number": number,
                "repo": final_repo,
                "title": title,
                "source": item["source"],
            }
        )
    return resolved


def build_stages(
    records: Iterable[dict], max_stages: int = MAX_STAGES, fmt: str | None = None
) -> list[Stage]:
    """Segment activity-branch records into stages and attach resolved per-stage refs."""
    record_list = list(records)
    resolved_fmt = fmt or detect_format(record_list)
    turns = load_turns(record_list, fmt=resolved_fmt)
    stages = segment_stages(turns, max_stages=max_stages)
    if not stages:
        return []
    title_index = extract_title_index(record_list, fmt=resolved_fmt)
    buckets = group_records_by_stage(record_list, fmt=resolved_fmt)
    has_leading = bool(turns and turns[0].role != "user")
    enriched: list[Stage] = []
    for stage in stages:
        stage_records: list[dict] = []
        if has_leading and stage.index == 1 and "" in buckets:
            stage_records.extend(buckets[""])
        seen_keys: set[str] = set()
        for turn in stage.turns:
            if turn.role == "user" and turn.record_id and turn.record_id not in seen_keys:
                seen_keys.add(turn.record_id)
                stage_records.extend(buckets.get(turn.record_id, ()))
        refs = extract_stage_refs(stage_records, title_index, fmt=resolved_fmt)
        enriched.append(replace(stage, refs=tuple(refs)))
    return enriched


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
        "refs": [dict(item) for item in stage.refs],
    }


def _format_heading_ref(item: dict[str, Any]) -> str:
    number = item["number"]
    repo = item.get("repo")
    is_pr = item.get("kind") == "pr"
    if repo:
        prefix = f"{repo} PR #{number}" if is_pr else f"{repo}#{number}"
    else:
        prefix = f"PR #{number}" if is_pr else f"#{number}"
    short_title = _truncate(str(item["title"]), MAX_REF_TITLE)
    return f"{prefix} {short_title}"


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
        resolved_refs = [item for item in summary.get("refs", []) if item.get("title")][
            :MAX_HEADING_REFS
        ]
        heading = f"### 阶段 {stage.index} — {request}"
        if resolved_refs:
            heading += "（" + "；".join(_format_heading_ref(item) for item in resolved_refs) + "）"
        lines.extend(
            [
                "",
                heading,
                f"- 诉求：{request}",
                f"- 动作：{detail}",
                f"- 结论：{summary['last_assistant_text'] or '（无）'}",
            ]
        )
    return "\n".join(lines).strip() + "\n"


def _build_journey_with_stages(
    records: Iterable[dict],
    meta: dict,
    max_stages: int = MAX_STAGES,
    fmt: str | None = None,
) -> tuple[dict, list[Stage]]:
    """Build the JSON payload and the enriched stage list with a single scan.

    ``main`` needs both the payload and the stages it renders, so sharing one
    computation here avoids a second full ``build_stages`` pass (which would
    re-scan every record and rebuild the title index). Turn stats are derived
    from the stages themselves: every turn lands in exactly one stage, so no
    separate ``load_turns`` pass is needed.
    """
    record_list = list(records)
    stages = build_stages(record_list, max_stages=max_stages, fmt=fmt)
    turns = [turn for stage in stages for turn in stage.turns]
    summaries = [stage_summary(stage) for stage in stages]
    written = {
        call.target for turn in turns for call in turn.tool_calls if call.is_write and call.target
    }
    payload_meta = dict(meta)
    payload_meta["user_turns"] = sum(1 for turn in turns if turn.role == "user")
    payload_meta["changed_files"] = len(written)
    return {"meta": payload_meta, "stages": summaries}, stages


def build_journey(
    records: Iterable[dict],
    meta: dict,
    max_stages: int = MAX_STAGES,
    fmt: str | None = None,
) -> dict:
    return _build_journey_with_stages(records, meta, max_stages=max_stages, fmt=fmt)[0]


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
    payload, stages = _build_journey_with_stages(branch, meta, args.max_stages, fmt=fmt)
    if args.as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(stages, payload["meta"]), end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
