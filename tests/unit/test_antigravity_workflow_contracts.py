"""Contract gate for the Antigravity lightweight workflow & cross-host skills (issue #296).

Locks the documentation contracts for:
- `antigravity/skills/github-issue-driven/SKILL.md` (6-step lightweight loop)
- `antigravity/skills/github-issue-driven/references/spec-template.md`
- `antigravity/README.md` (zero-duplication `skills.json` mounting)
- Cross-host Antigravity sections in `pi/session-finalize/SKILL.md` and
  `pi/zima-pr-monitor/SKILL.md`
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
AGY_FLOW = _REPO_ROOT / "antigravity" / "skills" / "github-issue-driven" / "SKILL.md"
AGY_SPEC_TPL = (
    _REPO_ROOT
    / "antigravity"
    / "skills"
    / "github-issue-driven"
    / "references"
    / "spec-template.md"
)
AGY_README = _REPO_ROOT / "antigravity" / "README.md"
FINALIZE_SKILL = _REPO_ROOT / "pi" / "session-finalize" / "SKILL.md"
MONITOR_SKILL = _REPO_ROOT / "pi" / "zima-pr-monitor" / "SKILL.md"
CHANGELOG = _REPO_ROOT / "CHANGELOG.md"

BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn", "/home/elling")


def _read(path: Path) -> str:
    assert path.is_file(), f"missing contract document: {path}"
    return path.read_text(encoding="utf-8")


def test_antigravity_flow_frontmatter_and_six_steps():
    text = _read(AGY_FLOW)
    assert text.startswith("---\n")
    head = text.split("---\n", 2)[1]
    assert "name: github-issue-driven" in head
    assert "description:" in head
    for step_heading in (
        "### 步 1：",
        "### 步 2：",
        "### 步 3：",
        "### 步 4：",
        "### 步 5：",
        "### 步 6：",
    ):
        assert step_heading in text, f"missing step heading: {step_heading}"


def test_antigravity_flow_core_contracts():
    text = _read(AGY_FLOW)
    for required in (
        "references/spec-template.md",
        "RequestFeedback: true",
        "可选单轮只读核查（默认跳过）",
        "research",
        ".worktrees/issue-<N>-<shortslug>",
        "~/.github-issue-driven",
        "GITHUB_ISSUE_DRIVEN_HOME",
        "`stepwise`",
        "`design-only`",
        "`auto`",
        "Merge: requires-explicit-user-approval",
        "session-finalize",
        "zima-pr-monitor",
    ):
        assert required in text, f"missing contract token in Antigravity flow: {required}"


def test_spec_template_has_six_sections_and_clear_reports_rules():
    text = _read(AGY_SPEC_TPL)
    for section in (
        "## 1. 核心结论与目标",
        "## 2. 关键决策与非目标",
        "## 3. 架构与数据流",
        "## 4. 模块改动与可测性拆分",
        "## 5. 风险、降级与边界条件",
        "## 6. 验收方式分层矩阵",
    ):
        assert section in text, f"missing spec template section: {section}"
    assert "clear-reports" in text
    assert "禁贴整段实现代码" in text
    assert "高信噪比" in text


def test_antigravity_readme_documents_zero_duplication_mounting():
    text = _read(AGY_README)
    for token in (
        "skills.json",
        "antigravity/skills",
        "include_only",
        "issue-research",
        "zima-pr-monitor",
        "session-finalize",
    ):
        assert token in text, f"missing mounting token in antigravity/README.md: {token}"


def test_cross_host_updates_in_session_finalize_and_zima_pr_monitor():
    finalize = _read(FINALIZE_SKILL)
    for token in (
        "Antigravity",
        "ask_question",
        "transcript.jsonl",
        "--agent antigravity",
        "--format",
    ):
        assert token in finalize, f"missing cross-host token in session-finalize: {token}"

    monitor = _read(MONITOR_SKILL)
    for token in ("Antigravity", "NotificationTimeoutSeconds", "<skill-dir>/scripts/wait-cr.py"):
        assert token in monitor, f"missing cross-host token in zima-pr-monitor: {token}"


def test_no_banned_literals_or_machine_paths():
    for doc in (AGY_FLOW, AGY_SPEC_TPL, AGY_README, FINALIZE_SKILL, MONITOR_SKILL):
        text = _read(doc)
        for banned in BANNED_LITERALS:
            assert banned not in text, f"banned literal {banned!r} found in {doc}"


def test_changelog_mentions_issue_296():
    unreleased = _read(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    assert "#296" in unreleased


def test_antigravity_flow_step6_matches_confidence_driven_finalize():
    text = _read(AGY_FLOW)
    step6 = text.split("### 步 6：", 1)[1].split("\n---", 1)[0]
    assert "- 用 `ask_question` 确认主线是否结束；" not in step6
    for token in (
        "默认置信度驱动",
        "高置信度直通不弹窗",
        "非用户主动触发",
        "显式全手动模式",
        "fail-closed",
        "`ask_question`",
    ):
        assert token in step6, f"missing step-6 sync token: {token}"
