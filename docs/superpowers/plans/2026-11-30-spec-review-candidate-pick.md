# spec-cross-review 撞车改选 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 复核者与起草者同模型时，从生效 allow 集合内确定性地改选一个真异构、支持 `max` 的模型，而不是直接 fail-closed。

**Architecture:** 候选计算落成 skill 自带的确定性 Python 脚本（纯函数 + 薄 IO 边界），`SKILL.md` 只做编排与披露。取数只走 codemode live registry；allow 从 `{action:"models"}` 返回的 `Override file` 路径读。A 档列候选等一行确认，B 档（`PI_SPEC_REVIEW_AUTO_PICK=1` 或本 issue `Gate: auto`）自动取成本最低者。

**Tech Stack:** Python 3.10+（stdlib only）、pytest、ruff、black（100 列）、Markdown skill 文档。

**Spec:** `docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md`

## Global Constraints

- Work from: `/home/elling/git-repo/github/zima-blue-cli/.pi/worktrees/issue-284-spec-review-candidate-pick`（所有路径以此 worktree 为根；**禁碰主 checkout**）
- Python 3.10+，dataclasses/stdlib，**脚本不引第三方依赖**；type hints 必须有；Google-style docstrings。
- black 100 列；ruff 无 error。脚本文件用 snake_case（与 `pi/github-code-review-batch/scripts/` 一致）。
- **`pi/**/*.md` 禁出现具体模型字面量**（`zai-coding-cn`、`deepseek-v4`）与 `~/.pi/` 字面量；举例一律 `<provider>/<model>`。settings 路径表述为「`{action:"models", agent:"spec-reviewer"}` 返回的 `Override file` 路径」。
- **`pi/agents/spec-reviewer.md` 不得新增 `model:` 字段**；`references/output-schema.json` 不得新增 `mode` 属性。
- pinned 字面量不得改写：进度行、收敛行、降级提示两行。
- 副作用只在 `load_inputs()` / `main()`；纯函数不碰 IO、不读全局状态。**实现不得把已拆分的纯函数重新耦合回 IO。**
- 每个 task 结束时相关测试必须全绿；`git add <file>` 按文件 stage，**禁 `git add -A`**。
- commit 格式 `type(scope): description`（英文）。

## 验收 ID ↔ Task 双向追溯

| 验收 ID | 功能点 | 承接 Task |
|---|---|---|
| A1 | allow 解析与保留字面量展开 | Task 3 |
| A2 | 两个 glob 匹配器口径 | Task 2 |
| A3 | 异构判定（provider + id、归一化、日期戳） | Task 1（归一化）+ Task 4（判定） |
| A4 | `max` 档过滤 | Task 4 |
| A5 | 成本升序排序与 limit | Task 4 |
| A6 | CLI 三态与 9 个原因码 | Task 5 |
| A7 | 端到端候选计算（live 快照夹具） | Task 5 |
| A8 | 文档契约（新增 + 不回归） | Task 6 + Task 7 |
| A9 | 全量单测不回归 | Task 9 |
| A10 | lint / format | Task 9 |
| A11 | 相邻文档锚点契约同步 | Task 8 |
| U1 | 真实撞车 A 档改选并派发成功 | 用户实测（PR 合并后执行，见 spec §5.1；本 plan 不代跑） |
| U2 | 真实撞车 B 档自动改选 + 实际档位为 max | 用户实测（同上） |

---

### Task 1: 脚本骨架与 model ref 归一化纯函数

**Files:**
- Create: `pi/spec-cross-review/scripts/pick_reviewer_model.py`
- Test: `tests/unit/test_spec_review_candidate_pick.py`

**Interfaces:**
- Consumes: 无（首个 task）
- Produces:
  - `THINKING_LEVELS: tuple[str, ...]` = `("off","minimal","low","medium","high","xhigh","max")`
  - `parse_model_ref(raw: str) -> tuple[str, str]`（provider, id；剥离已知思考档后缀；无 `/` 时 provider 为 `""`）
  - `normalize_segment(seg: str) -> str`
  - `strip_date_stamp(seg: str) -> str`
  - `canonical_segment(seg: str) -> str` = `strip_date_stamp(normalize_segment(seg))`

- [ ] **Step 1: 写失败测试**

创建 `tests/unit/test_spec_review_candidate_pick.py`：

```python
"""Unit gate for the spec-cross-review candidate picker (issue #284).

Pure-function seams are tested without IO, credentials, or real settings.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = _REPO_ROOT / "pi" / "spec-cross-review" / "scripts" / "pick_reviewer_model.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("pick_reviewer_model", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pick():
    return _load_module()


class TestModelRef:
    """A3: ref parsing and the heterogeneity-side normalization."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        (
            ("prov/model-x", ("prov", "model-x")),
            ("prov/model-x:max", ("prov", "model-x")),
            ("prov/model-x:high", ("prov", "model-x")),
            ("  prov/model-x  ", ("prov", "model-x")),
            ("bare-id", ("", "bare-id")),
            ("prov/model-x:notalevel", ("prov", "model-x:notalevel")),
            ("", ("", "")),
        ),
    )
    def test_parse_model_ref(self, pick, raw, expected):
        assert pick.parse_model_ref(raw) == expected

    @pytest.mark.parametrize(
        ("seg", "expected"),
        (
            ("GLM-5.3", "glm-5-3"),
            ("k3.1_pro", "k3-1-pro"),
            ("--a--b--", "a-b"),
            ("Plain", "plain"),
        ),
    )
    def test_normalize_segment(self, pick, seg, expected):
        assert pick.normalize_segment(seg) == expected

    @pytest.mark.parametrize(
        ("seg", "expected"),
        (
            ("model-20251001", "model"),
            ("model-2025-10-01", "model"),
            ("model-1899-01-01", "model-1899-01-01"),
            ("model-2025-13-01", "model-2025-13-01"),
            ("model-2025-01-32", "model-2025-01-32"),
            ("model", "model"),
        ),
    )
    def test_strip_date_stamp(self, pick, seg, expected):
        assert pick.strip_date_stamp(seg) == expected

    def test_canonical_segment_collapses_variants(self, pick):
        assert pick.canonical_segment("GLM-5.3-20251001") == pick.canonical_segment("glm-5-3")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: FAIL —— 脚本文件不存在，`_load_module()` 抛 `FileNotFoundError`。

- [ ] **Step 3: 写最小实现**

创建 `pi/spec-cross-review/scripts/pick_reviewer_model.py`：

```python
#!/usr/bin/env python3
"""Deterministic reviewer-model candidate picker for spec-cross-review (issue #284).

Pure functions plus a thin IO boundary. The skill orchestrates; this script
decides. Data source is the LIVE registry snapshot captured via codemode —
never the on-disk models store, which can diverge.

Design: docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md
"""

from __future__ import annotations

import re

THINKING_LEVELS = ("off", "minimal", "low", "medium", "high", "xhigh", "max")

_DASHED_DATE = re.compile(r"^(.*)-(\d{4})-(\d{2})-(\d{2})$")
_COMPACT_DATE = re.compile(r"^(.*)-(\d{4})(\d{2})(\d{2})$")


def parse_model_ref(raw: str) -> tuple[str, str]:
    """Split a `provider/id` ref, dropping a known thinking-level suffix.

    Args:
        raw: Raw ref, possibly suffixed with `:max` and/or padded with spaces.

    Returns:
        `(provider, id)`; provider is empty when the ref is a bare id.
    """
    text = (raw or "").strip()
    head, sep, tail = text.rpartition(":")
    if sep and tail in THINKING_LEVELS:
        text = head
    provider, slash, model_id = text.partition("/")
    if not slash:
        return "", provider
    return provider, model_id


def normalize_segment(seg: str) -> str:
    """Mirror pi-subagents `normalizeModelSegment` (model-resolution.js:68-74).

    Used ONLY for heterogeneity comparison, never for allow glob matching.
    """
    text = seg.lower()
    text = re.sub(r"[._]+", "-", text)
    text = re.sub(r"-+", "-", text)
    return text.strip("-")


def _plausible_date(year: str, month: str, day: str) -> bool:
    """Mirror pi-subagents `isPlausibleDateStamp` (model-resolution.js:75-80)."""
    return 1900 <= int(year) <= 2099 and 1 <= int(month) <= 12 and 1 <= int(day) <= 31


def strip_date_stamp(seg: str) -> str:
    """Drop a trailing `-YYYY-MM-DD` or `-YYYYMMDD` stamp when plausible."""
    for pattern in (_DASHED_DATE, _COMPACT_DATE):
        match = pattern.match(seg)
        if match and _plausible_date(match.group(2), match.group(3), match.group(4)):
            return match.group(1)
    return seg


def canonical_segment(seg: str) -> str:
    """Normalize then de-date a segment for heterogeneity comparison."""
    return strip_date_stamp(normalize_segment(seg))
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: PASS（18 项）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/scripts/pick_reviewer_model.py tests/unit/test_spec_review_candidate_pick.py
git commit -m "feat(spec-cross-review): add model ref normalization seams (#284)"
```

---

### Task 2: 两个 glob 匹配器（allow 与 enabledModels 口径不同）

**Files:**
- Modify: `pi/spec-cross-review/scripts/pick_reviewer_model.py`（追加函数）
- Test: `tests/unit/test_spec_review_candidate_pick.py`（追加 `TestGlob`）

**Interfaces:**
- Consumes: Task 1 的模块与 `THINKING_LEVELS`
- Produces:
  - `glob_match_scope(pattern: str, text: str) -> bool`（allow 用：`*`→`.*` 跨 `/`，大小写不敏感，转义集 `.+^${}()|[]\`，**不含 `?`**）
  - `glob_match_scoped(pattern: str, text: str) -> bool`（`enabledModels` 用：`*`→`[^/]*` 不跨 `/`，大小写敏感）
  - `has_unsupported_minimatch_meta(pattern: str) -> bool`

- [ ] **Step 1: 写失败测试**

追加到测试文件：

```python
class TestGlob:
    """A2: the two matchers must not share an implementation."""

    @pytest.mark.parametrize(
        ("pattern", "text", "expected"),
        (
            ("prov/glm-5.3", "prov/glm-5.3", True),
            ("prov/glm-5.3", "prov/glm-5-3", False),
            ("prov/*", "prov/anything", True),
            ("prov/*", "other/anything", False),
            ("PROV/GLM-5.3", "prov/glm-5.3", True),
            ("*", "prov/anything", True),
            ("prov/a?b", "prov/ab", True),
            ("prov/a?b", "prov/b", True),
            ("prov/a?b", "prov/aXb", False),
        ),
    )
    def test_glob_match_scope(self, pick, pattern, text, expected):
        assert pick.glob_match_scope(pattern, text) is expected

    @pytest.mark.parametrize(
        ("pattern", "text", "expected"),
        (
            ("prov/*", "prov/model", True),
            ("prov/*", "prov/nested/model", False),
            ("prov/model", "prov/MODEL", False),
            ("model", "model", True),
        ),
    )
    def test_glob_match_scoped(self, pick, pattern, text, expected):
        assert pick.glob_match_scoped(pattern, text) is expected

    @pytest.mark.parametrize(
        ("pattern", "expected"),
        (
            ("prov/*", False),
            ("prov/model", False),
            ("prov/a?b", True),
            ("prov/[ab]", True),
            ("prov/{a,b}", True),
            ("prov/**", True),
            ("prov/!(a)", True),
            ("prov/+(a)", True),
            ("prov/@(a)", True),
            ("prov/a|b", True),
        ),
    )
    def test_unsupported_minimatch_meta(self, pick, pattern, expected):
        assert pick.has_unsupported_minimatch_meta(pattern) is expected
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestGlob -v`
Expected: FAIL with `AttributeError: module 'pick_reviewer_model' has no attribute 'glob_match_scope'`

- [ ] **Step 3: 写最小实现**

追加到脚本（`import re` 已在 Task 1 引入）：

```python
# pi-subagents escapes exactly this set (model-scope.js:20). `?` is NOT escaped
# and therefore keeps its regex-quantifier meaning. Do not "fix" that here.
_SCOPE_ESCAPE = re.compile(r"[.+^${}()|\[\]\\]")
_SCOPED_ESCAPE = re.compile(r"[.+^${}()|\[\]\\?]")
_MINIMATCH_META = re.compile(r"[?\[\]{}!+@()|]|\*\*")


def glob_match_scope(pattern: str, text: str) -> bool:
    """Match an allow pattern the way pi-subagents does (model-scope.js:19-23).

    Only `*` is special and it crosses `/`; comparison is case-insensitive and
    anchored to the whole string. No segment normalization happens here.
    """
    escaped = _SCOPE_ESCAPE.sub(lambda m: "\\" + m.group(0), pattern).replace("*", ".*")
    return re.fullmatch(escaped, text, re.IGNORECASE) is not None


def glob_match_scoped(pattern: str, text: str) -> bool:
    """Match an `enabledModels` pattern with minimatch-like `*` semantics.

    `*` does not cross `/` and comparison is case-sensitive, mirroring pi's
    minimatch usage for the scoped-model set (pi docs/extensions.md:1220).
    """
    escaped = _SCOPED_ESCAPE.sub(lambda m: "\\" + m.group(0), pattern).replace("*", "[^/]*")
    return re.fullmatch(escaped, text) is not None


def has_unsupported_minimatch_meta(pattern: str) -> bool:
    """True when a pattern uses minimatch syntax this script does not reimplement."""
    return _MINIMATCH_META.search(pattern) is not None
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/scripts/pick_reviewer_model.py tests/unit/test_spec_review_candidate_pick.py
git commit -m "feat(spec-cross-review): split allow and scoped glob matchers (#284)"
```

---

### Task 3: allow 展开与 scoped 集重建

**Files:**
- Modify: `pi/spec-cross-review/scripts/pick_reviewer_model.py`
- Test: `tests/unit/test_spec_review_candidate_pick.py`（追加 `TestAllow`）

**Interfaces:**
- Consumes: Task 2 的 `glob_match_scoped`、`has_unsupported_minimatch_meta`；Task 1 的 `parse_model_ref`
- Produces:
  - `RESERVED_SCOPED = "scoped"`、`RESERVED_INHERIT = "inherit"`
  - `expand_allow(patterns: list[str], parent_model: str, scoped_ids: list[str]) -> list[str]`
  - `resolve_scoped_ids(enabled_models: list[str], registry_ids: list[str]) -> tuple[list[str], bool]`（第二个返回值为「含不支持元字符」标志）
  - `effective_scope(user_settings: dict, project_settings: dict | None) -> tuple[dict | None, str]`（返回生效的 `modelScope` 与来源描述）

- [ ] **Step 1: 写失败测试**

```python
class TestAllow:
    """A1: reserved-literal expansion, scoped rebuild, project-over-user."""

    def test_expand_inherit(self, pick):
        assert pick.expand_allow(["inherit"], "p/m", []) == ["p/m"]

    def test_expand_scoped_non_empty(self, pick):
        assert pick.expand_allow(["scoped"], "p/m", ["p/m", "q/n"]) == ["p/m", "q/n"]

    def test_expand_scoped_empty_degrades_to_inherit(self, pick):
        assert pick.expand_allow(["scoped"], "p/m", []) == ["p/m"]

    def test_expand_keeps_literal_when_parent_missing(self, pick):
        assert pick.expand_allow(["scoped"], "", []) == ["scoped"]
        assert pick.expand_allow(["inherit"], "", []) == ["inherit"]

    def test_expand_passes_through_globs(self, pick):
        assert pick.expand_allow(["p/*", "q/n"], "p/m", []) == ["p/*", "q/n"]

    def test_resolve_scoped_qualified_and_bare(self, pick):
        ids = ["p/a", "p/b", "q/a"]
        assert pick.resolve_scoped_ids(["p/a", "a"], ids) == (["p/a", "q/a"], False)

    def test_resolve_scoped_strips_thinking_suffix(self, pick):
        assert pick.resolve_scoped_ids(["p/*:high"], ["p/a", "q/b"]) == (["p/a"], False)

    def test_resolve_scoped_star_does_not_cross_slash(self, pick):
        assert pick.resolve_scoped_ids(["p/*"], ["p/a", "p/nested/a"]) == (["p/a"], False)

    def test_resolve_scoped_empty(self, pick):
        assert pick.resolve_scoped_ids([], ["p/a"]) == ([], False)
        assert pick.resolve_scoped_ids(["zzz/none"], ["p/a"]) == ([], False)

    def test_resolve_scoped_unsupported_meta(self, pick):
        ids, unsupported = pick.resolve_scoped_ids(["p/a?b"], ["p/ab"])
        assert unsupported is True and ids == []

    def test_effective_scope_project_replaces_user(self, pick):
        user = {"subagents": {"modelScope": {"enforce": True, "allow": ["p/*"]}}}
        project = {"subagents": {"modelScope": {"enforce": True, "allow": ["q/*"]}}}
        scope, source = pick.effective_scope(user, project)
        assert scope == {"enforce": True, "allow": ["q/*"]}
        assert source == "project"

    def test_effective_scope_falls_back_to_user(self, pick):
        user = {"subagents": {"modelScope": {"enforce": True, "allow": ["p/*"]}}}
        scope, source = pick.effective_scope(user, {"subagents": {}})
        assert scope == {"enforce": True, "allow": ["p/*"]}
        assert source == "user"

    def test_effective_scope_absent(self, pick):
        assert pick.effective_scope({}, None) == (None, "(unenforced)")
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestAllow -v`
Expected: FAIL with `AttributeError: ... 'expand_allow'`

- [ ] **Step 3: 写最小实现**

```python
RESERVED_SCOPED = "scoped"
RESERVED_INHERIT = "inherit"


def expand_allow(patterns: list[str], parent_model: str, scoped_ids: list[str]) -> list[str]:
    """Expand reserved literals exactly like pi-subagents (model-scope.js:61-69).

    An absent parent model leaves the literal in place so the caller can fail
    closed instead of guessing.
    """
    expanded: list[str] = []
    for pattern in patterns:
        if pattern == RESERVED_SCOPED:
            if scoped_ids:
                expanded.extend(scoped_ids)
            elif parent_model:
                expanded.append(parent_model)
            else:
                expanded.append(pattern)
        elif pattern == RESERVED_INHERIT:
            expanded.append(parent_model if parent_model else pattern)
        else:
            expanded.append(pattern)
    return expanded


def resolve_scoped_ids(
    enabled_models: list[str], registry_ids: list[str]
) -> tuple[list[str], bool]:
    """Rebuild the session scoped-model set from `enabledModels` patterns.

    Returns `(ids, unsupported)`; `unsupported` is True when any pattern uses
    minimatch syntax this script does not reimplement, so the caller fails closed.
    """
    matched: list[str] = []
    for raw in enabled_models:
        head, sep, tail = raw.rpartition(":")
        pattern = head if sep and tail in THINKING_LEVELS else raw
        if has_unsupported_minimatch_meta(pattern):
            return [], True
        qualified = "/" in pattern
        for full_id in registry_ids:
            target = full_id if qualified else full_id.partition("/")[2]
            if glob_match_scoped(pattern, target) and full_id not in matched:
                matched.append(full_id)
    return matched, False


def effective_scope(
    user_settings: dict, project_settings: dict | None
) -> tuple[dict | None, str]:
    """Pick the effective `subagents.modelScope`; project replaces user wholesale."""
    project_scope = (project_settings or {}).get("subagents", {}).get("modelScope")
    if isinstance(project_scope, dict):
        return project_scope, "project"
    user_scope = user_settings.get("subagents", {}).get("modelScope")
    if isinstance(user_scope, dict):
        return user_scope, "user"
    return None, "(unenforced)"
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/scripts/pick_reviewer_model.py tests/unit/test_spec_review_candidate_pick.py
git commit -m "feat(spec-cross-review): expand allow literals and rebuild scoped set (#284)"
```

---

### Task 4: 异构判定、max 过滤、成本排序

**Files:**
- Modify: `pi/spec-cross-review/scripts/pick_reviewer_model.py`
- Test: `tests/unit/test_spec_review_candidate_pick.py`（追加 `TestHeterogeneity` / `TestMaxSupport` / `TestRank`）

**Interfaces:**
- Consumes: Task 1 `parse_model_ref` / `canonical_segment`
- Produces:
  - `is_heterogeneous(candidate: str, drafter_refs: list[str]) -> bool`
  - `supports_max(entry: dict) -> bool`
  - `rank_candidates(entries: list[dict], limit: int) -> list[dict]`（输出每项含 `model` / `costInput` / `costOutput` / `costSum` / `contextWindow` / `max`；cost 未知时 `costSum` 为 `None`）

- [ ] **Step 1: 写失败测试**

```python
class TestHeterogeneity:
    """A3: provider AND id must both differ, against both drafter records."""

    def test_same_provider_excluded(self, pick):
        assert pick.is_heterogeneous("p/other", ["p/m"]) is False

    def test_same_id_other_provider_excluded(self, pick):
        assert pick.is_heterogeneous("q/m", ["p/m"]) is False

    def test_true_heterogeneous(self, pick):
        assert pick.is_heterogeneous("q/n", ["p/m"]) is True

    def test_normalized_variants_are_same_model(self, pick):
        assert pick.is_heterogeneous("q/GLM-5-3", ["p/glm-5.3"]) is False
        assert pick.is_heterogeneous("q/glm-5.3-20251001", ["p/glm-5.3"]) is False

    def test_both_drafter_records_checked(self, pick):
        assert pick.is_heterogeneous("q/n", ["p/m", "q/z"]) is False
        assert pick.is_heterogeneous("r/z", ["p/m", "q/z"]) is False
        assert pick.is_heterogeneous("r/w", ["p/m", "q/z"]) is True


class TestMaxSupport:
    """A4: only a non-null, non-empty `max` mapping counts."""

    @pytest.mark.parametrize(
        ("entry", "expected"),
        (
            ({"thinkingLevelMap": {"max": "max"}}, True),
            ({"thinkingLevelMap": {"max": None}}, False),
            ({"thinkingLevelMap": {"max": ""}}, False),
            ({"thinkingLevelMap": {}}, False),
            ({"thinkingLevelMap": None}, False),
            ({}, False),
        ),
    )
    def test_supports_max(self, pick, entry, expected):
        assert pick.supports_max(entry) is expected


class TestRank:
    """A5: cost ascending, tie by full id, unknown cost last, zero is valid."""

    def _entry(self, full_id, cost_in=None, cost_out=None):
        entry = {"provider": full_id.split("/")[0], "id": full_id.split("/")[1]}
        if cost_in is not None and cost_out is not None:
            entry["cost"] = {"input": cost_in, "output": cost_out}
        return entry

    def test_cost_ascending_then_id(self, pick):
        entries = [
            self._entry("p/b", 1.0, 1.0),
            self._entry("p/a", 1.0, 1.0),
            self._entry("p/zero", 0, 0),
            self._entry("p/unknown"),
        ]
        ranked = pick.rank_candidates(entries, 3)
        assert [r["model"] for r in ranked] == ["p/zero", "p/a", "p/b"]
        assert ranked[0]["costSum"] == 0

    def test_unknown_cost_sorts_last(self, pick):
        ranked = pick.rank_candidates([self._entry("p/unknown"), self._entry("p/a", 9, 9)], 5)
        assert [r["model"] for r in ranked] == ["p/a", "p/unknown"]
        assert ranked[1]["costSum"] is None

    def test_limit_truncates(self, pick):
        entries = [self._entry(f"p/m{i}", i, i) for i in range(5)]
        assert len(pick.rank_candidates(entries, 3)) == 3
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestHeterogeneity tests/unit/test_spec_review_candidate_pick.py::TestMaxSupport tests/unit/test_spec_review_candidate_pick.py::TestRank -v`
Expected: FAIL with `AttributeError: ... 'is_heterogeneous'`

- [ ] **Step 3: 写最小实现**

```python
def is_heterogeneous(candidate: str, drafter_refs: list[str]) -> bool:
    """True when provider AND id both differ from every drafter record.

    Same id under another provider is the same underlying model, so provider
    alone is not enough (issue #284 research 03).
    """
    cand_provider, cand_id = parse_model_ref(candidate)
    cand_provider = canonical_segment(cand_provider)
    cand_id = canonical_segment(cand_id)
    for ref in drafter_refs:
        provider, model_id = parse_model_ref(ref)
        if canonical_segment(provider) == cand_provider:
            return False
        if canonical_segment(model_id) == cand_id:
            return False
    return True


def supports_max(entry: dict) -> bool:
    """True when the registry entry maps the `max` thinking level to a value."""
    mapping = entry.get("thinkingLevelMap")
    if not isinstance(mapping, dict):
        return False
    value = mapping.get("max")
    return isinstance(value, str) and value != ""


def rank_candidates(entries: list[dict], limit: int) -> list[dict]:
    """Sort by total cost ascending, then full id; unknown cost sorts last."""

    def sort_key(entry: dict) -> tuple[int, float, str]:
        cost = entry.get("cost")
        known = (
            isinstance(cost, dict)
            and isinstance(cost.get("input"), (int, float))
            and isinstance(cost.get("output"), (int, float))
        )
        total = float(cost["input"]) + float(cost["output"]) if known else 0.0
        full_id = f"{entry.get('provider', '')}/{entry.get('id', '')}"
        return (0 if known else 1, total, full_id)

    ranked = []
    for entry in sorted(entries, key=sort_key)[:limit]:
        cost = entry.get("cost") if isinstance(entry.get("cost"), dict) else {}
        cost_in = cost.get("input")
        cost_out = cost.get("output")
        known = isinstance(cost_in, (int, float)) and isinstance(cost_out, (int, float))
        ranked.append(
            {
                "model": f"{entry.get('provider', '')}/{entry.get('id', '')}",
                "costInput": cost_in,
                "costOutput": cost_out,
                "costSum": (cost_in + cost_out) if known else None,
                "contextWindow": entry.get("contextWindow"),
                "max": (entry.get("thinkingLevelMap") or {}).get("max"),
            }
        )
    return ranked
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/scripts/pick_reviewer_model.py tests/unit/test_spec_review_candidate_pick.py
git commit -m "feat(spec-cross-review): heterogeneity, max filter and cost ranking (#284)"
```

---

### Task 5: pick_candidates 组合层与 CLI 三态

**Files:**
- Modify: `pi/spec-cross-review/scripts/pick_reviewer_model.py`
- Test: `tests/unit/test_spec_review_candidate_pick.py`（追加 `TestCli` / `TestEndToEnd`）

**Interfaces:**
- Consumes: Task 1–4 全部纯函数
- Produces:
  - `pick_candidates(registry: list[dict], scope: dict | None, agent_name: str, drafter_refs: list[str], parent_model: str, enabled_models: list[str], limit: int) -> dict`
  - `load_inputs(argv: list[str]) -> dict`、`main(argv: list[str] | None = None) -> int`
  - stdout JSON 契约见 spec §3.2；9 个原因码

- [ ] **Step 1: 写失败测试**

先把 Task 1 删掉的三个 import 补回测试文件头部（本 task 的 subprocess/JSON 门要用，ruff F401 不会再报）：

```python
import json
import subprocess
import sys
```

然后追加：

```python
def _registry():
    """Sanitized live-registry fixture: thinkingLevelMap taken from LIVE registry."""
    def entry(provider, model_id, cost_in, cost_out, max_level="max"):
        return {
            "provider": provider,
            "id": model_id,
            "cost": {"input": cost_in, "output": cost_out},
            "contextWindow": 1000000,
            "thinkingLevelMap": {"high": "high", "max": max_level},
        }

    return [
        entry("p", "drafter", 1.4, 4.4),
        entry("p", "drafter-flash", 0.15, 0.5),
        entry("p", "sibling", 0, 0),
        entry("d", "flash", 0.3, 1.2),
        entry("k", "pro", 2, 10),
        entry("q", "plan", 0, 0),
    ]


SCOPE_SCOPED = {"enforce": True, "strict": True, "allow": ["scoped"]}
ENABLED = ["p/drafter", "p/drafter-flash", "p/sibling", "d/flash", "k/pro", "q/plan"]


class TestEndToEnd:
    """A7: collision fixture yields three candidates, cheapest first."""

    def test_collision_three_candidates_cost_order(self, pick):
        result = pick.pick_candidates(
            registry=_registry(),
            scope=SCOPE_SCOPED,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter", "p/drafter"],
            parent_model="p/drafter",
            enabled_models=ENABLED,
            limit=3,
        )
        assert result["status"] == "ok"
        assert [c["model"] for c in result["candidates"]] == ["q/plan", "d/flash", "k/pro"]
        assert result["candidates"][0]["costSum"] == 0

    def test_unenforced_scope_uses_whole_registry(self, pick):
        result = pick.pick_candidates(
            registry=_registry(), scope=None, agent_name="spec-reviewer",
            drafter_refs=["p/drafter"], parent_model="p/drafter",
            enabled_models=[], limit=3,
        )
        assert result["status"] == "ok"
        assert result["allowSource"] == "(unenforced)"

    def test_agent_allow_is_second_gate(self, pick):
        scope = {
            "enforce": True,
            "allow": ["scoped"],
            "agents": {"spec-reviewer": {"allow": ["d/*"]}},
        }
        result = pick.pick_candidates(
            registry=_registry(), scope=scope, agent_name="spec-reviewer",
            drafter_refs=["p/drafter"], parent_model="p/drafter",
            enabled_models=ENABLED, limit=3,
        )
        assert [c["model"] for c in result["candidates"]] == ["d/flash"]

    def test_no_max_support_excluded(self, pick):
        registry = _registry()
        for entry in registry:
            if entry["id"] == "plan":
                entry["thinkingLevelMap"]["max"] = None
        result = pick.pick_candidates(
            registry=registry, scope=SCOPE_SCOPED, agent_name="spec-reviewer",
            drafter_refs=["p/drafter"], parent_model="p/drafter",
            enabled_models=ENABLED, limit=3,
        )
        assert [c["model"] for c in result["candidates"]] == ["d/flash", "k/pro"]


class TestCli:
    """A6: all nine reason codes, one example each; exit codes per contract."""

    def _run(self, tmp_path, registry=None, settings=None, project=None,
             selected="p/drafter", physical="p/drafter", parent="p/drafter",
             write_settings=True):
        reg_path = tmp_path / "registry.json"
        reg_path.write_text(json.dumps(_registry() if registry is None else registry))
        set_path = tmp_path / "settings.json"
        if write_settings:
            set_path.write_text(json.dumps(
                {"subagents": {"modelScope": SCOPE_SCOPED, "agentOverrides": {}},
                 "enabledModels": ENABLED}
                if settings is None else settings
            ))
        argv = [
            str(SCRIPT), "--registry", str(reg_path), "--settings", str(set_path),
            "--drafter-selected", selected, "--drafter-physical", physical,
            "--parent-model", parent,
        ]
        if project is not None:
            proj_path = tmp_path / "project.json"
            proj_path.write_text(json.dumps(project))
            argv += ["--project-settings", str(proj_path)]
        proc = subprocess.run([sys.executable, *argv], capture_output=True, text=True)
        return proc

    def _payload(self, proc):
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    def test_ok(self, tmp_path):
        payload = self._payload(self._run(tmp_path))
        assert payload["status"] == "ok" and payload["reason"] == "ok"

    def test_no_heterogeneous_candidate(self, tmp_path):
        payload = self._payload(self._run(tmp_path, registry=[_registry()[0]]))
        assert (payload["status"], payload["reason"]) == ("empty", "no-heterogeneous-candidate")

    def test_scoped_degraded_to_inherit(self, tmp_path):
        settings = {"subagents": {"modelScope": SCOPE_SCOPED}, "enabledModels": []}
        payload = self._payload(self._run(tmp_path, settings=settings))
        assert (payload["status"], payload["reason"]) == ("empty", "scoped-degraded-to-inherit")

    def test_registry_unavailable(self, tmp_path):
        payload = self._payload(self._run(tmp_path, registry=[]))
        assert (payload["status"], payload["reason"]) == ("unprovable", "registry-unavailable")

    def test_settings_unlocatable(self, tmp_path):
        proc = self._run(tmp_path, write_settings=False)
        assert proc.returncode == 0
        assert json.loads(proc.stdout)["reason"] == "settings-unlocatable"

    def test_settings_unreadable(self, tmp_path):
        (tmp_path / "settings.json").write_text("{not json")
        proc = self._run(tmp_path, write_settings=False)
        assert json.loads(proc.stdout)["reason"] == "settings-unreadable"

    def test_parent_model_missing(self, tmp_path):
        payload = self._payload(self._run(tmp_path, parent=""))
        assert (payload["status"], payload["reason"]) == ("unprovable", "parent-model-missing")

    def test_drafter_record_missing(self, tmp_path):
        payload = self._payload(self._run(tmp_path, selected=""))
        assert (payload["status"], payload["reason"]) == ("unprovable", "drafter-record-missing")

    def test_scoped_pattern_unsupported(self, tmp_path):
        settings = {"subagents": {"modelScope": SCOPE_SCOPED}, "enabledModels": ["p/a?b"]}
        payload = self._payload(self._run(tmp_path, settings=settings))
        assert (payload["status"], payload["reason"]) == ("unprovable", "scoped-pattern-unsupported")

    def test_bad_args_nonzero_exit(self, tmp_path):
        proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        assert proc.returncode != 0
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestEndToEnd tests/unit/test_spec_review_candidate_pick.py::TestCli -v`
Expected: FAIL with `AttributeError: ... 'pick_candidates'`

- [ ] **Step 3: 写最小实现**

```python
import argparse
import json
import sys
from pathlib import Path

AGENT_NAME = "spec-reviewer"


def _result(status: str, reason: str, **extra) -> dict:
    payload = {
        "status": status,
        "reason": reason,
        "allowSource": extra.get("allow_source", "(unenforced)"),
        "allowEffective": extra.get("allow_effective", []),
        "scopedIds": extra.get("scoped_ids", []),
        "candidates": extra.get("candidates", []),
        "excluded": extra.get(
            "excluded", {"outOfScope": 0, "sameProvider": 0, "sameId": 0, "noMax": 0}
        ),
    }
    return payload


def pick_candidates(
    registry: list[dict],
    scope: dict | None,
    agent_name: str,
    drafter_refs: list[str],
    parent_model: str,
    enabled_models: list[str],
    limit: int,
) -> dict:
    """Compose the filter chain into the stdout contract (spec §3.2)."""
    if not registry:
        return _result("unprovable", "registry-unavailable")
    if not parent_model:
        return _result("unprovable", "parent-model-missing")
    if any(not ref for ref in drafter_refs):
        return _result("unprovable", "drafter-record-missing")

    registry_ids = [f"{e.get('provider', '')}/{e.get('id', '')}" for e in registry]
    scoped_ids, unsupported = resolve_scoped_ids(enabled_models, registry_ids)
    if unsupported:
        return _result("unprovable", "scoped-pattern-unsupported")

    allow_effective: list[str] = []
    agent_patterns: list[str] | None = None
    if scope and scope.get("enforce") is True:
        allow_effective = expand_allow(list(scope.get("allow") or []), parent_model, scoped_ids)
        agent_scope = (scope.get("agents") or {}).get(agent_name)
        if isinstance(agent_scope, dict):
            agent_enforce = agent_scope.get("enforce", scope.get("enforce"))
            if agent_enforce is True:
                agent_patterns = expand_allow(
                    list(agent_scope.get("allow") or []), parent_model, scoped_ids
                )

    excluded = {"outOfScope": 0, "sameProvider": 0, "sameId": 0, "noMax": 0}
    kept: list[dict] = []
    for entry, full_id in zip(registry, registry_ids):
        if allow_effective and not any(glob_match_scope(p, full_id) for p in allow_effective):
            excluded["outOfScope"] += 1
            continue
        if agent_patterns and not any(glob_match_scope(p, full_id) for p in agent_patterns):
            excluded["outOfScope"] += 1
            continue
        cand_provider, cand_id = parse_model_ref(full_id)
        same_provider = any(
            canonical_segment(parse_model_ref(r)[0]) == canonical_segment(cand_provider)
            for r in drafter_refs
        )
        if same_provider:
            excluded["sameProvider"] += 1
            continue
        if not is_heterogeneous(full_id, drafter_refs):
            excluded["sameId"] += 1
            continue
        if not supports_max(entry):
            excluded["noMax"] += 1
            continue
        kept.append(entry)

    scoped_degraded = bool(scope and scope.get("enforce") is True) and (
        RESERVED_SCOPED in (scope.get("allow") or []) and not scoped_ids
    )
    if not kept:
        reason = "scoped-degraded-to-inherit" if scoped_degraded else "no-heterogeneous-candidate"
        return _result(
            "empty", reason, allow_effective=allow_effective,
            scoped_ids=scoped_ids, excluded=excluded,
        )
    return _result(
        "ok", "ok", allow_effective=allow_effective, scoped_ids=scoped_ids,
        candidates=rank_candidates(kept, limit), excluded=excluded,
    )


def load_inputs(argv: list[str]) -> dict:
    """The only IO boundary: parse argv and read the three JSON files."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry", required=True)
    parser.add_argument("--settings", required=True)
    parser.add_argument("--project-settings")
    parser.add_argument("--drafter-selected", required=True)
    parser.add_argument("--drafter-physical", required=True)
    parser.add_argument("--parent-model", required=True)
    parser.add_argument("--limit", type=int, default=3)
    args = parser.parse_args(argv)

    registry_path = Path(args.registry)
    registry: list[dict] = []
    if registry_path.is_file():
        try:
            loaded = json.loads(registry_path.read_text(encoding="utf-8"))
            registry = loaded if isinstance(loaded, list) else []
        except (json.JSONDecodeError, OSError):
            registry = []

    settings_path = Path(args.settings)
    if not settings_path.is_file():
        return {"early": _result("unprovable", "settings-unlocatable"), "args": args}
    try:
        user_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"early": _result("unprovable", "settings-unreadable"), "args": args}

    project_settings = None
    if args.project_settings:
        project_path = Path(args.project_settings)
        if project_path.is_file():
            try:
                project_settings = json.loads(project_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                project_settings = None

    return {
        "args": args,
        "registry": registry,
        "user_settings": user_settings if isinstance(user_settings, dict) else {},
        "project_settings": project_settings,
    }


def main(argv: list[str] | None = None) -> int:
    """Read inputs, decide, print exactly one JSON object to stdout."""
    inputs = load_inputs(sys.argv[1:] if argv is None else argv)
    if "early" in inputs:
        print(json.dumps(inputs["early"], ensure_ascii=False))
        return 0
    args = inputs["args"]
    user_settings = inputs["user_settings"]
    scope, source = effective_scope(user_settings, inputs["project_settings"])
    payload = pick_candidates(
        registry=inputs["registry"],
        scope=scope,
        agent_name=AGENT_NAME,
        drafter_refs=[args.drafter_selected, args.drafter_physical],
        parent_model=args.parent_model,
        enabled_models=list(user_settings.get("enabledModels") or []),
        limit=args.limit,
    )
    payload["allowSource"] = source if scope else "(unenforced)"
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_review_candidate_pick.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/scripts/pick_reviewer_model.py tests/unit/test_spec_review_candidate_pick.py
git commit -m "feat(spec-cross-review): candidate composition and CLI contract (#284)"
```

---

### Task 6: references 三文件与对应契约断言

**Files:**
- Modify: `pi/spec-cross-review/references/report-template.md`
- Modify: `pi/spec-cross-review/references/edge-cases.md`
- Modify: `pi/spec-cross-review/references/dispatch-contract.md`
- Modify: `tests/unit/test_spec_cross_review_contracts.py`

**Interfaces:**
- Consumes: Task 5 的 stdout 契约（报告头披露字段来源）
- Produces: 报告头新字段 `Dispatched model:` / `Pick:` / `Allow source:`；Mode 两个新取值；edge-cases 新行；dispatch `<DISPATCH_MODEL>`

- [ ] **Step 1: 写失败测试**

在 `tests/unit/test_spec_cross_review_contracts.py` 中：

1. `TestReportTemplate.test_template_fields` 的参数元组追加 `"Dispatched model:"`, `"Pick:"`, `"Allow source:"`。
2. `TestReportTemplate.test_template_pins_mode_enum` 追加两条断言：

```python
        assert "`cross-model (candidate-picked, user-confirmed)`" in template
        assert "`cross-model (candidate-picked, auto)`" in template
```

3. `TestEdgeCaseCoverage.test_edge_case_documented` 的 marker 元组追加 `"scoped"`, `"Override file"`, `"候选为空"`, `"不自动换下一个候选重试"`, `"scoped-pattern-unsupported"`。
4. 新增测试类：

```python
class TestDispatchModelContract:
    """A8: the picked model is pinned per run and never re-picked mid-loop."""

    @pytest.fixture(scope="class")
    def doc(self) -> str:
        return _read(DISPATCH)

    def test_dispatch_model_placeholder(self, doc: str) -> None:
        assert "<DISPATCH_MODEL>" in doc

    def test_no_repick_between_rounds(self, doc: str) -> None:
        assert "不得轮间重挑" in doc
```

（`test_skill_pins_auto_pick_triggers` 属于 Task 7——它钉的是 SKILL.md 内容，本 task 不改 SKILL.md，放这里会让本 task 结束时不绿。）

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_cross_review_contracts.py -v`
Expected: FAIL —— 新字段/新 Mode/新 marker/`<DISPATCH_MODEL>` 均不在文档中；`test_skill_pins_auto_pick_triggers` 也 FAIL（Task 7 才补 SKILL.md）。

- [ ] **Step 3: 改三个 references 文件**

**`report-template.md`**：在 `- Mode:` 行**之前**插入三行（保留原 `Reviewer:` 行不动）：

```markdown
- Dispatched model: `<provider/id>` (per-run override；未改选时记 `(agent effective)`)
- Pick: `none` | `user-confirmed` | `auto (cost-ascending)`
- Allow source: `<生效 settings 路径>` | `(unenforced)`
```

并把 `- Mode:` 行的取值列表扩为：

```markdown
- Mode: `cross-model (preflight verified)` | `cross-model (post-hoc same-physical)` | `degraded (same-model, user-confirmed)` | `cross-model (candidate-picked, user-confirmed)` | `cross-model (candidate-picked, auto)`
```

**`edge-cases.md`**：把首行改为分支表述，并追加下列行（处置文本逐字写死）：

```markdown
| preflight 同构（评审者 effective model 等于起草记录的 selected/physical） | 进入「撞车改选」分支计算候选；候选为空或取数不可证才 **fail-closed** 并输出部署指引 |
| `scoped` 集为空 | 退化为 `inherit`（= 起草者）→ 候选为空 → fail-closed + 部署指引 |
| `Override file` 缺失（复核者无 override） | `settings-unlocatable` → fail-closed，提示先按部署前置钉模型 |
| codemode 不可用 | `registry-unavailable` → fail-closed + 启用 codemode 指引 |
| `enabledModels` 含不支持的 minimatch 元字符 | `scoped-pattern-unsupported` → fail-closed，交用户处置 |
| 候选为空 | fail-closed + 现有部署指引（不自动降级、不放宽 allow） |
| 项目级 modelScope 覆盖用户级 | 取项目级并在报告头 `Allow source` 披露；派发被拒时按下一行处置 |
| 改选后派发仍被 `modelScope` 拒 | 停循环、回显拒绝原文（含 Allowed patterns）、**不自动换下一个候选重试** |
| 同 id 跨 provider | 判为同模型，排除出候选 |
```

**`dispatch-contract.md`**：注入变量表追加一行，并在硬规则段追加一条：

```markdown
| `<DISPATCH_MODEL>` | 撞车改选选定的 `provider/id`（未改选时为空，沿用 agent effective model） |
```

```markdown
- 改选选定后，每轮派发必须**显式**传同一个 `model`，**不得轮间重挑**（复核者身份稳定）。
```

- [ ] **Step 4: 跑测试确认通过（除 SKILL.md 相关一条）**

Run: `uv run pytest tests/unit/test_spec_cross_review_contracts.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/references/report-template.md pi/spec-cross-review/references/edge-cases.md pi/spec-cross-review/references/dispatch-contract.md tests/unit/test_spec_cross_review_contracts.py
git commit -m "feat(spec-cross-review): disclose dispatched model and pick mode (#284)"
```

---

### Task 7: SKILL.md preflight 重写与撞车改选小节

**Files:**
- Modify: `pi/spec-cross-review/SKILL.md`
- Modify: `tests/unit/test_spec_cross_review_contracts.py`
- Modify: `tests/unit/test_issue_driven_contracts.py:280-282`（跨文件 fragment 同步）

**Interfaces:**
- Consumes: Task 5 的脚本 CLI 与 stdout 契约；Task 6 的报告头字段
- Produces: `## 撞车改选（候选计算与披露）` 小节；preflight 7 步；自动档触发字样

- [ ] **Step 1: 写失败测试**

在 `tests/unit/test_spec_cross_review_contracts.py`：

1. `REQUIRED_SECTIONS` 追加 `"## 撞车改选"`。
2. `TestSkillStructure` 追加：

```python
    def test_skill_pins_auto_pick_triggers(self, skill: str) -> None:
        assert "PI_SPEC_REVIEW_AUTO_PICK" in skill
        assert "Gate: auto" in skill

    def test_candidate_pick_section_contract(self, skill: str) -> None:
        section = skill.split("## 撞车改选", 1)[1].split("\n## ", 1)[0]
        assert "pick_reviewer_model.py" in section
        assert "getAvailableOfType" in section
        assert "Override file" in section
        assert "成本升序" in section

    def test_frontmatter_description_mentions_collision(self, skill: str) -> None:
        head = skill.split("---", 2)[1]
        assert "撞车" in head or "候选确认" in head
```

3. `test_deploy_prerequisite_requires_max_thinking` **保持不动**（两个词样必须存活）。

在 `tests/unit/test_issue_driven_contracts.py:280-282`，把 SKILL.md 侧 fragment 换成改写后的新句：

```python
    def test_precedence_citations_are_anchored_by_content(self, texts: dict[str, str]) -> None:
        assert "preflight 处有一次候选确认停点" in texts["spec-cross-review/SKILL.md"]
        assert "进入 ⏸ 等用户" in texts["spec-cross-review/references/edge-cases.md"]
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_spec_cross_review_contracts.py tests/unit/test_issue_driven_contracts.py -v`
Expected: FAIL —— 新小节不存在、frontmatter 无「撞车」、新 fragment 不在 SKILL.md。

- [ ] **Step 3: 改 SKILL.md**

**(a) frontmatter `description`**：把「preflight 校验复核者模型与起草者异构（fail-closed）」改为「preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed」；把「全自动循环至收敛（无真缺口）或轮次上限」改为「全自动循环至收敛（无真缺口）或轮次上限；撞车且未开启自动改选时 preflight 处有一次候选确认停点」。

**(b) 导语段**（首个 `##` 之前）：把「循环全自动跑到收敛，人只在收敛后的 ⏸ 出现。」改为「异构配置下循环全自动跑到收敛；撞车且未开启自动改选时，preflight 处有一次候选确认停点。」

**(c) `## Preflight 门禁` 重写为 7 步**：

```markdown
1. 读草稿头 `Drafted:` / 最近一条 `Revised:` → 起草模型（selected + physical）。
2. 调 `subagent({action:"models", agent:"spec-reviewer"})` → 评审者 effective model / source /
   override file / current session model。**该查询不返回可用模型集合**，候选取数见「撞车改选」。
3. 异构判定：effective model 与 selected / physical 均不相等 → 异构，直接进入循环
   （`Mode: cross-model (preflight verified)`），**不做候选取数**。相等 → 进第 4 步。
   effective model 为 `(unresolved)` / 空，或起草记录缺失 → 视同无法证明异构，**fail-closed**。
4. 撞车 → 按「撞车改选」小节计算候选。
5. 候选 `status=ok`：A 档列候选等一行确认；B 档自动取排序第一并披露。
   `status=empty` / `unprovable` → **fail-closed**，输出部署指引（见「部署前置」）。
6. 选定后每轮派发**显式**传同一个 `model`，不得轮间重挑。
7. 事后审计：每轮报告头记录 child run 的 `model`（来自 run 产物）与主会话该轮 physical
   （`PI_SESSION_FILE` JSONL 最后一条 assistant message 的 `model`）。撞真身则 `Mode` 记
   `cross-model (post-hoc same-physical)`，该轮按降级轮对待。`PI_SESSION_FILE` 读不到时
   报告头 physical 记 `(unavailable, ephemeral session)`，本轮跳过撞真身判定并注明。
```

**(d) 新增 `## 撞车改选（候选计算与披露）` 小节**（放在 `## Preflight 门禁` 之后）：

```markdown
## 撞车改选（候选计算与披露）

撞车时不再只报错，而是从**生效 allow 集合内**确定性地算出候选。计算交给 skill 自带的
确定性脚本 `scripts/pick_reviewer_model.py`，本节只负责取数、调用与披露。

### 取数（两步，缺一不可）

1. **registry**：用 codemode 的 `models.getAvailableOfType("chat")` 取 **live registry** 全量，
   把结果数组写到 `<issue 目录>/research/registry-snapshot.json`（父是唯一写者）。
   **只有这条路径带 `thinkingLevelMap`**，能机检 `max` 档；`{action:"models"}`（不带 agent）
   虽也列 registry 但会截断且无 thinking 信息，**不得用作候选数据源**。
   磁盘模型快照文件同样**不得用作数据源**——它可与 live registry 分叉。
   codemode 不可用 → `registry-unavailable` → fail-closed，并提示启用 codemode。
2. **allow**：读 `{action:"models", agent:"spec-reviewer"}` 返回的 `Override file` 路径指向的
   settings 文件；若目标仓存在项目级 `.pi/settings.json` 且含 `subagents.modelScope`，
   项目级**整块替换**用户级。该字段缺失（复核者无 override）→ `settings-unlocatable` → fail-closed。

### 调用

```bash
python3 <skill 目录>/scripts/pick_reviewer_model.py \
  --registry <issue 目录>/research/registry-snapshot.json \
  --settings <Override file 路径> \
  [--project-settings <repo>/.pi/settings.json] \
  --drafter-selected <provider>/<model> --drafter-physical <provider>/<model> \
  --parent-model <provider>/<model> [--limit 3]
```

stdout 恰一个 JSON object：`status`（`ok` / `empty` / `unprovable`）、`reason`、`allowSource`、
`allowEffective`、`scopedIds`、`candidates`、`excluded`。父按 `status` 分支，不按退出码分支。

### 过滤链（脚本内固化，不得在文档侧另立口径）

registry 可解析 → allow 展开后命中（`scoped` / `inherit` 按 pi 语义展开）→ provider 与起草者不同
**且** model id 不同（归一化后比较，同 id 跨渠道判为同模型）→ `thinkingLevelMap.max` 存在
→ **成本升序**（`cost.input + cost.output`，同价按 `provider/id` 字典序，成本未知排最后）取 ≤3。

### A 档（默认）与 B 档（自动）

- **A 档**：列出候选表（model / 单价 / 上下文 / `max`），停在一行确认，用户回复序号后继续。
- **B 档**：自动取排序第一，输出披露行后**不停顿**。触发条件二选一：
  环境变量 `PI_SPEC_REVIEW_AUTO_PICK=1`，或本 issue `authorization.md` 的 `Gate: auto`。
  本节只**读** `Gate:`，不写不改。

### 披露与失败

报告头必须写 `Dispatched model` / `Pick` / `Allow source`（见 `references/report-template.md`）。
改选后派发仍被 `modelScope` 拒 → 停循环、回显拒绝原文、**不自动换下一个候选重试**。
候选计算脚本异常或输出不合契约 → 按派发失败处理：停循环 + 留痕 + 报错，不手写兜底、不静默重派。
```

**(e) `## 降级` 节**首条补一句：「候选改选**不是降级**——改选后仍是异构 fresh-context 复核；降级仅指用户明确回复「降级复核」的同会话形态。」（pinned 降级提示两行不动。）

**(f) `## 部署前置`**：第 3 条改为「**复核者模型必须支持 `max` 思考档**：profile 的 `thinking: max` 是硬要求；所选模型的 `thinkingLevelMap` 若不含 `max`，会被静默钳到低档而非报错——复核质量静默下降，故候选必须机检 `max`。可选加固：`subagents.modelScope.agents.spec-reviewer.allow` 钉同一模型。」并追加两条：候选为空时按本节配置 allow / `enabledModels` 后重新触发；取数依赖 codemode（`defaultTools` 含 `+codemode`），未启用则 `registry-unavailable` 且 fail-closed。

**(g) `## 失败处理` 表**追加三行（处置文本见 spec §4.1）。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_spec_cross_review_contracts.py tests/unit/test_issue_driven_contracts.py -v`
Expected: PASS（全部；`test_deploy_prerequisite_requires_max_thinking` 的两个词样均存活）

- [ ] **Step 5: 提交**

```bash
git add pi/spec-cross-review/SKILL.md tests/unit/test_spec_cross_review_contracts.py tests/unit/test_issue_driven_contracts.py
git commit -m "feat(spec-cross-review): preflight candidate pick instead of fail-closed (#284)"
```

---

### Task 8: github-issue-driven 锚点与括注同步

**Files:**
- Modify: `pi/github-issue-driven/SKILL.md`
- Modify: `tests/unit/test_issue_driven_contracts.py`

**Interfaces:**
- Consumes: Task 7 改定的 SKILL.md 小节结构
- Produces: 内容锚（替代行号锚）；步 4 交接段新括注

- [ ] **Step 1: 写失败测试**

在 `tests/unit/test_issue_driven_contracts.py` 的 `assert_precedence_clause` 中，把 fragment 列表里的 `":16"`, `":62"`, `":64"`, `":86"`, `"edge-cases.md:19"` 换成内容锚：

```python
        "导语段",
        "## 每轮编排",
        "## 收敛与轮次上限",
        "显式触发落在",
```

并把 `test_mutation_dropping_precedence_scope_breaks_assertion` 的变异目标换成新锚：

```python
    def test_mutation_dropping_precedence_scope_breaks_assertion(self, flow: str) -> None:
        mutated = flow.replace("显式触发落在", "")
        with pytest.raises(AssertionError):
            assert_precedence_clause(mutated)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `uv run pytest tests/unit/test_issue_driven_contracts.py -v`
Expected: FAIL —— flow 文档仍写行号锚，新锚字样不存在。

- [ ] **Step 3: 改 flow 文档**

**(a) 「判定优先级」节的覆盖范围**改为内容锚：

```markdown
覆盖范围：spec-cross-review/SKILL.md 的**导语段**（自述停点）、`## 每轮编排`（进度行与 pinned 收敛行，后者不改写）、`## 收敛与轮次上限`、新增的 `## 撞车改选` 小节，外加 `references/edge-cases.md` 的「**显式触发落在**已收敛 / 已批准状态」行。
```

**(b) 步 4 交接段括注**：把「preflight 校验复核者模型与起草者异构（fail-closed）」改为「preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed」。

- [ ] **Step 4: 跑测试确认通过**

Run: `uv run pytest tests/unit/test_issue_driven_contracts.py tests/unit/test_spec_cross_review_contracts.py -v`
Expected: PASS（全部）

- [ ] **Step 5: 提交**

```bash
git add pi/github-issue-driven/SKILL.md tests/unit/test_issue_driven_contracts.py
git commit -m "refactor(issue-driven): anchor precedence citations by content (#284)"
```

---

### Task 9: 全量回归、lint 与验收对账

**Files:**
- Modify: 无（仅验证；若 lint 报错则修对应文件）
- Create: `docs/superpowers/plans/2026-11-30-spec-review-candidate-pick-acceptance.md`（验收对账表）

**Interfaces:**
- Consumes: Task 1–8 全部产物
- Produces: A9/A10 证据 + 逐项验收对账记录（U1/U2 标 `pending`）

- [ ] **Step 1: 跑全量单测（A9）**

Run: `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60`
Expected: 全绿，覆盖率 ≥60%。失败则修复后重跑，不得下调阈值。

- [ ] **Step 2: 跑 lint 与 format（A10）**

Run: `uv run ruff check zima/ tests/ scripts/ pi/`
Expected: `All checks passed`

Run: `uv run black --check zima/ tests/ scripts/ pi/ --line-length 100`
Expected: `N files would be left unchanged`

若 black 报格式差异：`uv run black zima/ tests/ scripts/ pi/ --line-length 100` 后重跑 check。

- [ ] **Step 3: 逐项跑验收命令并记录**

依次执行 A1–A8、A11 的命令（见 spec §5 矩阵），把**实际命令与结果**写进对账表。

- [ ] **Step 4: 写验收对账表**

创建 `docs/superpowers/plans/2026-11-30-spec-review-candidate-pick-acceptance.md`，每行含：验收 ID、实际执行命令、结果（passed/failed/pending）、证据位置。U1/U2 一律标 `pending`，并写明可执行时机（PR 合并后 + 主 checkout `git pull` + 新会话或 `/reload` + codemode 启用）。

- [ ] **Step 5: 提交**

```bash
git add docs/superpowers/plans/2026-11-30-spec-review-candidate-pick-acceptance.md
git commit -m "test(spec-cross-review): record acceptance reconciliation (#284)"
```

---

## Self-Review

**1. Spec coverage：** A1→T3、A2→T2、A3→T1+T4、A4→T4、A5→T4、A6→T5、A7→T5、A8→T6+T7、A9→T9、A10→T9、A11→T8、U1/U2→T9 对账表标 pending。spec §3.2 的 9 个原因码在 T5 逐个有测试；§3.3 六条口径分别落在 T2（glob）、T3（展开/scoped/项目级）、T4（异构）；§3.6 自动档触发字样在 T6 断言、T7 文档落地；§4.2/4.3/4.4 在 T6；§4.1/4.5 在 T7；§4.6 在 T8。无遗漏。

**2. Placeholder scan：** 无 TBD/TODO；每个代码步骤都有可运行代码；测试步骤都有断言实体。

**3. Type consistency：** `parse_model_ref` 返回 `tuple[str, str]` 在 T1 定义、T3/T4/T5 一致使用；`resolve_scoped_ids` 返回 `tuple[list[str], bool]` 在 T3 定义、T5 一致解包；`rank_candidates` 输出键 `model/costInput/costOutput/costSum/contextWindow/max` 在 T4 定义、T5 测试断言一致；`_result` 的 `excluded` 四键在 T5 内部一致。