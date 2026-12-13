# Session Finalize Journey Ref Topics Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `session-finalize` journey replay display the concrete problem behind referenced GitHub issues/PRs by extracting offline reference titles in `session_journey.py` and enforcing readable topic headings in `SKILL.md`.

**Architecture:** Keep `pi/session-finalize/scripts/session_journey.py` strictly three-layered (IO only in `load_records` and `main`, stdlib-only pure helpers, Markdown/JSON rendering). Decouple offline title indexing (`extract_title_index` from `toolCall`↔`toolResult` pairs across 4 `gh` output formats) from high-signal per-stage reference discovery (`extract_stage_refs` across skill-stripped user text, full `gh` commands, and assistant text), attach `refs` to merged `Stage` objects via `Turn.record_id`, surface resolved titles in `render_markdown()` headings without changing the 3-bullet contract, and update `SKILL.md` + `CHANGELOG.md` + contract tests.

**Tech Stack:** Python 3.10+ (stdlib only in `session_journey.py`), pytest, ruff, black (line-length 100), import-linter.

## Global Constraints

- Work strictly inside the worktree root (`<WT>`). Never touch the main checkout.
- Python 3.10+ compatible, PEP 8, type hints, black `--line-length 100`, ruff clean.
- `pi/session-finalize/scripts/session_journey.py` uses stdlib only; no network calls, no `gh` subprocess calls, no filesystem IO outside `load_records` and `main`.
- Backward compatibility red lines (existing 37 script tests + 10 contract tests must remain green):
  - `load_turns()` returns only `user`/`assistant` `Turn` objects (`toolResult` never enters `Turn` list).
  - `ToolCall` dataclass fields and equality stay unchanged.
  - `Turn` adds only defaulted `record_id: str = ""`; `Stage` adds only defaulted `refs: tuple[dict[str, Any], ...] = ()`.
  - `render_markdown()` keeps exactly 3 `- ` bullets per stage, each ≤ 130 chars, and tolerates legacy `Stage` / legacy `meta`.
  - `pi/session-finalize/SKILL.md` must never contain banned literals (`deepseek-v4`, `zai-coding-cn`, `/home/elling`).
- Tests must never read the real `$PI_SESSION_FILE` or invoke external `gh`.
- Spec reference: `docs/superpowers/specs/2026-12-13-session-journey-ref-topics-design.md` (v4).

## Acceptance Traceability Matrix

| Spec ID | Plan Task | Verification |
|---|---|---|
| A1, A2, A3 | Task 1 | `uv run pytest tests/unit/test_session_finalize_scripts.py -k "strip_skill_blocks or extract_text_refs or parse_gh_command" -q` (3 passed) |
| A4, A5 | Task 2 | `uv run pytest tests/unit/test_session_finalize_scripts.py -k "parse_gh_titles or extract_title_index or lookup_title" -q` (4 passed) |
| A6, A7, A8, A9 | Task 3 | `uv run pytest tests/unit/test_session_finalize_scripts.py -k "extract_stage_refs or build_journey or render_markdown or main" -q` (15 passed) |
| A10, A11, U1, U2 | Task 4 | `test_session_finalize_contracts.py` (12 passed) + full CI gates (A11) + repro file offline check (U1) + post-merge manual checklist (U2) |

---

### Task 1: Pure Text & `gh` Command Parsers (`A1`, `A2`, `A3`)

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py:1-50` (add `re` import, constants, and pure helpers `strip_skill_blocks`, `extract_text_refs`, `parse_gh_command`)
- Test: `tests/unit/test_session_finalize_scripts.py` (append 3 unit tests covering A1, A2, A3)

**Interfaces:**
- Consumes: stdlib `re`
- Produces:
  - Constants: `MAX_REFS = 5`, `MAX_ASSISTANT_REFS = 3`, `MAX_HEADING_REFS = 2`, `MAX_REF_TITLE = 60`, `MAX_SCAN_CHARS = 200_000`, `MAX_JSON_DECODES = 2_000`
  - `strip_skill_blocks(text: str) -> str`
  - `extract_text_refs(text: str) -> list[dict[str, Any]]` — each item: `{"ref": str, "kind": str | None, "number": int, "repo": str | None}`
  - `parse_gh_command(command: str) -> dict[str, Any]` — returns `{"is_gh_query": bool, "repo": str | None, "kind": str | None, "refs": list[dict[str, Any]]}`

- [ ] **Step 1: Write the failing unit tests for A1, A2, A3**

Append to `tests/unit/test_session_finalize_scripts.py`:

```python
def test_strip_skill_blocks_removes_closed_unclosed_and_keeps_plain():
    assert (
        journey.strip_skill_blocks('<skill name="a">#309</skill>\n#244').strip()
        == "#244"
    )
    multiline = '<skill name="github-issue-driven" location="/x">\nline1\n#309\nline2\n</skill>\n#244'
    assert journey.strip_skill_blocks(multiline).strip() == "#244"
    multi_block = (
        '<skill name="a">#111</skill> middle <skill name="b">\n#222\n</skill> #244'
    )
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
        'cd "$WT" && gh issue comment 244 --body-file - <<\'EOF\'\n#213\ngh issue view 999\nEOF'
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
```

- [ ] **Step 2: Run tests to verify RED**

Run: `uv run pytest tests/unit/test_session_finalize_scripts.py -k "strip_skill_blocks or extract_text_refs or parse_gh_command" -q`
Expected: FAIL with `AttributeError: module 'session_journey' has no attribute 'strip_skill_blocks'` (3 failed).

- [ ] **Step 3: Implement constants and `strip_skill_blocks` / `extract_text_refs` / `parse_gh_command`**

In `pi/session-finalize/scripts/session_journey.py`:
1. Add `import re` alongside stdlib imports at the top.
2. Add constants right below `WRITE_TOOLS`:

```python
MAX_REFS = 5
MAX_ASSISTANT_REFS = 3
MAX_HEADING_REFS = 2
MAX_REF_TITLE = 60
MAX_SCAN_CHARS = 200_000
MAX_JSON_DECODES = 2_000

_SKILL_CLOSED_RE = re.compile(r"<skill\b[^>]*>.*?</skill\s*>", re.S)
_SKILL_UNCLOSED_RE = re.compile(r"<skill\b[^>]*>.*\Z", re.S)
_GITHUB_URL_RE = re.compile(
    r"https?://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/(issues|pull)/(\d+)(?:[^\s)\]}>\"']*)",
    re.I,
)
_SLUG_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)#(\d+)(?![A-Za-z0-9_])"
)
_BARE_REF_RE = re.compile(r"(?<![A-Za-z0-9_&])#(\d+)(?![A-Za-z0-9_])")
_HEREDOC_START_RE = re.compile(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?")
_GH_QUERY_RE = re.compile(
    r"\bgh\s+(?:(?:-R|--repo)(?:=|\s+)\S+\s+)*(issue|pr|api)\b"
)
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
```

3. Implement the pure helper functions in `session_journey.py` (right before `load_turns`):

```python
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
    wt_parts = re.split(r"(?:^|/)\.pi/worktrees(?:/|$)", normalized, maxsplit=1)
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
    url_refs = [item for item in extract_text_refs(cleaned) if "/" in item["ref"]]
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
```

- [ ] **Step 4: Run tests and lint to verify GREEN**

Run:
```bash
uv run pytest tests/unit/test_session_finalize_scripts.py -k "strip_skill_blocks or extract_text_refs or parse_gh_command" -v
uv run ruff check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
uv run black --check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py --line-length 100
```
Expected: 3 passed, ruff/black clean.

- [ ] **Step 5: Commit**

```bash
git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "feat(session-finalize): add skill strip, text ref, and gh command parsers (#295)"
```

---

### Task 2: Offline Title Index & Cross-Repo Lookup (`A4`, `A5`)

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py` (add `parse_gh_titles`, `extract_title_index`, `lookup_title` and private helpers)
- Test: `tests/unit/test_session_finalize_scripts.py` (append 4 unit tests covering A4, A5)

**Interfaces:**
- Consumes: `MAX_SCAN_CHARS`, `MAX_JSON_DECODES`, `parse_gh_command`, `_block_text`, `_GITHUB_URL_RE` from Task 1 and existing module
- Produces:
  - `parse_gh_titles(text: str, cmd_info: dict[str, Any]) -> list[dict[str, Any]]` — each item: `{"number": int, "title": str, "kind": str, "repo": str | None}`
  - `extract_title_index(records: Iterable[dict]) -> dict[tuple[str | None, int], dict[str, Any]]` — maps `(repo, number)` → `{"title": str, "kind": str, "repo": str | None}`
  - `lookup_title(title_index: dict[tuple[str | None, int], dict[str, Any]], number: int, repo: str | None) -> dict[str, Any] | None`

- [ ] **Step 1: Write the failing unit tests for A4 and A5**

Append to `tests/unit/test_session_finalize_scripts.py`:

```python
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
    assert [(x["number"], x["title"], x["kind"]) for x in journey.parse_gh_titles(arr_json, cmd_list)] == [
        (282, "fix: time stats", "issue"),
        (279, "feat: finalize", "issue"),
    ]

    cmd_api = journey.parse_gh_command("gh api repos/o/r/pulls/11")
    nested = '{"data":{"item":{"number":11,"title":"feat: api nested","html_url":"https://github.com/o/r/pull/11"}}}'
    assert journey.parse_gh_titles(nested, cmd_api) == [
        {"number": 11, "title": "feat: api nested", "kind": "pr", "repo": "r"}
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
```

- [ ] **Step 2: Run tests to verify RED**

Run: `uv run pytest tests/unit/test_session_finalize_scripts.py -k "parse_gh_titles or extract_title_index or lookup_title" -q`
Expected: FAIL with `AttributeError` (4 failed).

- [ ] **Step 3: Implement `parse_gh_titles`, `extract_title_index`, `lookup_title` and helpers**

Add regexes and pure helpers to `pi/session-finalize/scripts/session_journey.py` right below `parse_gh_command`:

```python
_PLAIN_TITLE_RE = re.compile(r"^title:\t(.+)$", re.M)
_TSV_ISSUE_RE = re.compile(r"^(\d+)\t(OPEN|CLOSED|MERGED)\t([^\t\r\n]+)", re.M)
_TSV_PR_RE = re.compile(
    r"^(\d+)\t([^\t\r\n]+)\t[^\t\r\n]+\t(OPEN|CLOSED|MERGED|DRAFT)\b", re.M
)
_TRUNC_NUM_RE = re.compile(r'(?<!\\)"number"\s*:\s*(\d+)')
_TRUNC_TITLE_RE = re.compile(r'(?<!\\)"title"\s*:\s*"((?:[^"\\]|\\.)*)"')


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
    if "pull_request" in obj:
        kind = "pr"
    return kind, repo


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
    if number is not None and isinstance(raw_title, str):
        title = _normalize_title(raw_title)
        if title:
            kind, repo = _infer_json_kind_and_repo(node, default_kind, default_repo)
            results.append({"number": number, "title": title, "kind": kind, "repo": repo})
    for value in node.values():
        if isinstance(value, (dict, list)):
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

    # Layer 4: truncated JSON regex fallback (for numbers not captured in layer 1)
    num_matches = list(_TRUNC_NUM_RE.finditer(scan))
    for idx, nmatch in enumerate(num_matches):
        number = int(nmatch.group(1))
        if number <= 0 or number in captured_numbers:
            continue
        seg_end = num_matches[idx + 1].start() if idx + 1 < len(num_matches) else len(scan)
        segment = scan[nmatch.end() : seg_end]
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
) -> dict[tuple[str | None, int], dict[str, Any]]:
    """Build an offline `(repo, number) -> {title, kind, repo}` index from `gh` toolResults."""
    calls_by_id: dict[str, dict[str, Any]] = {}
    history: dict[tuple[str | None, int], list[dict[str, Any]]] = {}

    for record in records:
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
        compatible = [
            item for item in items if _titles_compatible(item["title"], latest["title"])
        ]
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
```

- [ ] **Step 4: Run tests and lint to verify GREEN**

Run:
```bash
uv run pytest tests/unit/test_session_finalize_scripts.py -k "parse_gh_titles or extract_title_index or lookup_title" -v
uv run ruff check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
uv run black --check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py --line-length 100
```
Expected: 4 passed, ruff/black clean.

- [ ] **Step 5: Commit**

```bash
git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "feat(session-finalize): add offline gh title index and fail-closed lookup (#295)"
```

---

### Task 3: Stage Mapping, Ref Assembly, Markdown Heading & CLI Wiring (`A6`, `A7`, `A8`, `A9`)

**Files:**
- Modify: `pi/session-finalize/scripts/session_journey.py` (`dataclasses.replace` import, `Turn.record_id`, `Stage.refs`, `load_turns`, `group_records_by_stage`, `extract_stage_refs`, `build_stages`, `stage_summary`, `render_markdown`, `build_journey`, `main`)
- Test: `tests/unit/test_session_finalize_scripts.py` (append 4 unit tests covering A6, A7, A8, A9)

**Interfaces:**
- Consumes: `MAX_REFS`, `MAX_ASSISTANT_REFS`, `MAX_HEADING_REFS`, `MAX_REF_TITLE`, `strip_skill_blocks`, `extract_text_refs`, `parse_gh_command`, `extract_title_index`, `lookup_title` from Tasks 1–2
- Produces:
  - `Turn(..., record_id: str = "")`
  - `Stage(..., refs: tuple[dict[str, Any], ...] = ())`
  - `group_records_by_stage(records: Iterable[dict]) -> dict[str, list[dict]]`
  - `extract_stage_refs(stage_records: Iterable[dict], title_index: dict[tuple[str | None, int], dict[str, Any]]) -> list[dict[str, Any]]`
  - `build_stages(records: Iterable[dict], max_stages: int = MAX_STAGES) -> list[Stage]`
  - `stage_summary(stage)` includes `"refs": list[dict[str, Any]]`
  - `render_markdown(stages, meta)` appends resolved ref titles to stage headings while keeping 3 bullets ≤ 130 chars

- [ ] **Step 1: Write the failing unit tests for A6, A7, A8, A9**

Append to `tests/unit/test_session_finalize_scripts.py`:

```python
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
    merged_payload = journey.build_journey(merged_records, {"records": len(merged_records)}, max_stages=8)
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
    assert headings[1].startswith("### 阶段 2 — 合并（PR #294 " + "a" * 59 + "…；#244 second title）")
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
    assert all(
        r["number"] != 309 for stage in payload["stages"] for r in stage["refs"]
    )

    assert journey.main(["--file", str(path)]) == 0
    md = capsys.readouterr().out
    assert "### 阶段 1 — #244 帮我看一下（#244 fix(executor): 超时不杀子进程）" in md
```

- [ ] **Step 2: Run tests to verify RED**

Run: `uv run pytest tests/unit/test_session_finalize_scripts.py -k "extract_stage_refs or build_journey or render_markdown or main" -q`
Expected: FAIL (new tests fail because `extract_stage_refs` / `Stage.refs` not implemented yet).

- [ ] **Step 3: Implement stage mapping, ref assembly, heading rendering, and CLI wiring**

In `pi/session-finalize/scripts/session_journey.py`:
1. Change `from dataclasses import dataclass` → `from dataclasses import dataclass, replace`.
2. Update `Turn` and `Stage` dataclasses (additive default fields only):

```python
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
```

3. Add helper `_record_key(record: dict) -> str`:

```python
def _record_key(record: dict) -> str:
    rid = record.get("id")
    if isinstance(rid, str) and rid:
        return rid
    return f"ts:{record.get('timestamp') or ''}"
```

4. In `load_turns(records)`: pass `record_id=_record_key(record)` when constructing `Turn`.
5. Add `group_records_by_stage`, `extract_stage_refs`, `build_stages`:

```python
def group_records_by_stage(records: Iterable[dict]) -> dict[str, list[dict]]:
    """Bucket activity-branch records by qualifying non-empty user message boundary."""
    buckets: dict[str, list[dict]] = {}
    current_key = ""
    for record in records:
        if record.get("type") == "message":
            message = record.get("message")
            if isinstance(message, dict) and message.get("role") == "user":
                if _block_text(message.get("content")).strip():
                    current_key = _record_key(record)
        buckets.setdefault(current_key, []).append(record)
    return buckets


def extract_stage_refs(
    stage_records: Iterable[dict],
    title_index: dict[tuple[str | None, int], dict[str, Any]],
) -> list[dict[str, Any]]:
    """Discover per-stage issue/PR refs by priority (user > command > assistant) and resolve titles."""
    user_candidates: list[dict[str, Any]] = []
    cmd_candidates: list[dict[str, Any]] = []
    asst_url_candidates: list[dict[str, Any]] = []
    asst_bare_counts: dict[int, int] = {}
    asst_bare_first: dict[int, tuple[int, dict[str, Any]]] = {}
    asst_seq = 0

    for record in stage_records:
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
            text = _block_text(content)
            for item in extract_text_refs(text):
                if "/" in item["ref"]:
                    asst_url_candidates.append({**item, "source": "assistant"})
                else:
                    num = item["number"]
                    asst_bare_counts[num] = asst_bare_counts.get(num, 0) + 1
                    if num not in asst_bare_first:
                        asst_bare_first[num] = (asst_seq, {**item, "source": "assistant"})
                        asst_seq += 1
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
                        for item in extract_text_refs(url_val):
                            if "/" in item["ref"]:
                                cmd_candidates.append({**item, "source": "command"})
                    urls_val = args.get("urls")
                    if isinstance(urls_val, list):
                        for entry in urls_val:
                            if isinstance(entry, str):
                                for item in extract_text_refs(entry):
                                    if "/" in item["ref"]:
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
    seen_numbers: set[int] = set()

    def _add(candidates: list[dict[str, Any]], cap: int | None = None) -> None:
        added = 0
        for cand in candidates:
            if len(selected) >= MAX_REFS:
                return
            if cap is not None and added >= cap:
                return
            num = cand["number"]
            if num in seen_numbers:
                continue
            seen_numbers.add(num)
            selected.append(cand)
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


def build_stages(records: Iterable[dict], max_stages: int = MAX_STAGES) -> list[Stage]:
    """Segment activity-branch records into stages and attach resolved per-stage refs."""
    record_list = list(records)
    turns = load_turns(record_list)
    stages = segment_stages(turns, max_stages=max_stages)
    if not stages:
        return []
    title_index = extract_title_index(record_list)
    buckets = group_records_by_stage(record_list)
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
        refs = extract_stage_refs(stage_records, title_index)
        enriched.append(replace(stage, refs=tuple(refs)))
    return enriched
```

6. Update `stage_summary(stage)` to add `"refs": [dict(item) for item in stage.refs]`.
7. Update `render_markdown(stages, meta)` heading rendering:

```python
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
```

And inside `render_markdown()`:

```python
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
```

8. Update `build_journey(records, meta, max_stages)` and `main(argv)`:

```python
def build_journey(records: Iterable[dict], meta: dict, max_stages: int = MAX_STAGES) -> dict:
    record_list = list(records)
    turns = load_turns(record_list)
    stages = build_stages(record_list, max_stages=max_stages)
    summaries = [stage_summary(stage) for stage in stages]
    written = {
        call.target for turn in turns for call in turn.tool_calls if call.is_write and call.target
    }
    payload_meta = dict(meta)
    payload_meta["user_turns"] = sum(1 for turn in turns if turn.role == "user")
    payload_meta["changed_files"] = len(written)
    return {"meta": payload_meta, "stages": summaries}
```

And in `main()`, change the `else:` branch from `stages = segment_stages(load_turns(branch), args.max_stages)` to `stages = build_stages(branch, args.max_stages)`.

- [ ] **Step 4: Run tests and lint to verify GREEN**

Run:
```bash
uv run pytest tests/unit/test_session_finalize_scripts.py -v
uv run ruff check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
uv run black --check pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py --line-length 100
```
Expected: 48 passed (37 existing + 11 new), ruff/black clean.

- [ ] **Step 5: Commit**

```bash
git add pi/session-finalize/scripts/session_journey.py tests/unit/test_session_finalize_scripts.py
git commit -m "feat(session-finalize): wire per-stage refs into build_journey, markdown headings, and CLI (#295)"
```

---

### Task 4: SKILL.md Template & Discipline, CHANGELOG, Contract Tests & Full Verification (`A10`, `A11`, `U1`, `U2`)

**Files:**
- Modify: `pi/session-finalize/SKILL.md:40-62` (update Section 1 heading template + add readable-topic discipline)
- Modify: `CHANGELOG.md` (`[Unreleased]` → `### Fixes` add `#295` entry)
- Test: `tests/unit/test_session_finalize_contracts.py` (append 2 contract assertions for A10)

**Interfaces:**
- Consumes: `stages[i].refs` JSON contract produced by Task 3 (`ref`, `kind`, `number`, `repo`, `title`, `source`)
- Produces: updated `SKILL.md` Section 1 template & discipline, `CHANGELOG.md` `#295` entry, 2 contract tests (`12` total in `test_session_finalize_contracts.py`)

- [ ] **Step 1: Write the failing contract tests for A10**

Append to `tests/unit/test_session_finalize_contracts.py`:

```python
def test_journey_template_requires_readable_ref_topics():
    text = _text(SKILL)
    section = text.split("## 第 1 段：旅程回放", 1)[1].split("## 第 2 段：主线判定", 1)[0]
    assert "stages[i].refs" in section
    assert "裸编号" in section
    assert "不得编造" in section
    assert "标题未取到" in section
    assert "### 阶段 1 — <一句话诉求>（<话题：引用编号 + 要解决的问题>）" in section


def test_changelog_registers_issue_295_fix():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    fixes = unreleased.split("### Fixes", 1)[1]
    assert "#295" in fixes
    assert "session-finalize" in fixes
```

- [ ] **Step 2: Run contract tests to verify RED**

Run: `uv run pytest tests/unit/test_session_finalize_contracts.py -q`
Expected: 2 failed, 10 passed.

- [ ] **Step 3: Update `pi/session-finalize/SKILL.md` and `CHANGELOG.md`**

In `pi/session-finalize/SKILL.md` Section 1:
1. Replace template heading line:
   `### 阶段 1 — <一句话诉求>`
   with:
   `### 阶段 1 — <一句话诉求>（<话题：引用编号 + 要解决的问题>）`
2. Add the readable-topic discipline bullet under `纪律：`:
   `- **话题必须可读**：阶段标题不能只留裸编号、裸 URL 或「这个问题」之类的无实质指代。脚本为每个阶段给出 \`stages[i].refs\`（含 \`ref\` / \`kind\` / \`number\` / \`repo\` / \`title\` / \`source\`）；有 \`title\` 的引用直接采用，写成「编号 + 要解决的问题」（标题过长可压成一句，不得改变原意）。该阶段没有带标题的 \`refs\`、但用户原话或上下文明确指向某个 issue / PR 时，先从当前会话上下文提炼它要解决的问题；上下文因压缩丢失原文时，只做一次只读核对（\`gh issue view <N> --json title\` 或 \`gh pr view <N> --json title\`），仍取不到就如实写「#N（标题未取到）」。**不得编造标题**；\`title\` 为 \`null\` 的 \`refs\` 只是线索（可能是枚举 \`#1\` 等噪音），是否采纳由上下文决定。`
   (Ensure none of the banned literals `deepseek-v4`, `zai-coding-cn`, `/home/elling` appear.)

In `CHANGELOG.md` under `## [Unreleased]` → `### Fixes`, add:

```markdown
- **skill (session-finalize)**: `session_journey.py` now extracts per-stage issue/PR `refs` and
  offline titles from `gh` tool results (JSON, plain `title:`, TSV lists, and truncated JSON) while
  stripping injected `<skill>` blocks and rendering resolved titles in Markdown stage headings;
  `SKILL.md` requires readable topic headings instead of bare issue numbers (#295)
```

- [ ] **Step 4: Run A10, A11 (full CI gates + pi script lint/black), and U1 (repro file offline check)**

Run:
```bash
uv run pytest tests/unit/test_session_finalize_contracts.py -v
uv run pytest tests/unit/test_session_finalize_scripts.py -q
uv run ruff check zima/ tests/ scripts/ pi/session-finalize/scripts/session_journey.py
uv run black --check zima/ tests/ scripts/ pi/session-finalize/scripts/session_journey.py --line-length 100
uv run lint-imports
uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60 -q
```
Expected:
- `test_session_finalize_contracts.py`: 12 passed (A10).
- `test_session_finalize_scripts.py`: 48 passed (A11).
- `ruff`, `black`, `lint-imports`: all clean (A11).
- Full pytest suite: all passed, coverage ≥ 60% (A11).

Then run U1 (repro file offline check in worktree using bare `python3`):
```bash
python3 pi/session-finalize/scripts/session_journey.py --file ~/.pi/agent/agent-board/sessions/view_d96eba6714.jsonl --json
python3 pi/session-finalize/scripts/session_journey.py --file ~/.pi/agent/agent-board/sessions/view_d96eba6714.jsonl
```
Verify:
- Stage 2 `refs` contains `#244` with `title == "fix(executor): 超时不杀子进程——账本变部分快照 + 孤儿进程写已删除目录"`.
- Text mode Stage 2 heading includes that title (within 60 chars).
- Zero stages contain `#309` in `refs`.
- All non-null titles are real titles and runtime < 2s.

- [ ] **Step 5: Commit**

```bash
git add pi/session-finalize/SKILL.md CHANGELOG.md tests/unit/test_session_finalize_contracts.py
git commit -m "docs(session-finalize): require readable ref topics in SKILL.md and lock contracts (#295)"
```

- [ ] **Step 6: Post-merge manual verification checklist (`U2`)**

Record `U2` as `pending` in PR verification table (executable only after PR merge):
1. In main checkout (`git checkout main && git pull`), confirm `git log -1 --oneline` includes the merged PR commit.
2. Start a brand new pi session so the updated `pi/session-finalize/SKILL.md` is loaded from main checkout.
3. Ask about a GitHub issue by bare number (e.g. `#295 帮我看一下`), then run `/skill:session-finalize`.
4. Confirm Section 1 journey stage heading displays both the issue number and its concrete problem topic without fabricating any title.
