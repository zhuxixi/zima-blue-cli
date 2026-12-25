"""Shared severity, blocking, file-category, and count policy for code-review issues."""

from __future__ import annotations

import re
from pathlib import PurePosixPath
from typing import Any, Iterable, Mapping

_VALID_SEVERITIES = ("critical", "high", "medium", "low")
_HIGH_SEVERITIES = ("critical", "high")
_DEFAULT_SEVERITY = "medium"

# Convergence damping thresholds (#326):
# - Runtime files: Round 1-2 block on critical/high/medium; Round 3+ new findings block on critical/high only.
# - Non-runtime files (docs / Markdown / tests): Round 1 blocks on critical/high/medium; Round 2+ new findings block on critical/high only.
ROUND_DECAY_START = 3
NON_RUNTIME_DECAY_START = 2

TEST_PATH_RE = re.compile(
    r"(^|/)(tests?|__tests__)/"
    r"|(^|/)test_[^/]+\.[A-Za-z0-9]+$"
    r"|(^|/)[^/]+_(test|tests|spec)\.[A-Za-z0-9]+$"
    r"|\.(test|spec)\.[A-Za-z0-9]+$"
)
DOC_PATH_RE = re.compile(r"(^|/)docs?/|\.(md|mdx|rst|txt)$", re.IGNORECASE)


def normalize_repo_path(path: Any) -> str:
    """Normalize a repository-relative path to POSIX slashes without leading `./`."""
    if not isinstance(path, str):
        return ""
    normalized = path.strip().replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    return normalized


def is_test_path(path: Any) -> bool:
    """Return whether a path points to a test file or test directory."""
    normalized = normalize_repo_path(path)
    return bool(normalized and TEST_PATH_RE.search(normalized))


def is_doc_path(path: Any) -> bool:
    """Return whether a path points to documentation or prose files."""
    normalized = normalize_repo_path(path)
    return bool(normalized and DOC_PATH_RE.search(normalized))


def is_non_runtime_file(path: Any) -> bool:
    """Return whether a path is a non-runtime file (docs, Markdown, or tests).

    Empty or unknown paths return False (fail-safe: treated as runtime code).
    """
    normalized = normalize_repo_path(path)
    if not normalized:
        return False
    return bool(TEST_PATH_RE.search(normalized) or DOC_PATH_RE.search(normalized))


def _valid_round(value: Any) -> int | None:
    """Return a positive integer round number, rejecting booleans and invalid values."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def effective_first_round(
    issue: Mapping[str, Any],
    *,
    current_round: int | None = None,
    is_new: bool = False,
) -> int | None:
    """Resolve the round in which an issue was first introduced.

    Carried issues keep their original `first_round` so unresolved Round-1/2
    blocking findings cannot age out in later rounds. Only findings missing
    `first_round` that are explicitly marked `is_new=True` fall back to
    `current_round`.
    """
    first = _valid_round(issue.get("first_round"))
    if first is not None:
        return first
    if is_new:
        return _valid_round(current_round)
    return None


def normalize_severity(issue: Mapping[str, Any]) -> str:
    """Return a supported severity, defaulting missing or invalid values to medium."""
    severity = issue.get("severity")
    if severity in _VALID_SEVERITIES:
        return severity
    return _DEFAULT_SEVERITY


def is_blocking(
    issue: Mapping[str, Any],
    *,
    current_round: int | None = None,
    is_new: bool = False,
) -> bool:
    """Return an explicit boolean override or the deterministic policy default.

    Precedence:
    1. Explicit JSON boolean `blocking` override wins (#183).
    2. Guideline-anchored metadata findings are advisory by default (#253).
    3. `severity == "low"` is advisory by default (#183).
    4. Round decay & non-runtime stratification (#326):
       - Any finding introduced in Round >= 3 only blocks on critical/high.
       - Any finding on a non-runtime file introduced in Round >= 2 only blocks on critical/high.
    5. Remaining medium/high/critical findings are blocking.
    """
    blocking = issue.get("blocking")
    if isinstance(blocking, bool):
        return blocking

    reason = str(issue.get("reason", ""))
    if any(name in reason for name in ("CLAUDE.md", "AGENTS.md")):
        anchor = PurePosixPath(normalize_repo_path(issue.get("file", ""))).name
        if anchor in {"CLAUDE.md", "AGENTS.md"}:
            return False

    severity = normalize_severity(issue)
    if severity == "low":
        return False

    eff_round = effective_first_round(issue, current_round=current_round, is_new=is_new)
    if eff_round is not None:
        if eff_round >= ROUND_DECAY_START:
            return severity in _HIGH_SEVERITIES
        if eff_round >= NON_RUNTIME_DECAY_START and is_non_runtime_file(issue.get("file", "")):
            return severity in _HIGH_SEVERITIES

    return True


def normalize_issue(
    issue: Mapping[str, Any],
    *,
    current_round: int | None = None,
    is_new: bool = False,
) -> dict[str, Any]:
    """Copy an issue and add its normalized blocking policy decision."""
    normalized = dict(issue)
    normalized["blocking"] = is_blocking(issue, current_round=current_round, is_new=is_new)
    return normalized


def is_active_issue(issue: Mapping[str, Any]) -> bool:
    """Return whether an issue remains open and actionable.

    Legacy issue dictionaries predate the lifecycle field, so a missing status
    is treated as open. Explicit lifecycle or resolution markers still make a
    finding inactive.
    """
    return issue.get("status", "open") == "open" and issue.get("resolution") not in (
        "resolved",
        "acknowledged",
        "wontfix",
    )


def count_issues(
    issues: Iterable[Mapping[str, Any]],
    active_only: bool = False,
    *,
    current_round: int | None = None,
) -> dict[str, int]:
    """Count total, blocking, advisory, and blocking-critical issues."""
    counts = {"total": 0, "blocking": 0, "advisory": 0, "critical": 0}
    for issue in issues:
        if active_only and not is_active_issue(issue):
            continue

        blocking = is_blocking(issue, current_round=current_round)
        counts["total"] += 1
        if blocking:
            counts["blocking"] += 1
            if normalize_severity(issue) == "critical":
                counts["critical"] += 1
        else:
            counts["advisory"] += 1

    return counts
