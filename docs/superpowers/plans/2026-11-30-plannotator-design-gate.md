# Plannotator Design Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 github-issue-driven 步 4 的设计确认 ⏸ 换成 Plannotator 浏览器批注评审：`stepwise` / `design-only` 档在 `spec-cross-review` 收敛后用 `plannotator` 工具 `annotate` + `gate: true` 打开 spec 草稿，`Feedback` 修订后自动重开、不补交叉复核，`Approve` 只追加 `Scope:` 不升档；`auto` 档不打开、不提示；非交互宿主降级为纯文本 ⏸。

**Architecture:** 纯文档契约改动 + 一份新的文档契约测试。新机制写在 `pi/github-issue-driven/SKILL.md` 的新节「设计评审（Plannotator）」（前置 / 序列 / 降级表），步 4 新增一条 bullet 指向它，gate 判定规则 4 的括号补一个例子；`pi/spec-cross-review/SKILL.md` 只在文件末尾追加交接节（保行号引用）；`pi/README.md` 前置依赖加一条；`CHANGELOG.md` 加一条。可自动化验证全部落在新建的 `tests/unit/test_plannotator_review_contracts.py`：纯函数断言（输入字符串或字符串字典，无 IO）+ 单一只读 IO 边界 + 每条断言一个 mutation 负控。

**Tech Stack:** Python 3.10+ / pytest；Markdown 文档契约；`uv run pytest`。

**Spec:** `docs/superpowers/specs/2026-11-30-plannotator-design-gate-design.md`（issue #283）

## Global Constraints

- 只改文档与新增一个测试文件；**不改** `tests/unit/test_issue_driven_contracts.py`、`tests/unit/test_spec_cross_review_contracts.py`、任何 `zima/` 运行时代码、任何 pi 扩展配置（spec §2 非目标、§7 边界 3）。
- `pi/github-issue-driven/SKILL.md` 必须保留既有 pinned 子串「收敛后才 ⏸ 暂停等待用户确认设计」，且 `REQUIRED SUB-SKILL: Use spec-cross-review` 仍出现在它之前；步 4 新 bullet 必须出现在该 pinned 子串**之后**（spec §5.6 约束总纲、A1）。
- `pi/spec-cross-review/SKILL.md` 的新增**只能追加在文件末尾**（当前 174 行之后），中间不得插行——github-issue-driven 按行号 `:16/:62/:64/:86` 引用它（spec §5.6 约束总纲、I1）。
- gate 判定规则 4 只扩括号，不动「单点许可不升档」「整档授权才写档位」「判定逻辑不消费」三个 pinned 片段（spec §5.6 (b)、A4）。
- 新文本中不得出现 `~/.pi/`（`TestNoHardcodedModels` 扫 `pi/**/*.md`）与 `BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn")`。
- 档位令牌一律反引号包裹（`` `auto` ``），避免与 `automated E2E` 子串碰撞。
- 降级表里「非交互宿主」行必须在「工具缺席（交互 session）」行**之前**，且排序断言要在「设计评审（Plannotator）」节内按完整行前缀比较（spec A3、R2-D1）。
- outcome 分支按前缀匹配：文档里不得出现 `(N comments)` 字面（spec A1、R1-G1）。
- 全部编辑路径以 `$WT` 开头；`$WT = /home/elling/git-repo/github/zima-blue-cli/.pi/worktrees/issue-283-plannotator-design-gate`。git 操作用 `git -C $WT`。
- 测试命令在 `$WT` 下跑：`cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`；全量 `uv run pytest tests/unit/ -q`。
- `git add` 按文件 stage，不用 `git add -A`。

## File Structure

| 文件 | 责任 | 任务 |
|---|---|---|
| `tests/unit/test_plannotator_review_contracts.py`（新建） | 四份文档的契约断言：loader（唯一 IO）、`_section`、`_require_fragments` 纯函数、7 条文档断言 + 1 条防御断言、每条一个 mutation | 1–4 |
| `pi/github-issue-driven/SKILL.md` | (a) 步 4 新 bullet；(c) 新节「设计评审（Plannotator）」；(b) 规则 4 括号 | 1、3 |
| `pi/spec-cross-review/SKILL.md` | (d) 文件末尾追加「收敛后的交接（Plannotator）」 | 2 |
| `pi/README.md` | (e) 前置依赖新增一条 | 4 |
| `CHANGELOG.md` | (g) `[Unreleased]` › `### Features` 新增一条 | 4 |

---

### Task 1: 契约测试骨架 + A1 评审序列 + 新节落文（spec A1）

**Files:**
- Create: `tests/unit/test_plannotator_review_contracts.py`
- Modify: `pi/github-issue-driven/SKILL.md`（步 4 新 bullet；新节插在「### 与 spec-cross-review 收敛提示的关系」之后、「## 关键纪律」之前）

**Interfaces:**
- Consumes: 无
- Produces: `load_contract_texts(repo_root: Path = _REPO_ROOT) -> dict[str, str]`（键 `flow` / `cross` / `readme` / `changelog`）；`_section(text: str, heading: str) -> str`；`_require_fragments(text: str, fragments: tuple[str, ...], what: str) -> None`；常量 `SECTION_HEADING`、`CROSS_HEADING`、`STEP4_BULLET_PREFIX`、`BANNED_LITERALS`；`assert_review_sequence_documented(flow)`、`assert_no_banned_literals(texts)`。
- 验收：A1（+ A7 的 2 个 mutation）

- [ ] **Step 1: 写失败测试**

创建 `$WT/tests/unit/test_plannotator_review_contracts.py`：

```python
"""Contract gate for the Plannotator design review at step 4 (issue #283).

These tests lock the *documentation contracts* of the Plannotator review
sequence: the step-4 bullet, the new section (prerequisites, sequence,
outcome branches, degrade table), the auto-tier skip, the spec-cross-review
handoff section, the README prerequisite and the CHANGELOG entry.

They assert documentation contracts only; runtime behaviour is covered by the
U1-U4 pilots (issue #283 acceptance matrix).
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_PATHS = {
    "flow": _REPO_ROOT / "pi" / "github-issue-driven" / "SKILL.md",
    "cross": _REPO_ROOT / "pi" / "spec-cross-review" / "SKILL.md",
    "readme": _REPO_ROOT / "pi" / "README.md",
    "changelog": _REPO_ROOT / "CHANGELOG.md",
}
BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn")

SECTION_HEADING = "## 设计评审（Plannotator）"
CROSS_HEADING = "## 收敛后的交接（Plannotator）"
PINNED_STEP4_MARKER = "REQUIRED SUB-SKILL: Use spec-cross-review"
PINNED_STEP4_PAUSE = "收敛后才 ⏸ 暂停等待用户确认设计"
STEP4_BULLET_PREFIX = "- **设计评审（收敛后 · `stepwise` / `design-only` 档）**"


def load_contract_texts(repo_root: Path = _REPO_ROOT) -> dict[str, str]:
    """Read every document this contract spans. Sole IO boundary."""
    texts: dict[str, str] = {}
    for name, path in _PATHS.items():
        resolved = repo_root / path.relative_to(_REPO_ROOT)
        if not resolved.is_file():
            pytest.fail(f"missing contract document: {resolved}")
        texts[name] = resolved.read_text(encoding="utf-8")
    return texts


def _section(text: str, heading: str) -> str:
    """Pure: the body of the ``## <heading>`` section, up to the next level-2 heading."""
    marker = f"{heading}\n"
    start = text.find(marker)
    if start == -1:
        raise AssertionError(f"section missing: {heading}")
    end = text.find("\n## ", start + len(marker))
    return text[start:] if end == -1 else text[start:end]


def _require_fragments(text: str, fragments: tuple[str, ...], what: str) -> None:
    """Pure: every fragment must appear in ``text``; name the first one missing."""
    for fragment in fragments:
        if fragment not in text:
            raise AssertionError(f"{what}: fragment missing: {fragment}")


def assert_review_sequence_documented(flow: str) -> None:
    """A1: step-4 bullet after the pinned pause sentence + the full review sequence."""
    _require_fragments(
        flow, (PINNED_STEP4_MARKER, PINNED_STEP4_PAUSE, STEP4_BULLET_PREFIX), "step 4"
    )
    if not (
        flow.index(PINNED_STEP4_MARKER)
        < flow.index(PINNED_STEP4_PAUSE)
        < flow.index(STEP4_BULLET_PREFIX)
    ):
        raise AssertionError("step-4 review bullet must follow the pinned pause sentence")
    section = _section(flow, SECTION_HEADING)
    _require_fragments(
        section,
        (
            "`auto` 档不打开、不提示",
            "结束 turn 等答案",
            "[spec-review] 打开 Plannotator：",
            '`action: "annotate"`',
            "`gate: true`",
            "`Session: pn-xxxxxx`",
            "`Plannotator: <subject> (pn-xxxxxx) — <outcome>.`",
            "` · N comments`",
            "按前缀匹配，不做全等",
            "- `Feedback`",
            "- `Approved with notes`",
            "- `Approved`",
            "没有消息",
            "保持 ⏸",
            '`action: "list"`',
            "**自动重新打开**",
            "不补 `spec-cross-review`",
            "`plannotator-review-<id>.md`",
            "`Scope: spec-approved @ <ISO8601>`",
            "**不动 `Gate:`**",
            "issue 评论一条",
        ),
        "设计评审 section",
    )


def assert_no_banned_literals(texts: dict[str, str]) -> None:
    """Defence: no hard-coded model literals in any of the four documents."""
    for name, text in texts.items():
        for literal in BANNED_LITERALS:
            if literal in text:
                raise AssertionError(f"{name}: banned literal present: {literal}")


class TestDocuments:
    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        return load_contract_texts()

    def test_review_sequence_documented(self, texts: dict[str, str]) -> None:
        assert_review_sequence_documented(texts["flow"])

    def test_no_banned_literals(self, texts: dict[str, str]) -> None:
        assert_no_banned_literals(texts)


class TestMutations:
    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        return load_contract_texts()

    def test_mutation_dropping_step4_bullet_breaks_assertion(self, texts: dict[str, str]) -> None:
        flow = texts["flow"]
        mutated = flow.replace(STEP4_BULLET_PREFIX, "- **设计评审**")
        assert mutated != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_review_sequence_documented(mutated)

    def test_mutation_injecting_banned_literal_breaks_assertion(self, texts: dict[str, str]) -> None:
        mutated = dict(texts)
        mutated["readme"] = mutated["readme"] + "\nzai-coding-cn\n"
        with pytest.raises(AssertionError):
            assert_no_banned_literals(mutated)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`
Expected: `test_review_sequence_documented` FAIL（`step 4: fragment missing: - **设计评审（收敛后 · …`）；`test_mutation_dropping_step4_bullet_breaks_assertion` FAIL（`mutation must actually change the document`）；其余 PASS。

- [ ] **Step 3: 步 4 新 bullet (a)**

用 edit 工具改 `$WT/pi/github-issue-driven/SKILL.md`。oldText（唯一匹配，步 4「复核留痕」bullet）：

```
   - 复核留痕在 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/research/`（父统一写入），
     轮次结论评论回 issue；收敛后按档位进入本步的 ⏸（`auto` 档直接进入步 5）。
```

newText（原 bullet 保留，其后追加新 bullet）：

```
   - 复核留痕在 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/research/`（父统一写入），
     轮次结论评论回 issue；收敛后按档位进入本步的 ⏸（`auto` 档直接进入步 5）。
   - **设计评审（收敛后 · `stepwise` / `design-only` 档）**：收敛行之后、进入 ⏸ 之前，调用 `plannotator` 工具
     `action: "annotate"`（`gate: true`，target 为 spec 绝对路径）打开 spec 草稿，让用户在浏览器逐段批注 / 直接改 / 批准；
     `auto` 档不打开、不提示。先打印进度行再调用——工具 `terminate: true`，调用后 turn 即结束。反馈 / 批准 / 降级的处置见
     「设计评审（Plannotator）」节。
```

- [ ] **Step 4: 新节 (c)**

同文件。oldText（唯一匹配）：

```
## 关键纪律
```text
留档目录解析
```

newText（新节 + 一个空行，然后原样接回 oldText）：

```
## 设计评审（Plannotator）

步 4 收敛后 ⏸ 处的评审方式：`stepwise` / `design-only` 档用 Plannotator（本地浏览器评审面板，
`npm:@plannotator/pi-extension`）打开 spec 草稿，用户逐段批注、直接改 markdown 或点 Approve，决定以消息
回到会话；`auto` 档不打开、不提示（该档没有人审设计文档的环节）。评审对象是
`~/.github-issue-driven/<owner>/<repo>/issue-<N>/spec.md`——批准后步 5 复制进 worktree 的就是这一版。

### 前置（任一不满足 → 降级）
- 扩展已装且 `plannotator` 工具在本 session 的工具列表里——Pi 宿主默认关闭该工具，需
  `~/.plannotator/config.json` 的 `"agentTool": true` 或环境变量 `PLANNOTATOR_AGENT_TOOL=1`；
- 交互式 session（print / JSON 模式下工具在 session 启动时即被移出工具列表，不可调用）。

### 序列
1. 若本 issue 尚未落盘授权档位，先按「授权从哪来」用散文问一次档位并**结束 turn 等答案**（纯文本，本 turn 不调用工具）；
   答案落盘后：`auto` → 不打开，`[auth] gate=auto · 依据 <路径>` 直接入步 5；`stepwise` / `design-only` → 下一步。
2. 调用之前先打印进度行（调用后 turn 立即结束，之后再输出会被截断）：

   [spec-review] 打开 Plannotator：<spec 绝对路径>

3. 调用 `plannotator`：`action: "annotate"`、`target: <spec 绝对路径>`、`gate: true`。返回文本含 review URL 与
   `Session: pn-xxxxxx`；随后结束 turn，等消息。
4. 决定以用户消息回来，首行固定为 `Plannotator: <subject> (pn-xxxxxx) — <outcome>.`；outcome 为 `Feedback` /
   `Approved with notes` / `Approved` 之一，可带 ` · N comments` 后缀——按前缀匹配，不做全等：
   - `Feedback`：按锚点逐条修订 spec（头部追加 `Revised:` 行），在 `research/` 落
     `plannotator-review-<id>.md`（review id、时间、批注摘要、逐条处置），然后**自动重新打开**（回到第 2 步，
     新 id）。不补 `spec-cross-review`——批注是用户与起草 agent 的直接对话，用户即终审。
   - `Approved with notes`：notes 是非阻塞指引，写进 spec 末尾「## 实现备注」（不重开），按批准处理。
   - `Approved`：进入第 5 步。
   - 没有消息：用户关掉页面不发任何消息。保持 ⏸，等用户在会话里说下一步；需要时 `action: "list"` 查仍开着的
     review、`action: "close"` 收掉。
5. 批准后：`authorization.md` 追加一行 `Scope: spec-approved @ <ISO8601>`（**不动 `Gate:`**——Approve 是单点
   许可，不升档）；issue 评论一条（review id、URL、批准时间）；进入步 5。

### 降级
| 情形 | 判定依据 | 行为 |
|---|---|---|
| 非交互宿主 | session 由 PJob / daemon 以 print / JSON 模式拉起（无 UI：工具列表无 `plannotator`，且 `question` 类交互工具不可用） | 一律纯文本 ⏸，不提示 slash 命令；按 `stepwise` 暂停（见「失败处理」表） |
| 工具缺席（交互 session） | 工具列表无 `plannotator` 但 session 有 UI | 扩展已装 → 提示用户手动 `/plannotator-annotate <spec 绝对路径> --gate`，决定消息同上；未装 → 纯文本 ⏸ |
| 打开失败 | 调用报错（含 `no interactive UI` 防御串、固定端口被占） | 打印错误原文，纯文本 ⏸ |
| 用户拿不到页面 | 用户在会话里说打不开 | 纯文本 ⏸ |

判定顺序：先判交互性，再判工具是否在列。纯文本 ⏸ = 现行行为：给出 spec 路径 + 决策摘要，等用户文字确认。
降级时进度行写 `[spec-review] 降级：<原因>`。spec-cross-review 侧的对应说明见其 SKILL.md 末节「收敛后的交接（Plannotator）」。

## 关键纪律
```text
留档目录解析
```

- [ ] **Step 5: 自检插入位置**

Run: `cd $WT && rg -n "^## |^### " pi/github-issue-driven/SKILL.md`
Expected: 「## 设计评审（Plannotator）」紧接在「### 与 spec-cross-review 收敛提示的关系（判定优先级）」段之后、「## 关键纪律」之前；`rg -c "\(N comments" pi/github-issue-driven/SKILL.md` → 0。

- [ ] **Step 6: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py tests/unit/test_issue_driven_contracts.py -q`
Expected: 全部 PASS（既有契约文件同时证明 pinned 子串与三片段未动）。

- [ ] **Step 7: Commit**

```bash
git -C $WT add tests/unit/test_plannotator_review_contracts.py pi/github-issue-driven/SKILL.md
git -C $WT commit -m "feat(skill): add Plannotator design review section at step 4 with contract tests (issue #283)"
```

---

### Task 2: A2 auto 档跳过 + A6 交接节（spec A2、A6）

**Files:**
- Modify: `tests/unit/test_plannotator_review_contracts.py`（追加两条断言、两个正向用例、两个 mutation）
- Modify: `pi/spec-cross-review/SKILL.md`（**只在文件末尾追加**）

**Interfaces:**
- Consumes: Task 1 的 `load_contract_texts`、`_section`、`_require_fragments`、`SECTION_HEADING`、`CROSS_HEADING`
- Produces: `assert_auto_tier_skip_review(flow: str, cross: str) -> None`、`assert_cross_review_handoff(cross: str, flow: str) -> None`
- 验收：A2、A6（A7 的 2 个 mutation；A6 的既有全量单测在 Task 4 跑）

- [ ] **Step 1: 写失败测试**

在 `$WT/tests/unit/test_plannotator_review_contracts.py` 的 `assert_no_banned_literals` 定义**之前**插入：

```python
def assert_auto_tier_skips_review(flow: str, cross: str) -> None:
    """A2: both skill docs say the auto tier neither opens nor hints a review."""
    _require_fragments(
        _section(flow, SECTION_HEADING), ("`auto` 档不打开、不提示",), "设计评审 section"
    )
    _require_fragments(
        _section(cross, CROSS_HEADING), ("`auto` 档不停、不打开",), "收敛后的交接 section"
    )


def assert_cross_review_handoff(cross: str, flow: str) -> None:
    """A6: the handoff section exists, disclaims tool use, and flow points back at it."""
    _require_fragments(
        cross, (CROSS_HEADING,), "spec-cross-review/SKILL.md"
    )
    _require_fragments(
        _section(cross, CROSS_HEADING),
        ("不调用 Plannotator", "不回到本 skill 的复核循环", "设计评审（Plannotator）"),
        "收敛后的交接 section",
    )
    _require_fragments(
        _section(flow, SECTION_HEADING),
        ("收敛后的交接（Plannotator）",),
        "设计评审 section",
    )
```

在 `TestDocuments` 里追加（`test_no_banned_literals` 之后）：

```python
    def test_auto_tier_skips_review(self, texts: dict[str, str]) -> None:
        assert_auto_tier_skips_review(texts["flow"], texts["cross"])

    def test_cross_review_handoff(self, texts: dict[str, str]) -> None:
        assert_cross_review_handoff(texts["cross"], texts["flow"])
```

在 `TestMutations` 里追加：

```python
    def test_mutation_auto_tier_opening_review_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        flow = texts["flow"]
        mutated = flow.replace("`auto` 档不打开、不提示", "`auto` 档照常打开")
        assert mutated != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_auto_tier_skips_review(mutated, texts["cross"])

    def test_mutation_dropping_handoff_section_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        cross = texts["cross"]
        mutated = cross.replace(CROSS_HEADING, "## 收敛后的交接")
        assert mutated != cross, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_cross_review_handoff(mutated, texts["flow"])
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`
Expected: `test_auto_tier_skips_review`、`test_cross_review_handoff` FAIL（`section missing: ## 收敛后的交接（Plannotator）`）；两个新 mutation FAIL（`mutation must actually change` 或 section missing 导致 replace 后仍 raise 之外的 AssertionError 类型不匹配——以实际输出为准，两者必须都是 FAIL）；Task 1 的用例仍 PASS。

- [ ] **Step 3: 末尾追加交接节 (d)**

先确认当前行数：`cd $WT && wc -l pi/spec-cross-review/SKILL.md` → 174。用 bash 追加（文件末尾无尾随空行时先补一个空行）：

```bash
cd $WT && printf '\n## 收敛后的交接（Plannotator）\n\n本 skill 只输出收敛行，不调用 Plannotator。收敛后的 ⏸ 由 github-issue-driven「设计评审（Plannotator）」节承接：\n`stepwise` / `design-only` 档用 `plannotator` 工具打开 spec 草稿让用户批注 / 批准（降级时为纯文本 ⏸），\n`auto` 档不停、不打开。用户批注导致的修订**不回到本 skill 的复核循环**（用户即终审）。\n' >> pi/spec-cross-review/SKILL.md
```

- [ ] **Step 4: 自检零行号漂移**

Run: `cd $WT && git -C $WT diff --stat pi/spec-cross-review/SKILL.md && git -C $WT diff pi/spec-cross-review/SKILL.md | rg -c '^-[^-]'`
Expected: 只有 `+` 行（4–5 行新增），`-` 行数 = 0（若原文件末尾无换行导致最后一行被标记为修改，确认 `diff` 里 `-` 行与 `+` 行内容相同、仅尾随换行差异，并在 commit message 里不必说明）。

- [ ] **Step 5: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py tests/unit/test_spec_cross_review_contracts.py -q`
Expected: 全部 PASS。

- [ ] **Step 6: Commit**

```bash
git -C $WT add tests/unit/test_plannotator_review_contracts.py pi/spec-cross-review/SKILL.md
git -C $WT commit -m "docs(skill): spec-cross-review hands the post-convergence pause to Plannotator review (issue #283)"
```

---

### Task 3: A3 降级分支排序 + A4 Approve 不升档（spec A3、A4）

**Files:**
- Modify: `tests/unit/test_plannotator_review_contracts.py`（追加两条断言、两个正向用例、两个 mutation）
- Modify: `pi/github-issue-driven/SKILL.md:112`（gate 判定规则 4 括号）

**Interfaces:**
- Consumes: Task 1/2 的 loader、`_section`、`_require_fragments`、`SECTION_HEADING`
- Produces: `assert_degrade_branches_documented(flow: str) -> None`、`assert_approve_keeps_gate(flow: str) -> None`、常量 `DEGRADE_ROW_NONINTERACTIVE = "| 非交互宿主 |"`、`DEGRADE_ROW_TOOL_MISSING = "| 工具缺席（交互 session） |"`、`RULE4_PREFIX = "4. **单点许可不升档**"`
- 验收：A3、A4（A7 的 2 个 mutation）

- [ ] **Step 1: 写失败测试**

在 `assert_no_banned_literals` 之前插入：

```python
DEGRADE_ROW_NONINTERACTIVE = "| 非交互宿主 |"
DEGRADE_ROW_TOOL_MISSING = "| 工具缺席（交互 session） |"
RULE4_PREFIX = "4. **单点许可不升档**"


def assert_degrade_branches_documented(flow: str) -> None:
    """A3: four degrade rows, non-interactive first (full-row prefix, inside the section)."""
    section = _section(flow, SECTION_HEADING)
    _require_fragments(
        section,
        (
            DEGRADE_ROW_NONINTERACTIVE,
            DEGRADE_ROW_TOOL_MISSING,
            "| 打开失败 |",
            "| 用户拿不到页面 |",
            "不提示 slash",
            "判定顺序：先判交互性",
            "[spec-review] 降级：<原因>",
            "/plannotator-annotate <spec 绝对路径> --gate",
        ),
        "降级 table",
    )
    if section.index(DEGRADE_ROW_NONINTERACTIVE) > section.index(DEGRADE_ROW_TOOL_MISSING):
        raise AssertionError("degrade table: non-interactive row must precede tool-missing row")


def assert_approve_keeps_gate(flow: str) -> None:
    """A4: the new section keeps Gate: untouched; rule 4 names the Plannotator Approve."""
    _require_fragments(_section(flow, SECTION_HEADING), ("**不动 `Gate:`**",), "设计评审 section")
    rule4 = [line for line in flow.splitlines() if line.startswith(RULE4_PREFIX)]
    if len(rule4) != 1:
        raise AssertionError(f"gate rule 4 line not found exactly once: {len(rule4)}")
    _require_fragments(rule4[0], ("Plannotator 的 Approve", "单点许可不升档"), "gate rule 4")
```

在 `TestDocuments` 追加：

```python
    def test_degrade_branches_documented(self, texts: dict[str, str]) -> None:
        assert_degrade_branches_documented(texts["flow"])

    def test_approve_keeps_gate(self, texts: dict[str, str]) -> None:
        assert_approve_keeps_gate(texts["flow"])
```

在 `TestMutations` 追加：

```python
    def test_mutation_swapping_degrade_rows_breaks_assertion(self, texts: dict[str, str]) -> None:
        flow = texts["flow"]
        lines = flow.splitlines(keepends=True)
        i = next(k for k, line in enumerate(lines) if line.startswith(DEGRADE_ROW_NONINTERACTIVE))
        j = next(k for k, line in enumerate(lines) if line.startswith(DEGRADE_ROW_TOOL_MISSING))
        assert i < j, "fixture precondition: non-interactive row precedes tool-missing row"
        lines[i], lines[j] = lines[j], lines[i]
        with pytest.raises(AssertionError):
            assert_degrade_branches_documented("".join(lines))

    def test_mutation_widening_approve_to_tier_breaks_assertion(self, texts: dict[str, str]) -> None:
        flow = texts["flow"]
        mutated = flow.replace("**不动 `Gate:`**", "**可写 `Gate:`**")
        assert mutated != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_approve_keeps_gate(mutated)
        rule_widened = flow.replace("Plannotator 的 Approve", "整档授权")
        assert rule_widened != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_approve_keeps_gate(rule_widened)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`
Expected: `test_approve_keeps_gate` FAIL（`gate rule 4: fragment missing: Plannotator 的 Approve`）；`test_mutation_widening_approve_to_tier_breaks_assertion` FAIL（第二个 replace 未改变文档 → `mutation must actually change`）；`test_degrade_branches_documented` 与 `test_mutation_swapping_degrade_rows_breaks_assertion` PASS（Task 1 已写好降级表；mutation 交换行序后必须 raise，若不 raise 说明排序断言失效——停下排查而不是改测试）。

- [ ] **Step 3: 规则 4 括号 (b)**

用 edit 工具改 `$WT/pi/github-issue-driven/SKILL.md`。oldText（唯一匹配）：

```
4. **单点许可不升档**：用户对**单次动作**的许可（如步 4 的「设计可以，继续」）只在当次 turn 生效——
```

newText：

```
4. **单点许可不升档**：用户对**单次动作**的许可（如步 4 的「设计可以，继续」或 Plannotator 的 Approve）只在当次 turn 生效——
```

- [ ] **Step 4: 跑测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py tests/unit/test_issue_driven_contracts.py -q`
Expected: 全部 PASS（`assert_gate_branching` 的三个 pinned 片段仍在）。

- [ ] **Step 5: Commit**

```bash
git -C $WT add tests/unit/test_plannotator_review_contracts.py pi/github-issue-driven/SKILL.md
git -C $WT commit -m "test(skill): lock degrade-row ordering and approve-keeps-gate contracts (issue #283)"
```

---

### Task 4: A5 README 前置依赖 + A8 CHANGELOG + 全量回归（spec A5、A8、A6 全量）

**Files:**
- Modify: `tests/unit/test_plannotator_review_contracts.py`（追加两条断言、两个正向用例、两个 mutation）
- Modify: `pi/README.md`（「前置依赖」列表末尾）
- Modify: `CHANGELOG.md`（`[Unreleased]` › `### Features` 列表末尾）

**Interfaces:**
- Consumes: loader、`_require_fragments`
- Produces: `assert_readme_prerequisite_documented(readme: str) -> None`、`assert_changelog_entry(changelog: str) -> None`、常量 `CHANGELOG_ENTRY_PREFIX = "**skill**: 步 4 设计评审接入 Plannotator"`
- 验收：A5、A8（A7 的 2 个 mutation → 共 8 个）、A6 全量（`uv run pytest tests/unit/ -q`）

- [ ] **Step 1: 写失败测试**

在 `assert_no_banned_literals` 之前插入：

```python
CHANGELOG_ENTRY_PREFIX = "**skill**: 步 4 设计评审接入 Plannotator"


def assert_readme_prerequisite_documented(readme: str) -> None:
    """A5: README names the extension, the agentTool switch, and the non-interactive fallback."""
    _require_fragments(
        readme,
        (
            "@plannotator/pi-extension",
            "0.79.1",
            '`"agentTool": true`',
            "PLANNOTATOR_AGENT_TOOL",
            "降级为纯文本确认",
        ),
        "pi/README.md",
    )


def _unreleased_features_block(changelog: str) -> str:
    """Pure: the ``### Features`` block inside ``## [Unreleased]``."""
    start = changelog.find("## [Unreleased]\n")
    if start == -1:
        raise AssertionError("CHANGELOG: [Unreleased] heading missing")
    end = changelog.find("\n## [", start + 1)
    unreleased = changelog[start:] if end == -1 else changelog[start:end]
    f_start = unreleased.find("### Features\n")
    if f_start == -1:
        raise AssertionError("CHANGELOG: ### Features missing under [Unreleased]")
    f_end = unreleased.find("\n### ", f_start + 1)
    return unreleased[f_start:] if f_end == -1 else unreleased[f_start:f_end]


def assert_changelog_entry(changelog: str) -> None:
    """A8: the [Unreleased] Features block carries the issue #283 entry."""
    _require_fragments(
        _unreleased_features_block(changelog), (CHANGELOG_ENTRY_PREFIX,), "CHANGELOG [Unreleased] Features"
    )
```

在 `TestDocuments` 追加：

```python
    def test_readme_prerequisite_documented(self, texts: dict[str, str]) -> None:
        assert_readme_prerequisite_documented(texts["readme"])

    def test_changelog_entry(self, texts: dict[str, str]) -> None:
        assert_changelog_entry(texts["changelog"])
```

在 `TestMutations` 追加：

```python
    def test_mutation_dropping_readme_switch_breaks_assertion(self, texts: dict[str, str]) -> None:
        readme = texts["readme"]
        mutated = readme.replace("@plannotator/pi-extension", "@plannotator/pi")
        assert mutated != readme, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_readme_prerequisite_documented(mutated)

    def test_mutation_dropping_changelog_entry_breaks_assertion(self, texts: dict[str, str]) -> None:
        changelog = texts["changelog"]
        mutated = changelog.replace(CHANGELOG_ENTRY_PREFIX, "**skill**: 步 4 设计评审")
        assert mutated != changelog, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_changelog_entry(mutated)
```

- [ ] **Step 2: 跑测试确认失败**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`
Expected: `test_readme_prerequisite_documented`、`test_changelog_entry` 及其两个 mutation FAIL；其余 PASS。

- [ ] **Step 3: README 前置依赖 (e)**

用 edit 工具改 `$WT/pi/README.md`。oldText（唯一匹配，「前置依赖」最后一条）：

```
- 部署前置：`subagents.agentOverrides.spec-reviewer.model` 设为与常用起草模型异构的模型
  （`pi/agents/spec-reviewer.md` 故意不带 model 字段；详见 `pi/spec-cross-review/SKILL.md` 部署前置节）
```

newText（原条目保留，其后追加）：

```
- 部署前置：`subagents.agentOverrides.spec-reviewer.model` 设为与常用起草模型异构的模型
  （`pi/agents/spec-reviewer.md` 故意不带 model 字段；详见 `pi/spec-cross-review/SKILL.md` 部署前置节）
- `npm:@plannotator/pi-extension`（Pi ≥ 0.79.1；步 4 设计评审用）——Pi 宿主默认关闭 agent 工具，需在
  `~/.plannotator/config.json` 设 `"agentTool": true`（或环境变量 `PLANNOTATOR_AGENT_TOOL=1`）；缺失或
  非交互 session 时步 4 降级为纯文本确认
```

- [ ] **Step 4: CHANGELOG 条目 (g)**

用 edit 工具改 `$WT/CHANGELOG.md`。oldText（唯一匹配，Features 最后一条的末行）：

```
- **skill**: new `spec-cross-review` — step-4 design-doc cross-review (five lenses, three-tier
  findings, convergence gate before user confirmation) (#250; manual model switch superseded
  by #254 below)
```

newText（原条目保留，其后追加）：

```
- **skill**: new `spec-cross-review` — step-4 design-doc cross-review (five lenses, three-tier
  findings, convergence gate before user confirmation) (#250; manual model switch superseded
  by #254 below)
- **skill**: 步 4 设计评审接入 Plannotator——`stepwise` / `design-only` 档收敛后用 `plannotator` 工具
  `annotate` + `gate: true` 在浏览器打开 spec 让用户批注 / 批准，`Feedback` 修订后自动重开、不补交叉复核，
  `Approve` 只追加 `Scope:` 不升档；`auto` 档不打开、不提示；非交互宿主降级为纯文本 ⏸ (issue #283)
```

- [ ] **Step 5: 跑新测试确认通过**

Run: `cd $WT && uv run pytest tests/unit/test_plannotator_review_contracts.py -q`
Expected: 8 个 TestDocuments 用例 + 8 个 TestMutations 用例全部 PASS。

- [ ] **Step 6: 全量单测 + lint（A6 全量）**

Run: `cd $WT && uv run pytest tests/unit/ -q && uv run ruff check tests/unit/test_plannotator_review_contracts.py && uv run black --check tests/unit/test_plannotator_review_contracts.py --line-length 100`
Expected: 61+1 个测试文件全绿；ruff 无报错；black 无 reformat（若有，先 `uv run black tests/unit/test_plannotator_review_contracts.py --line-length 100` 再重跑测试）。

- [ ] **Step 7: Commit**

```bash
git -C $WT add tests/unit/test_plannotator_review_contracts.py pi/README.md CHANGELOG.md
git -C $WT commit -m "docs(skill): document Plannotator prerequisite and changelog entry (issue #283)"
```

---

### Task 5: 合并后手动验证 U1–U4（spec §6 用户实测；post-implementation manual verification）

**Files:** 无（纯操作；观察结果记录到 issue #283 评论与最终报告）

**Interfaces:**
- Consumes: 合并后的 main（本地主 checkout 必须先 `git checkout main && git pull`——pi 技能包从本地路径加载，远端合并 ≠ 本地生效）
- Produces: U1 / U2 / U4 的观察记录（一次试点），U3 的观察记录（单独一次 PJob）
- 验收：U1、U2、U3、U4

- [ ] **Step 0: 执行时机**——PR 合并后、**新开** pi session。合并前在最终报告中标 `pending`，不得宣称验收完成。

- [ ] **Step 1: U1 + U2 + U4 试点（交互 session，`stepwise` 档）**

1. 主 checkout：`git checkout main && git pull`，确认 `rg -n "设计评审（Plannotator）" pi/github-issue-driven/SKILL.md` 有命中。
2. 新开 pi session，认领一个真实的、尚未写过 `authorization.md` 的 issue，按 github-issue-driven 走到步 4 收敛（或用一个只到步 4 的 issue）。
3. 观察 U1：收敛行之后，会话是否先问档位、答「逐步确认」后是否打印 `[spec-review] 打开 Plannotator：<路径>` 并在浏览器打开 spec 且带 Approve 按钮；会话是否打印 `pn-` id。通过标准：三项全部出现。
4. 观察 U2：在页面里对 2 段加批注 → Send Feedback。会话是否收到首行 `— Feedback · 2 comments.` 的消息；spec 两段是否按批注修订并追加 `Revised:` 行；`research/plannotator-review-<id>.md` 是否存在且含两条处置；是否自动重开（新 `pn-` id）；全程是否未派发 spec-reviewer。通过标准：五项全部满足。
5. 观察 U4：点 Approve 后检查 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/authorization.md` 是否只新增 `Scope: spec-approved @ …`、`Gate:` 行不变；issue 是否有一条含 `pn-` id 与 URL 的批准评论。通过标准：两项满足。
6. 若真实消息首行形态与 ` · N comments` 不同：只改文档字面量 + A1 断言片段，另开 fix PR，并在 issue 评论记录。

- [ ] **Step 2: U3 试点（非交互，单独一次）**

1. 构造 pi 类型 agent（基础命令 `pi -p`，见 `zima/models/agent.py:177`）+ workflow prompt：「认领 issue #<N>，按 github-issue-driven 执行到步 4 收敛」，`zima pjob run <code>`。
2. 前置：PJob 环境里 `gh` 已登录；`authorization.md` **不预落盘**（预期走 `stepwise` 暂停）。
3. 观察：是否未调用 `plannotator`、未提示 slash 命令、输出 `[spec-review] 降级：<原因>`、按 `stepwise` 暂停。通过标准：四项全部满足。
4. 若暴露 PJob 环境差异（gh 登录、授权预落盘），按失败分支如实记录，不改设计。

---

## Self-Review

**Spec coverage（spec §5.6 交付物 → 任务）**：(a) Task 1；(b) Task 3；(c) Task 1；(d) Task 2；(e) Task 4；(f) Tasks 1–4；(g) Task 4。验收矩阵：A1→T1，A2→T2，A3→T3，A4→T3，A5→T4，A6→T2（断言）+T4（全量），A7→T1–T4（8 个 mutation），A8→T4，U1/U2/U4→T5 Step 1，U3→T5 Step 2。无遗漏。

**Placeholder scan**：无 TBD / TODO；每个代码步骤含完整代码或逐字 oldText/newText。

**Type consistency**：`load_contract_texts` 返回 `dict[str, str]`，键名 `flow` / `cross` / `readme` / `changelog` 四任务一致；`_section(text, heading)`、`_require_fragments(text, fragments, what)` 签名一致；常量 `SECTION_HEADING` / `CROSS_HEADING` / `STEP4_BULLET_PREFIX` / `DEGRADE_ROW_*` / `RULE4_PREFIX` / `CHANGELOG_ENTRY_PREFIX` 各只定义一次。
