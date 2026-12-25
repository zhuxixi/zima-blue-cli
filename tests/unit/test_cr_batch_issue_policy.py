"""Tests for shared code-review issue blocking and count policy."""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_DIR = _REPO_ROOT / "pi" / "github-code-review-batch" / "scripts"

sys.path.insert(0, str(_SCRIPT_DIR))
import issue_policy  # type: ignore[import-not-found]  # noqa: E402


def test_low_defaults_to_non_blocking():
    issue = {"severity": "low"}

    assert issue_policy.normalize_severity(issue) == "low"
    assert issue_policy.is_blocking(issue) is False


def test_medium_high_critical_default_to_blocking():
    for severity in ("medium", "high", "critical"):
        assert issue_policy.is_blocking({"severity": severity}) is True

    assert issue_policy.normalize_severity({}) == "medium"
    assert issue_policy.normalize_severity({"severity": "invalid"}) == "medium"


def test_explicit_boolean_override_wins_for_low():
    assert issue_policy.is_blocking({"severity": "low", "blocking": True}) is True
    assert issue_policy.is_blocking({"severity": "low", "blocking": False}) is False


def test_non_boolean_override_falls_back_to_severity():
    for value in (0, 1, "false", None):
        assert issue_policy.is_blocking({"severity": "medium", "blocking": value}) is True


def test_guideline_anchor_is_not_blocking():
    issue = {"reason": "AGENTS.md", "file": "AGENTS.md", "severity": "medium"}

    assert issue_policy.is_blocking(issue) is False


def test_guideline_anchor_non_canonical_reason_is_not_blocking():
    issue = {"reason": "AGENTS.md 规范", "file": "AGENTS.md", "severity": "high"}

    assert issue_policy.is_blocking(issue) is False


def test_explicit_blocking_override_wins_for_guideline_anchor():
    issue = {"reason": "AGENTS.md", "file": "AGENTS.md", "severity": "low", "blocking": True}

    assert issue_policy.is_blocking(issue) is True


def test_code_anchor_keeps_severity_policy():
    issue = {"reason": "AGENTS.md", "file": "src/a.py", "severity": "medium"}

    assert issue_policy.is_blocking(issue) is True
    assert issue_policy.is_blocking({**issue, "severity": "low"}) is False


def test_nested_guideline_path_is_clamped():
    issue = {"reason": "CLAUDE.md", "file": "src/CLAUDE.md", "severity": "medium"}

    assert issue_policy.is_blocking(issue) is False


def test_normalize_issue_does_not_mutate_input_and_adds_boolean():
    issue = {"severity": "low", "description": "advisory"}

    normalized = issue_policy.normalize_issue(issue)

    assert normalized == {"severity": "low", "description": "advisory", "blocking": False}
    assert issue == {"severity": "low", "description": "advisory"}
    assert normalized is not issue


def test_active_filter_treats_missing_status_as_open():
    assert issue_policy.is_active_issue({}) is True
    assert issue_policy.is_active_issue({"status": "open"}) is True


def test_active_filter_excludes_resolved_acknowledged_and_wontfix():
    assert issue_policy.is_active_issue({"status": "resolved"}) is False
    for resolution in ("resolved", "acknowledged", "wontfix"):
        assert issue_policy.is_active_issue({"resolution": resolution}) is False
        assert issue_policy.is_active_issue({"status": "open", "resolution": resolution}) is False


def test_count_issues_separates_blocking_advisory_and_critical():
    issues = [
        {"severity": "low", "status": "open"},
        {"severity": "medium", "status": "open"},
        {"severity": "critical", "status": "resolved"},
        {"severity": "high", "status": "open", "resolution": "acknowledged"},
    ]

    assert issue_policy.count_issues(issues) == {
        "total": 4,
        "blocking": 3,
        "advisory": 1,
        "critical": 1,
    }
    assert issue_policy.count_issues(issues, active_only=True) == {
        "total": 2,
        "blocking": 1,
        "advisory": 1,
        "critical": 0,
    }


def test_file_category_classification_and_normalization():
    # Non-runtime: docs, Markdown, tests (POSIX, Windows, ./ prefix, root test_*)
    for path in (
        "README.md",
        "./skills-recommend/pi/jfox-split/SKILL.md",
        "docs/design/spec.rst",
        "doc\\guide.txt",
        "tests/unit/test_split_skill_docs.py",
        "src/__tests__/app.test.ts",
        "pkg/foo_test.go",
        "pkg/foo.spec.js",
        "test_root_helper.py",
    ):
        assert issue_policy.is_non_runtime_file(path) is True, f"expected non-runtime: {path}"

    # Runtime code and empty/unknown paths (fail-safe -> runtime)
    for path in (
        "zima/core/daemon_scheduler.py",
        "src/remote/executor-adapter.mjs",
        "pi/github-code-review-batch/scripts/issue_policy.py",
        "",
        None,
    ):
        assert issue_policy.is_non_runtime_file(path) is False, f"expected runtime: {path}"


def test_effective_first_round_rejects_booleans_and_invalid_values():
    assert issue_policy.effective_first_round({"first_round": 2}) == 2
    assert issue_policy.effective_first_round({"first_round": True}) is None
    assert issue_policy.effective_first_round({"first_round": 0}) is None
    assert issue_policy.effective_first_round({"first_round": -1}) is None
    assert issue_policy.effective_first_round({"first_round": "3"}) is None
    assert issue_policy.effective_first_round({}, current_round=3, is_new=True) == 3
    assert issue_policy.effective_first_round({}, current_round=3, is_new=False) is None
    assert issue_policy.effective_first_round({}, current_round=True, is_new=True) is None


def test_round_decay_and_non_runtime_stratification_matrix():
    runtime = "zima/webhook/server.py"
    non_runtime_doc = "skills-recommend/pi/jfox-split/SKILL.md"
    non_runtime_test = "tests/unit/test_split_skill_docs.py"

    # Round 1: both runtime and non-runtime block on medium/high/critical, not low
    for path in (runtime, non_runtime_doc, non_runtime_test):
        assert (
            issue_policy.is_blocking({"file": path, "severity": "medium", "first_round": 1}) is True
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "high", "first_round": 1}) is True
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "low", "first_round": 1}) is False
        )

    # Round 2: runtime still blocks on medium; non-runtime new medium decays to advisory
    assert (
        issue_policy.is_blocking({"file": runtime, "severity": "medium", "first_round": 2}) is True
    )
    for path in (non_runtime_doc, non_runtime_test):
        assert (
            issue_policy.is_blocking({"file": path, "severity": "medium", "first_round": 2})
            is False
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "high", "first_round": 2}) is True
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "critical", "first_round": 2})
            is True
        )

    # Round 3+: ALL files decay new medium to advisory; high/critical still block
    for path in (runtime, non_runtime_doc, non_runtime_test):
        assert (
            issue_policy.is_blocking({"file": path, "severity": "medium", "first_round": 3})
            is False
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "medium", "first_round": 4})
            is False
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "high", "first_round": 3}) is True
        )
        assert (
            issue_policy.is_blocking({"file": path, "severity": "critical", "first_round": 3})
            is True
        )


def test_carried_round1_blocking_survives_in_round3():
    # Unresolved Round-1 medium finding cannot age out just because PR is at Round 3
    carried_doc = {"file": "README.md", "severity": "medium", "first_round": 1}
    carried_runtime = {"file": "zima/cli.py", "severity": "medium", "first_round": 2}
    assert issue_policy.is_blocking(carried_doc, current_round=3, is_new=False) is True
    assert issue_policy.is_blocking(carried_runtime, current_round=3, is_new=False) is True


def test_explicit_boolean_override_wins_over_round_and_file_decay():
    decayed_candidate = {
        "file": "skills-recommend/pi/jfox-split/SKILL.md",
        "severity": "medium",
        "first_round": 3,
        "blocking": True,
    }
    assert issue_policy.is_blocking(decayed_candidate) is True

    high_override_false = {
        "file": "zima/cli.py",
        "severity": "high",
        "first_round": 1,
        "blocking": False,
    }
    assert issue_policy.is_blocking(high_override_false) is False


def test_normalize_and_count_forward_round_context_without_mutation():
    raw_new = {"file": "zima/cli.py", "severity": "medium"}
    normalized = issue_policy.normalize_issue(raw_new, current_round=3, is_new=True)
    assert normalized["blocking"] is False
    assert "blocking" not in raw_new

    counts = issue_policy.count_issues(
        [
            {"file": "zima/cli.py", "severity": "medium", "first_round": 3, "status": "open"},
            {"file": "zima/cli.py", "severity": "high", "first_round": 3, "status": "open"},
            {"file": "README.md", "severity": "medium", "first_round": 2, "status": "open"},
        ],
        active_only=True,
        current_round=3,
    )
    assert counts == {"total": 3, "blocking": 1, "advisory": 2, "critical": 0}
