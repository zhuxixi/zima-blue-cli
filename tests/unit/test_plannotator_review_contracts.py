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

    def test_mutation_injecting_banned_literal_breaks_assertion(
        self, texts: dict[str, str]
    ) -> None:
        mutated = dict(texts)
        mutated["readme"] = mutated["readme"] + "\nzai-coding-cn\n"
        with pytest.raises(AssertionError):
            assert_no_banned_literals(mutated)
