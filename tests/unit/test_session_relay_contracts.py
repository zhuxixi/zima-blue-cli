"""Contract gate for the standalone `session-relay` skill (issue #347).

Locks the documentation and registration contracts for `pi/session-relay/SKILL.md`:
frontmatter, six-section structure, six-element handoff template with outer 4-backtick
fence, independence from `session-finalize`, default read-only vs explicit `handoff.md`
persistence, security/degradation boundaries, and cross-host registry updates.
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
RELAY_SKILL = _REPO_ROOT / "pi" / "session-relay" / "SKILL.md"
FINALIZE_SKILL = _REPO_ROOT / "pi" / "session-finalize" / "SKILL.md"
PI_README = _REPO_ROOT / "pi" / "README.md"
AGY_README = _REPO_ROOT / "antigravity" / "README.md"
CHANGELOG = _REPO_ROOT / "CHANGELOG.md"

BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn", "/home/elling")

REQUIRED_SECTIONS = (
    "## 何时使用",
    "## 触发与模式判定",
    "## 信息采集与复用纪律",
    "## 标准接力输出模板",
    "## 按需落盘规范（handoff.md）",
    "## 安全红线与降级边界",
)


def _text(path: Path) -> str:
    assert path.is_file(), f"missing contract document: {path}"
    return path.read_text(encoding="utf-8")


def test_frontmatter_and_triggers():
    text = _text(RELAY_SKILL)
    assert text.startswith("---\n")
    head = text.split("---\n", 2)[1]
    assert "name: session-relay" in head
    assert "description:" in head
    for trigger in (
        "session-relay",
        "session relay",
        "会话接力",
        "handoff",
        "交接报告",
        "下一会话开工指令",
    ):
        assert trigger in head, f"missing trigger token in frontmatter: {trigger}"


def test_required_sections_and_order():
    text = _text(RELAY_SKILL)
    positions = []
    for section in REQUIRED_SECTIONS:
        pos = text.find(section)
        assert pos != -1, f"missing required section: {section}"
        positions.append(pos)
    assert positions == sorted(positions), "required sections are out of order"


def test_six_elements_and_four_backtick_fence():
    text = _text(RELAY_SKILL)
    template_section = text.split("## 标准接力输出模板", 1)[1].split(
        "## 按需落盘规范（handoff.md）", 1
    )[0]
    assert "````markdown" in template_section
    assert "\n````\n" in template_section
    for element in (
        "### 1. 阶段现状",
        "### 2. 开工前必读锚点",
        "### 3. 已定决策",
        "### 4. 硬约束与已知坑",
        "### 5. 本次会话目标与基线核验",
        "### 6. 验收标准与门禁",
        "--kb <kb_name>",
        "目标工作区",
    ):
        assert element in template_section, f"missing template element: {element}"


def test_standalone_and_no_finalize_coupling():
    relay_text = _text(RELAY_SKILL)
    assert "不要求先运行 `session-finalize`" in relay_text
    assert "完全解耦" in relay_text

    finalize_text = _text(FINALIZE_SKILL)
    assert "第 5 段" not in finalize_text
    assert "会话接力" not in finalize_text


def test_readonly_default_and_explicit_handoff_persistence():
    text = _text(RELAY_SKILL)
    mode_section = text.split("## 触发与模式判定", 1)[1].split("## 信息采集与复用纪律", 1)[0]
    assert "纯只读" in mode_section
    assert "零磁盘写入" in mode_section

    persist_section = text.split("## 按需落盘规范（handoff.md）", 1)[1].split(
        "## 安全红线与降级边界", 1
    )[0]
    for token in (
        "${GITHUB_ISSUE_DRIVEN_HOME:-~/.github-issue-driven}/<owner>/<repo>/issue-<N>/handoff.md",
        "不污染目标仓库 commit",
        "禁止静默覆盖",
        "精简起手 Prompt",
    ):
        assert token in persist_section, f"missing persistence token: {token}"


def test_security_degradation_and_cross_host_tokens():
    text = _text(RELAY_SKILL)
    for token in (
        "敏感信息强制脱敏",
        "git status --short",
        "绝不粉饰为干净态",
        "未确认",
        "<待确认目标仓库绝对路径>",
        "非 Git 工作区",
        "Antigravity",
        "ask_question",
        "Pi",
        "question",
        "纯文本提问",
    ):
        assert token in text, f"missing security/degradation/cross-host token: {token}"

    for doc in (RELAY_SKILL, AGY_README):
        content = _text(doc)
        for banned in BANNED_LITERALS:
            assert banned not in content, f"banned literal {banned!r} found in {doc}"


def test_docs_and_changelog_registration():
    assert "`session-relay`" in _text(PI_README)

    agy_readme = _text(AGY_README)
    assert "`session-relay`" in agy_readme
    assert '"session-relay"' in agy_readme
    assert "include_only" in agy_readme

    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    features = unreleased.split("### Features", 1)[1].split("### ", 1)[0]
    assert "#347" in features
    assert "session-relay" in features
