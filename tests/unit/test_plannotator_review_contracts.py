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
            "`target: <spec 绝对路径>`",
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
    _require_fragments(cross, (CROSS_HEADING,), "spec-cross-review/SKILL.md")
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
            "不能自动重新打开",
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


CHANGELOG_RELEASE_VERSION = "0.10.0"
CHANGELOG_ENTRY_PREFIX = "**skill**: 步 4 设计 gate 接入 Plannotator"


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


def _release_features_block(changelog: str, version: str = CHANGELOG_RELEASE_VERSION) -> str:
    """Pure: the ``### Features`` block inside ``## [<version>]``."""
    heading = f"## [{version}]"
    start = changelog.find(heading)
    if start == -1:
        raise AssertionError(f"CHANGELOG: [{version}] heading missing")
    end = changelog.find("\n## [", start + len(heading))
    section = changelog[start:] if end == -1 else changelog[start:end]
    f_start = section.find("### Features\n")
    if f_start == -1:
        raise AssertionError(f"CHANGELOG: ### Features missing under [{version}]")
    f_end = section.find("\n### ", f_start + 1)
    return section[f_start:] if f_end == -1 else section[f_start:f_end]


def assert_changelog_entry(changelog: str) -> None:
    """A8: the shipped release Features block carries the issue #283 entry."""
    _require_fragments(
        _release_features_block(changelog),
        (CHANGELOG_ENTRY_PREFIX,),
        f"CHANGELOG [{CHANGELOG_RELEASE_VERSION}] Features",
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

    def test_auto_tier_skips_review(self, texts: dict[str, str]) -> None:
        assert_auto_tier_skips_review(texts["flow"], texts["cross"])

    def test_cross_review_handoff(self, texts: dict[str, str]) -> None:
        assert_cross_review_handoff(texts["cross"], texts["flow"])

    def test_degrade_branches_documented(self, texts: dict[str, str]) -> None:
        assert_degrade_branches_documented(texts["flow"])

    def test_approve_keeps_gate(self, texts: dict[str, str]) -> None:
        assert_approve_keeps_gate(texts["flow"])

    def test_readme_prerequisite_documented(self, texts: dict[str, str]) -> None:
        assert_readme_prerequisite_documented(texts["readme"])

    def test_changelog_entry(self, texts: dict[str, str]) -> None:
        assert_changelog_entry(texts["changelog"])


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

    def test_mutation_injecting_banned_literal_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        mutated = dict(texts)
        mutated["readme"] = mutated["readme"] + "\nzai-coding-cn\n"
        with pytest.raises(AssertionError):
            assert_no_banned_literals(mutated)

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

    def test_mutation_swapping_degrade_rows_breaks_assertion(self, texts: dict[str, str]) -> None:
        flow = texts["flow"]
        lines = flow.splitlines(keepends=True)
        i = next(k for k, line in enumerate(lines) if line.startswith(DEGRADE_ROW_NONINTERACTIVE))
        j = next(k for k, line in enumerate(lines) if line.startswith(DEGRADE_ROW_TOOL_MISSING))
        assert i < j, "fixture precondition: non-interactive row precedes tool-missing row"
        lines[i], lines[j] = lines[j], lines[i]
        with pytest.raises(AssertionError):
            assert_degrade_branches_documented("".join(lines))

    def test_mutation_widening_approve_to_tier_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        flow = texts["flow"]
        mutated = flow.replace("**不动 `Gate:`**", "**可写 `Gate:`**")
        assert mutated != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_approve_keeps_gate(mutated)
        rule_widened = flow.replace("Plannotator 的 Approve", "整档授权")
        assert rule_widened != flow, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_approve_keeps_gate(rule_widened)

    def test_mutation_dropping_readme_switch_breaks_assertion(self, texts: dict[str, str]) -> None:
        readme = texts["readme"]
        mutated = readme.replace("@plannotator/pi-extension", "@plannotator/pi")
        assert mutated != readme, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_readme_prerequisite_documented(mutated)

    def test_mutation_dropping_changelog_entry_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        changelog = texts["changelog"]
        mutated = changelog.replace(CHANGELOG_ENTRY_PREFIX, "**skill**: 步 4 设计评审")
        assert mutated != changelog, "mutation must actually change the document"
        with pytest.raises(AssertionError):
            assert_changelog_entry(mutated)
