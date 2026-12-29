#!/usr/bin/env python3
"""Deterministic release orchestrator and safe local-service upgrade helper (#364).

Responsibilities:
1. Pure logic & validation (zero external side effects):
   - Version calculation (`auto`/`patch`/`minor`/`major`/`X.Y.Z`) and empty-release guard.
   - Conventional-commit parsing, CHANGELOG rendering, legacy `## [Unreleased]` cleanup,
     and release-notes / PR-number extraction.
   - Release-only 3-file PR verification (mirrors CI `detect-release-only`).
   - PR status-check rollup evaluation.
   - Layer B anti-suicide hazard detection, upgrade/rollback command builders, and `/health`
     payload validation.
2. Layer A — Deterministic repository release to PyPI (`check` / `bump` / `verify` / `run`):
   - Never mutates the main checkout; performs file bumps and `uv build` inside a temporary
     isolated git worktree under `/tmp/zima-release-<ver>-*/wt` (unconditionally cleaned up).
   - Opens release PR, waits for release-only fast CI (`detect-release-only` + `lint` +
     `quality-gate`), squash-merges, fetches exact `mergeCommit` SHA, runs fail-closed
     `verify`, creates GitHub Release pinned with `--target <merge_sha>`, and waits for
     `.github/workflows/publish.yml` and PyPI JSON API availability.
   - Strictly decoupled: `run` never touches local `uv tool` installations or `systemd` units.
3. Layer B — Manual-only local service upgrade (`upgrade-local`):
   - Never invoked by `run` or unattended timers.
   - Enforces three-layer anti-suicide guards (cgroup, ancestor cmdlines, Zima runtime env),
     dual-channel in-flight PJob draining (read-only history scan + `pgrep` with two
     consecutive zero confirmations), PyPI readiness polling, no-cache `uv tool install
     --upgrade`, `zima-webhook.service` restart, and post-restart `/health` verification.

Usage:
    uv run python scripts/release.py check [--bump auto|patch|minor|major|X.Y.Z] [--fetch]
    uv run python scripts/release.py bump <auto|patch|minor|major|X.Y.Z> [--dry-run] [--root DIR]
    uv run python scripts/release.py verify [--ref REF] [--version X.Y.Z] [--root DIR]
    uv run python scripts/release.py run [--bump auto|patch|minor|major|X.Y.Z] [--dry-run] [--force]
    uv run python scripts/release.py upgrade-local [--version X.Y.Z] [--extra tui] [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
REPO_SLUG = "zhuxixi/zima-blue-cli"
PACKAGE_NAME = "zima-blue-cli"
PYPI_JSON_URL = f"https://pypi.org/pypi/{PACKAGE_NAME}/json"
PYPI_SIMPLE_INDEX = "https://pypi.org/simple"

ALLOWED_RELEASE_FILES: frozenset[str] = frozenset({"pyproject.toml", "uv.lock", "CHANGELOG.md"})
RELEASE_MODIFIED_FILES: tuple[str, ...] = ("pyproject.toml", "uv.lock", "CHANGELOG.md")

# Substantive commit types that trigger automatic releases in `--bump auto` mode.
RELEASABLE_TYPES: frozenset[str] = frozenset({"feat", "fix", "perf"})
# Functional commit types checked by `verify` against the top CHANGELOG section.
FUNCTIONAL_TYPES: frozenset[str] = frozenset({"feat", "fix", "refactor", "docs", "perf"})

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
PYPROJECT_VERSION_RE = re.compile(r'^version\s*=\s*"(\d+\.\d+\.\d+)"', re.MULTILINE)
VERSION_LINE_RE = re.compile(r'^\s*version\s*=\s*"(\d+\.\d+\.\d+)"\s*$')
EXTRA_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

CONVENTIONAL_SUBJECT_RE = re.compile(
    r"^(feat|fix|refactor|docs|chore|perf|test|ci|build|style)"
    r"(?:\(([^)]*)\))?(!)?:\s*(.+?)(?:\s*\(#(\d+)\))?$",
    re.IGNORECASE,
)

# Layer B anti-suicide detection patterns.
ZIMA_SERVICE_CGROUP_RE = re.compile(r"zima-[A-Za-z0-9_.-]+\.service\b")
ZIMA_RUNTIME_ENV_VARS: frozenset[str] = frozenset(
    {
        "ZIMA_THREAD_KEY",
        "ZIMA_TRIGGER_EVENT_ID",
        "ZIMA_MANDATE_ID",
        "ZIMA_TICKET_ID",
    }
)
ZIMA_RUNTIME_ANCESTOR_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bzima\.execution\.background_runner\b"),
    re.compile(r"\bzima\.daemon_runner\b"),
    re.compile(r"\bzima\s+pjob\s+run\b"),
    re.compile(r"-m\s+zima\s+pjob\s+run\b"),
    re.compile(r"\bzima\s+webhook-server\b"),
    re.compile(r"-m\s+zima\s+webhook-server\b"),
    re.compile(r"\bzima\s+serve\b"),
    re.compile(r"-m\s+zima\s+serve\b"),
)

# pgrep patterns using bracket notation to avoid self-matching shell wrappers.
INFLIGHT_PGREP_PATTERNS: tuple[str, ...] = (
    r"[z]ima\.execution\.background_runner",
    r"[z]ima pjob run",
)


def _log(msg: str) -> None:
    """Write diagnostic progress to stderr so stdout remains pure JSON."""
    print(f"[release] {msg}", file=sys.stderr, flush=True)


def output_json(data: dict[str, Any]) -> None:
    """Emit a single JSON object to stdout."""
    print(json.dumps(data, ensure_ascii=False))


def output_error(msg: str, **extra: Any) -> None:
    """Emit structured error JSON to stdout and exit with status 1."""
    payload: dict[str, Any] = {"ok": False, "error": msg}
    payload.update(extra)
    output_json(payload)
    sys.exit(1)


# =============================================================================
# Pure Logic Layer (no subprocess / network / filesystem side effects)
# =============================================================================


def read_version_from_pyproject(content: str) -> str:
    """Extract the package semantic version from pyproject.toml text."""
    match = PYPROJECT_VERSION_RE.search(content)
    if not match:
        raise ValueError("Could not find version field in pyproject.toml")
    return match.group(1)


def parse_bump(arg: str, current: str) -> str:
    """Compute the next semantic version from `auto`/`patch`/`minor`/`major` or `X.Y.Z`.

    `auto` always maps to `patch` so unattended runs never jump minor/major boundaries.
    Raises ValueError on invalid format or non-increasing target versions.
    """
    if not SEMVER_RE.match(current):
        raise ValueError(f"Invalid current version format: {current}")

    normalized = arg.strip()
    effective = "patch" if normalized == "auto" else normalized

    if effective in ("patch", "minor", "major"):
        parts = [int(x) for x in current.split(".")]
        if effective == "patch":
            parts[2] += 1
        elif effective == "minor":
            parts[1] += 1
            parts[2] = 0
        elif effective == "major":
            parts[0] += 1
            parts[1] = 0
            parts[2] = 0
        return f"{parts[0]}.{parts[1]}.{parts[2]}"

    if not SEMVER_RE.match(effective):
        raise ValueError(
            f"Invalid version or bump mode: {arg} (expected auto/patch/minor/major or X.Y.Z)"
        )

    new_parts = [int(x) for x in effective.split(".")]
    cur_parts = [int(x) for x in current.split(".")]
    if new_parts <= cur_parts:
        raise ValueError(f"Target version {effective} is not greater than current {current}")

    return effective


def classify_commit_subjects(
    subjects: Sequence[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse commit subjects into `(changelog_entries, releasable_commits)`.

    - Skips `bump version` commits, plain Merge commits, and `docs(changelog)` maintenance commits.
    - `releasable_commits` keeps only `feat`, `fix`, and `perf` for the `auto` empty-release guard.
    """
    entries: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()

    for raw in subjects:
        line = raw.strip()
        if not line:
            continue
        if "bump version" in line.lower():
            continue
        if line.startswith("Merge ") and not any(
            x in line for x in ("feat", "fix", "refactor", "docs", "chore", "perf")
        ):
            continue

        match = CONVENTIONAL_SUBJECT_RE.match(line)
        if match:
            ctype = match.group(1).lower()
            scope = (match.group(2) or "").strip()
            message = match.group(4).strip()
            pr = int(match.group(5)) if match.group(5) else None
            # Exclude changelog-only maintenance commits to prevent verify drift loops.
            if ctype == "docs" and "changelog" in scope.lower():
                continue
            entry: dict[str, Any] = {
                "type": ctype,
                "scope": scope,
                "message": message,
                "pr": pr,
            }
        else:
            pr_match = re.search(r"\(#(\d+)\)\s*$", line)
            entry = {
                "type": "other",
                "scope": "",
                "message": line,
                "pr": int(pr_match.group(1)) if pr_match else None,
            }

        key = (entry["type"], entry["scope"], entry["message"])
        if key not in seen:
            seen.add(key)
            entries.append(entry)

    releasable = [e for e in entries if e["type"] in RELEASABLE_TYPES]
    return entries, releasable


def decide_release(
    bump: str,
    entries: Sequence[dict[str, Any]],
    releasable: Sequence[dict[str, Any]],
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Empty-release guard: return `(should_release, reason)`."""
    if force:
        return True, "forced"
    normalized = bump.strip()
    if normalized == "auto":
        if releasable:
            return True, "has_releasable_commits"
        return False, "no_releasable_commits"
    if entries:
        return True, "explicit_bump_with_commits"
    return False, "no_commits_since_last_tag"


def generate_changelog(
    new_version: str,
    current_version: str,
    entries: Sequence[dict[str, Any]],
    last_tag: str = "",
    *,
    release_date: str | None = None,
) -> str:
    """Render a release CHANGELOG Markdown section with a GitHub compare link."""
    today = release_date or date.today().isoformat()

    features = [e for e in entries if e["type"] == "feat"]
    fixes = [e for e in entries if e["type"] == "fix"]
    perfs = [e for e in entries if e["type"] == "perf"]
    changes = [e for e in entries if e["type"] not in ("feat", "fix", "perf")]

    lines = [f"## [{new_version}] - {today}", ""]

    def format_entry(e: dict[str, Any]) -> str:
        scope = f"**{e['scope']}**: " if e["scope"] else ""
        pr = f" (#{e['pr']})" if e["pr"] else ""
        return f"- {scope}{e['message']}{pr}"

    if features:
        lines.append("### Features")
        lines.append("")
        lines.extend(format_entry(e) for e in features)
        lines.append("")

    if fixes:
        lines.append("### Fixes")
        lines.append("")
        lines.extend(format_entry(e) for e in fixes)
        lines.append("")

    if perfs:
        lines.append("### Performance")
        lines.append("")
        lines.extend(format_entry(e) for e in perfs)
        lines.append("")

    if changes:
        lines.append("### Changes")
        lines.append("")
        lines.extend(format_entry(e) for e in changes)
        lines.append("")

    tag_prev = last_tag.lstrip("v") if last_tag else current_version
    lines.append(
        f"[{new_version}]: https://github.com/{REPO_SLUG}/compare/v{tag_prev}...v{new_version}"
    )

    return "\n".join(lines)


def strip_unreleased_section(content: str) -> tuple[str, bool]:
    """Remove all legacy `## [Unreleased]` sections and `[Unreleased]:` links anywhere in text.

    Returns `(cleaned_content, removed)` and normalizes excess blank lines.
    """
    removed = False
    section_re = re.compile(
        r"(?ms)^##\s*\[Unreleased\][^\n]*(?:\n.*?)?(?=^##\s*\[|\Z)",
        re.IGNORECASE,
    )
    new_content, count = section_re.subn("", content)
    if count > 0:
        removed = True

    link_re = re.compile(r"(?im)^\[Unreleased\]:\s*\S+[^\n]*\n?")
    new_content, link_count = link_re.subn("", new_content)
    if link_count > 0:
        removed = True

    if removed:
        new_content = re.sub(r"\n{3,}", "\n\n", new_content)
        new_content = new_content.rstrip("\n") + "\n"

    return new_content, removed


def insert_changelog_section(content: str, new_changelog: str) -> tuple[str, bool]:
    """Strip legacy `## [Unreleased]` blocks and insert `new_changelog` before the first `## `."""
    cleaned, unreleased_removed = strip_unreleased_section(content)
    insert_pos = cleaned.find("\n## ")
    if insert_pos == -1:
        updated = cleaned.rstrip("\n") + "\n\n" + new_changelog.strip() + "\n"
    else:
        updated = (
            cleaned[: insert_pos + 1] + new_changelog.strip() + "\n\n" + cleaned[insert_pos + 1 :]
        )
    updated = re.sub(r"\n{3,}", "\n\n", updated).rstrip("\n") + "\n"
    return updated, unreleased_removed


def extract_release_section(changelog_text: str, version: str | None = None) -> str | None:
    """Extract the CHANGELOG section for `version` (or the top semver section, skipping Unreleased).

    Strips bottom reference links (`[X.Y.Z]: https://...`) so the output is ready for GitHub Release.
    """
    if version is not None:
        escaped = re.escape(version)
        heading_re = re.compile(rf"^##\s*\[{escaped}\][^\n]*$", re.MULTILINE)
    else:
        heading_re = re.compile(r"^##\s*\[\d+\.\d+\.\d+\][^\n]*$", re.MULTILINE)

    match = heading_re.search(changelog_text)
    if not match:
        return None

    rest = changelog_text[match.start() :]
    next_heading = re.search(r"^##\s*\[", rest[1:], re.MULTILINE)
    section = rest if next_heading is None else rest[: next_heading.start() + 1]
    section = re.sub(r"^\[[^\]]+\]:\s*\S+[^\n]*$", "", section, flags=re.MULTILINE)
    return section.strip()


def extract_top_section_prs(changelog_text: str, version: str | None = None) -> set[int]:
    """Return all `(#NNN)` PR numbers referenced in the top (or specified) CHANGELOG section."""
    section = extract_release_section(changelog_text, version=version)
    if section is None and version is None:
        m = re.search(
            r"^##\s*\[(?!Unreleased\])[^\]]+\][^\n]*\n(.*?)(?=^##\s*\[|\Z)",
            changelog_text,
            re.MULTILINE | re.DOTALL | re.IGNORECASE,
        )
        section = m.group(1) if m else changelog_text
    if section is None:
        return set()
    return {int(x) for x in re.findall(r"\(#(\d+)\)", section)}


def summarize_entries(entries: Sequence[dict[str, Any]]) -> str:
    """Return a concise count summary such as `2 features, 1 fix`."""
    counts: dict[str, int] = {}
    for e in entries:
        t = e["type"]
        if t == "feat":
            counts["feature"] = counts.get("feature", 0) + 1
        elif t == "fix":
            counts["fix"] = counts.get("fix", 0) + 1
        else:
            counts["change"] = counts.get("change", 0) + 1

    parts = []
    plural = {"feature": "features", "fix": "fixes", "change": "changes"}
    for label in ("feature", "fix", "change"):
        if label in counts:
            name = plural[label] if counts[label] > 1 else label
            parts.append(f"{counts[label]} {name}")
    return ", ".join(parts) if parts else "0 changes"


def _parse_single_version_diff(patch: Any) -> tuple[tuple[str, str] | None, str]:
    """Validate that a unified diff patch modifies exactly one semver `version = "X.Y.Z"` line.

    Returns `((old_ver, new_ver), "ok")` or `(None, reason_code)`.
    """
    if not isinstance(patch, str) or not patch.strip():
        return None, "missing_patch"
    added = [
        line[1:]
        for line in patch.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    removed = [
        line[1:]
        for line in patch.splitlines()
        if line.startswith("-") and not line.startswith("---")
    ]
    if len(added) != 1 or len(removed) != 1:
        return None, "unexpected_version_diff_count"
    old_m = VERSION_LINE_RE.match(removed[0])
    new_m = VERSION_LINE_RE.match(added[0])
    if not old_m or not new_m:
        return None, "non_version_change"
    return (old_m.group(1), new_m.group(1)), "ok"


def is_release_only_pr_files(files: Sequence[dict[str, Any]]) -> tuple[bool, str]:
    """Verify whether a PR file list qualifies for the release-only CI fast track.

    Security invariants (mirrored identically in `.github/workflows/integration-test.yml`):
    1. Non-empty file list; every path must be in `ALLOWED_RELEASE_FILES`.
    2. Every file must have `status == "modified"` with no `previous_filename` (blocks renames).
    3. `pyproject.toml` must be present and its patch must change exactly one semver `version` line.
    4. If `uv.lock` is modified, its patch must change exactly one semver `version` line
       matching `pyproject.toml`'s `(old_ver, new_ver)` immediately after `name = "zima-blue-cli"`.
    """
    if not files:
        return False, "empty_pr_files"

    by_name: dict[str, dict[str, Any]] = {}
    for item in files:
        filename = str(item.get("filename", ""))
        status = str(item.get("status", ""))
        if filename not in ALLOWED_RELEASE_FILES:
            return False, "disallowed_file"
        if status != "modified" or item.get("previous_filename"):
            return False, "disallowed_status"
        by_name[filename] = item

    if "pyproject.toml" not in by_name:
        return False, "missing_pyproject"

    py_pair, py_reason = _parse_single_version_diff(by_name["pyproject.toml"].get("patch"))
    if py_pair is None:
        return False, py_reason

    if "uv.lock" in by_name:
        lock_patch = by_name["uv.lock"].get("patch")
        lock_pair, lock_reason = _parse_single_version_diff(lock_patch)
        if lock_pair is None:
            return False, lock_reason
        if lock_pair != py_pair:
            return False, "lock_version_mismatch"
        patch_lines = str(lock_patch).splitlines()
        removed_idx = next(
            (
                i
                for i, ln in enumerate(patch_lines)
                if ln.startswith("-") and not ln.startswith("---")
            ),
            -1,
        )
        if (
            removed_idx <= 0
            or not patch_lines[removed_idx - 1].startswith(" ")
            or patch_lines[removed_idx - 1][1:].strip() != f'name = "{PACKAGE_NAME}"'
        ):
            return False, "lock_non_package_change"

    return True, "release_only_verified"


def evaluate_pr_checks(
    checks: Sequence[dict[str, Any]],
    required_name: str = "quality-gate",
) -> tuple[str, str]:
    """Evaluate GitHub PR `statusCheckRollup` entries into `(state, detail)`.

    Returns `state` in `{"pending", "passed", "failed"}`. Required checks ending in
    `SKIPPED`/`NEUTRAL` fail closed as `"failed"`.
    """
    if not checks:
        return "pending", "waiting_for_checks"

    required_state: str | None = None
    has_pending = False

    for item in checks:
        name = str(item.get("name") or item.get("context") or "")
        bucket = str(item.get("bucket") or "").lower()
        status = str(item.get("status") or item.get("state") or "").upper()
        conclusion = str(item.get("conclusion") or "").upper()

        if bucket in ("fail", "cancel") or conclusion in (
            "FAILURE",
            "CANCELLED",
            "TIMED_OUT",
            "STARTUP_FAILURE",
            "ACTION_REQUIRED",
        ):
            return "failed", f"check_failed:{name}"

        if status in ("FAILURE", "ERROR"):
            return "failed", f"check_failed:{name}"

        is_completed = bucket in ("pass", "skipping") or status in ("COMPLETED", "SUCCESS")
        is_passed = bucket == "pass" or conclusion == "SUCCESS" or status == "SUCCESS"

        if not is_completed:
            has_pending = True

        if name == required_name:
            if not is_completed:
                required_state = "pending"
            elif is_passed:
                required_state = "passed"
            else:
                return (
                    "failed",
                    f"required_check_not_passed:{name}:{conclusion or bucket or status}",
                )

    if required_state is None:
        return "pending", f"waiting_for:{required_name}"
    if required_state == "pending" or has_pending:
        return "pending", f"waiting:{required_name}"
    return "passed", f"passed:{required_name}"


# =============================================================================
# Layer B Pure Guard / Command / Health Helpers
# =============================================================================


def detect_self_upgrade_hazard(
    env: Mapping[str, str],
    cgroup_text: str,
    ancestor_cmdlines: Sequence[str],
) -> str | None:
    """Detect whether `upgrade-local` is running inside a Zima service or PJob context.

    Returns a non-empty reason string when execution must be refused (anti-suicide),
    or `None` when running safely from an external operator shell.
    """
    cgroup_match = ZIMA_SERVICE_CGROUP_RE.search(cgroup_text or "")
    if cgroup_match:
        return f"running_inside_systemd_service:{cgroup_match.group(0)}"

    for key in sorted(ZIMA_RUNTIME_ENV_VARS):
        if (env.get(key) or "").strip():
            return f"zima_runtime_env_present:{key}"

    for cmdline in ancestor_cmdlines:
        normalized = " ".join(cmdline.split())
        if not normalized:
            continue
        for pat in ZIMA_RUNTIME_ANCESTOR_PATTERNS:
            if pat.search(normalized):
                return f"zima_runtime_ancestor:{pat.pattern}"

    return None


def format_package_spec(extras: Sequence[str] | None = None, version: str | None = None) -> str:
    """Build a validated PyPI package requirement spec such as `zima-blue-cli[tui]`."""
    cleaned_extras: list[str] = []
    for raw in extras or ():
        for part in raw.split(","):
            item = part.strip()
            if not item:
                continue
            if not EXTRA_NAME_RE.match(item):
                raise ValueError(f"Invalid extra name: {item!r}")
            if item not in cleaned_extras:
                cleaned_extras.append(item)

    spec = PACKAGE_NAME
    if cleaned_extras:
        spec = f"{spec}[{','.join(cleaned_extras)}]"
    if version is not None:
        if not SEMVER_RE.match(version):
            raise ValueError(f"Invalid pinned version: {version!r}")
        spec = f"{spec}=={version}"
    return spec


def build_upgrade_install_command(
    *,
    extras: Sequence[str] | None = None,
    uv_bin: str = "uv",
    index_url: str = PYPI_SIMPLE_INDEX,
) -> list[str]:
    """Construct the cache-bypassing `uv tool install --upgrade` command."""
    spec = format_package_spec(extras=extras, version=None)
    return [
        uv_bin,
        "tool",
        "install",
        "--upgrade",
        "--default-index",
        index_url,
        "--no-cache",
        spec,
    ]


def build_rollback_command(
    old_version: str | None,
    *,
    extras: Sequence[str] | None = None,
    service: str = "zima-webhook.service",
) -> str:
    """Build a copy-pasteable manual rollback command (never executed automatically)."""
    target_ver = old_version if (old_version and SEMVER_RE.match(old_version)) else "<old_version>"
    if target_ver == "<old_version>":
        spec = (
            f"{PACKAGE_NAME}[{','.join(extras)}]==<old_version>"
            if extras
            else f"{PACKAGE_NAME}==<old_version>"
        )
    else:
        spec = format_package_spec(extras=extras, version=target_ver)
    return f'uv tool install --force "{spec}" && systemctl --user restart {service}'


def parse_zima_version_output(stdout: str) -> str | None:
    """Extract semver from `zima --version` output (e.g. `zima 0.12.0`)."""
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", stdout or "")
    return match.group(1) if match else None


def parse_health_payload(
    raw_json: str, expected_version: str | None = None
) -> tuple[bool, str, dict[str, Any]]:
    """Validate `/health` JSON response and optional target version match."""
    try:
        data = json.loads(raw_json)
    except (json.JSONDecodeError, TypeError) as exc:
        return False, f"invalid_health_json:{exc}", {}

    if not isinstance(data, dict):
        return False, "health_payload_not_object", {}

    status = str(data.get("status", "")).lower()
    if status != "ok":
        return False, f"unhealthy_status:{status or 'missing'}", data

    reported_ver = str(data.get("version") or "").strip()
    if expected_version and reported_ver != expected_version:
        return False, f"version_mismatch:expected={expected_version},got={reported_ver}", data

    return True, "ok", data


# =============================================================================
# Git / Filesystem / Verify / PyPI Side-Effect Layer
# =============================================================================


def _run_cmd(
    cmd: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run an external subprocess with UTF-8 output decoding."""
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Invoke git with UTF-8 paths and commit subjects preserved."""
    return _run_cmd(
        ["git", "-c", "core.quotepath=false", "-c", "i18n.logoutputencoding=utf-8", *args],
        cwd=cwd,
    )


def _gh(args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    """Invoke the GitHub CLI."""
    return _run_cmd(["gh", *args], cwd=cwd)


def _repo_has_v_tag(root: Path) -> bool:
    """Return True if the repository contains at least one `v*` tag."""
    out = _git(["tag", "--list", "v*"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git tag --list failed: {out.stderr.strip()}")
    return bool(out.stdout.strip())


def get_last_tag(root: Path = PROJECT_ROOT, ref: str = "HEAD") -> str:
    """Return the latest reachable `v*` tag from `ref`, or empty string on initial release."""
    out = _git(["describe", "--tags", "--abbrev=0", "--match", "v*", ref], root)
    if out.returncode != 0:
        if not _repo_has_v_tag(root):
            return ""
        raise RuntimeError(f"git describe failed (ref={ref}): {out.stderr.strip()}")
    return out.stdout.strip()


def is_ancestor(ancestor_ref: str, descendant_ref: str, root: Path = PROJECT_ROOT) -> bool:
    """Return True if `ancestor_ref` is an ancestor of `descendant_ref` (anti-orphan-tag)."""
    out = _git(["merge-base", "--is-ancestor", ancestor_ref, descendant_ref], root)
    return out.returncode == 0


def git_show_text(ref: str, rel_path: str, root: Path = PROJECT_ROOT) -> str:
    """Read a tracked file directly from a git ref without relying on working tree state."""
    out = _git(["show", f"{ref}:{rel_path}"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git show {ref}:{rel_path} failed: {out.stderr.strip()}")
    return out.stdout


def git_log_subjects(range_spec: str, root: Path = PROJECT_ROOT) -> list[str]:
    """Return non-empty commit subject lines in `range_spec`."""
    out = _git(["log", range_spec, "--format=%s"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git log failed ({range_spec}): {out.stderr.strip()}")
    return [line.strip() for line in out.stdout.splitlines() if line.strip()]


def functional_commits_since_last_tag(root: Path, ref: str = "HEAD") -> list[str]:
    """Return functional commit subjects between the last `v*` tag and `ref`.

    Includes `feat`/`fix`/`refactor`/`docs`/`perf` (including breaking `!`), excluding
    merge commits, `bump version` commits, and `docs(changelog)` maintenance commits.
    """
    out = _git(["describe", "--tags", "--abbrev=0", "--match", "v*", ref], root)
    if out.returncode != 0:
        if not _repo_has_v_tag(root):
            return []
        raise RuntimeError(f"git describe failed: {out.stderr.strip()}")
    tag = out.stdout.strip()
    out = _git(["log", f"{tag}..{ref}", "--format=%s"], root)
    if out.returncode != 0:
        raise RuntimeError(f"git log failed ({tag}..{ref}): {out.stderr.strip()}")

    result: list[str] = []
    for line in out.stdout.splitlines():
        s = line.strip()
        if not s or "bump version" in s.lower():
            continue
        if s.startswith("Merge "):
            continue
        m = re.match(r"^(\w+)(?:\(([^)]*)\))?!?:", s)
        if not m:
            continue
        ctype = m.group(1).lower()
        scope = (m.group(2) or "").lower()
        if ctype not in FUNCTIONAL_TYPES:
            continue
        if ctype == "docs" and "changelog" in scope:
            continue
        result.append(s)
    return result


def changelog_top_prs(
    root: Path, *, ref: str | None = None, version: str | None = None
) -> set[int]:
    """Return PR numbers listed in the top CHANGELOG section from working tree or `ref`."""
    if ref is not None:
        text = git_show_text(ref, "CHANGELOG.md", root)
    else:
        cl = root / "CHANGELOG.md"
        if not cl.exists():
            return set()
        text = cl.read_text(encoding="utf-8")
    return extract_top_section_prs(text, version=version)


def verify(
    root: Path | None = None,
    *,
    ref: str | None = None,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Fail-closed check ensuring all functional PRs since last tag appear in CHANGELOG top section.

    When `expected_version` is given, also verifies `pyproject.toml` version and `## [expected_version]`
    heading consistency.
    """
    target_root = Path(root) if root else PROJECT_ROOT
    git_ref = ref or "HEAD"
    try:
        func_prs: set[int] = set()
        for subject in functional_commits_since_last_tag(target_root, ref=git_ref):
            m = re.search(r"\(#(\d+)\)\s*$", subject)
            if m:
                func_prs.add(int(m.group(1)))

        cl_prs = changelog_top_prs(target_root, ref=ref, version=expected_version)

        if expected_version is not None:
            if ref is not None:
                pyproject_text = git_show_text(ref, "pyproject.toml", target_root)
                changelog_text = git_show_text(ref, "CHANGELOG.md", target_root)
            else:
                pyproject_text = (target_root / "pyproject.toml").read_text(encoding="utf-8")
                changelog_text = (target_root / "CHANGELOG.md").read_text(encoding="utf-8")

            py_ver = read_version_from_pyproject(pyproject_text)
            if py_ver != expected_version:
                raise ValueError(
                    f"Version mismatch: expected={expected_version}, pyproject={py_ver}"
                )
            if extract_release_section(changelog_text, version=expected_version) is None:
                raise ValueError(f"CHANGELOG.md missing section ## [{expected_version}]")
    except (RuntimeError, OSError, UnicodeDecodeError, ValueError) as exc:
        return {
            "ok": False,
            "error": f"verify failed: {exc}",
            "missing": [],
            "extra": [],
            "functional_commits": 0,
        }

    missing = sorted(func_prs - cl_prs)
    extra = sorted(cl_prs - func_prs)
    return {
        "ok": not missing,
        "missing": missing,
        "extra": extra,
        "functional_commits": len(func_prs),
    }


def read_version_at_ref(root: Path, ref: str | None = None) -> str:
    """Read package version from `pyproject.toml` in working tree or git `ref`."""
    if ref is not None:
        toml_text = git_show_text(ref, "pyproject.toml", root)
    else:
        toml_path = root / "pyproject.toml"
        if not toml_path.exists():
            raise FileNotFoundError(f"Not found: {toml_path}")
        toml_text = toml_path.read_text(encoding="utf-8")
    return read_version_from_pyproject(toml_text)


def update_release_files(root: Path, new_version: str, new_changelog: str) -> bool:
    """Update `pyproject.toml`, `uv.lock`, and `CHANGELOG.md` in `root`.

    Rolls back `pyproject.toml` atomically if `uv lock` fails. Returns whether any
    legacy `## [Unreleased]` blocks were removed from `CHANGELOG.md`.
    """
    pyproject_path = root / "pyproject.toml"
    changelog_path = root / "CHANGELOG.md"

    if not pyproject_path.exists():
        raise FileNotFoundError(f"Not found: {pyproject_path}")

    toml_backup = pyproject_path.read_text(encoding="utf-8")
    new_toml, toml_count = PYPROJECT_VERSION_RE.subn(
        f'version = "{new_version}"', toml_backup, count=1
    )
    if toml_count != 1:
        raise ValueError("Failed to replace version field in pyproject.toml")

    pyproject_path.write_text(new_toml, encoding="utf-8")

    lock_res = _run_cmd(["uv", "lock"], cwd=root)
    if lock_res.returncode != 0:
        pyproject_path.write_text(toml_backup, encoding="utf-8")
        raise RuntimeError(
            f"uv lock failed (rolled back pyproject.toml): {lock_res.stderr.strip()}"
        )

    old_changelog = (
        changelog_path.read_text(encoding="utf-8") if changelog_path.exists() else "# Changelog\n\n"
    )
    updated_changelog, unreleased_removed = insert_changelog_section(old_changelog, new_changelog)
    changelog_path.write_text(updated_changelog, encoding="utf-8")
    return unreleased_removed


def _fetch_url_text(url: str, *, timeout: float = 15.0, bypass_proxy: bool = False) -> str:
    """Fetch a URL as UTF-8 text using urllib (optionally bypassing HTTP proxies)."""
    req = urllib.request.Request(
        url, headers={"Accept": "application/json", "User-Agent": "zima-release"}
    )
    if bypass_proxy:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", errors="replace")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def _wait_for_pypi_version(
    expected_version: str,
    *,
    timeout: int = 300,
    poll_interval: int = 15,
    fetcher: Callable[[str], str] | None = None,
) -> dict[str, Any]:
    """Poll the official PyPI JSON API until `expected_version` is live with release artifacts."""
    fetch = fetcher or (lambda u: _fetch_url_text(u, timeout=15.0, bypass_proxy=False))
    deadline = time.monotonic() + timeout
    last_version = ""
    last_error = ""

    while True:
        try:
            raw = fetch(PYPI_JSON_URL)
            data = json.loads(raw)
            info_ver = str((data.get("info") or {}).get("version") or "").strip()
            releases = data.get("releases") or {}
            artifacts = releases.get(expected_version) or []
            last_version = info_ver
            if info_ver == expected_version and len(artifacts) > 0:
                _log(f"PyPI confirmed {PACKAGE_NAME}=={expected_version} ({len(artifacts)} files)")
                return {
                    "status": "published",
                    "version": info_ver,
                    "artifacts": len(artifacts),
                    "url": PYPI_JSON_URL,
                }
            _log(
                f"Waiting for PyPI {expected_version} (current info.version={info_ver or '-'}, "
                f"artifacts={len(artifacts)})..."
            )
        except Exception as exc:  # noqa: BLE001 - network errors are retried until deadline
            last_error = str(exc)
            _log(f"PyPI poll error (will retry): {last_error}")

        if time.monotonic() >= deadline:
            break
        time.sleep(poll_interval)

    return {
        "status": "timeout",
        "expected_version": expected_version,
        "last_seen_version": last_version,
        "last_error": last_error,
        "url": PYPI_JSON_URL,
    }


# =============================================================================
# Layer A Subcommands: check / run
# =============================================================================


def check_release_plan(
    *,
    bump: str = "auto",
    root: Path = PROJECT_ROOT,
    ref: str | None = None,
    fetch: bool = False,
    remote: str = "origin",
    base_branch: str = "main",
    force: bool = False,
) -> dict[str, Any]:
    """Read-only evaluation of release readiness, version bump, and CHANGELOG preview."""
    if fetch:
        _log(f"Fetching {remote}/{base_branch} and tags...")
        fetch_res = _git(["fetch", remote, base_branch, "--tags", "--prune"], root)
        if fetch_res.returncode != 0:
            raise RuntimeError(f"git fetch failed: {fetch_res.stderr.strip()}")

    target_ref = ref or f"{remote}/{base_branch}"
    if ref is None and _git(["rev-parse", "--verify", "--quiet", target_ref], root).returncode != 0:
        target_ref = "HEAD"

    current_version = read_version_at_ref(root, ref=target_ref)
    last_tag = get_last_tag(root, ref=target_ref)
    last_tag_reachable = True
    if last_tag:
        last_tag_reachable = is_ancestor(last_tag, target_ref, root)
        if not last_tag_reachable:
            raise RuntimeError(
                f"Latest tag {last_tag} is not an ancestor of {target_ref} (orphan tag); "
                "repair tag ancestry before releasing"
            )

    range_spec = f"{last_tag}..{target_ref}" if last_tag else target_ref
    subjects = git_log_subjects(range_spec, root)
    entries, releasable = classify_commit_subjects(subjects)
    should_release, reason = decide_release(bump, entries, releasable, force=force)
    new_version = parse_bump(bump, current_version)
    changelog_preview = generate_changelog(new_version, current_version, entries, last_tag)

    return {
        "ok": True,
        "status": "ready" if should_release else "skipped",
        "should_release": should_release,
        "reason": reason,
        "bump": bump,
        "ref": target_ref,
        "current_version": current_version,
        "new_version": new_version,
        "last_tag": last_tag,
        "last_tag_reachable": last_tag_reachable,
        "total_commits": len(subjects),
        "releasable_count": len(releasable),
        "releasable_commits": releasable,
        "changelog_entries": entries,
        "changelog_summary": summarize_entries(entries),
        "changelog_preview": changelog_preview,
        "files_modified": list(RELEASE_MODIFIED_FILES),
    }


def _check_gh_preflight(root: Path, new_version: str, branch_name: str, remote: str) -> None:
    """Verify gh auth, absence of open bump PRs, and absence of conflicting tags/branches."""
    auth_res = _gh(["auth", "status"], root)
    if auth_res.returncode != 0:
        raise RuntimeError(f"gh auth check failed: {auth_res.stderr.strip()}")

    pr_res = _gh(
        ["pr", "list", "--state", "open", "--limit", "50", "--json", "number,headRefName,url"],
        root,
    )
    if pr_res.returncode != 0:
        raise RuntimeError(f"Failed to list open PRs: {pr_res.stderr.strip()}")
    open_prs = json.loads(pr_res.stdout or "[]")
    bump_prs = [
        p for p in open_prs if str(p.get("headRefName", "")).startswith("chore/bump-version-")
    ]
    if bump_prs:
        summary = ", ".join(f"#{p['number']}({p['headRefName']})" for p in bump_prs)
        raise RuntimeError(f"Open release bump PR already exists: {summary}")

    tag_name = f"v{new_version}"
    if _git(["rev-parse", "--verify", "--quiet", f"refs/tags/{tag_name}"], root).returncode == 0:
        raise RuntimeError(f"Local tag already exists: {tag_name}")

    ls_tag = _git(["ls-remote", "--tags", remote, f"refs/tags/{tag_name}"], root)
    if ls_tag.returncode != 0:
        raise RuntimeError(f"Failed to inspect remote tags: {ls_tag.stderr.strip()}")
    if ls_tag.stdout.strip():
        raise RuntimeError(f"Remote {remote} already has tag {tag_name}")

    ls_branch = _git(["ls-remote", "--heads", remote, branch_name], root)
    if ls_branch.returncode != 0:
        raise RuntimeError(f"Failed to inspect remote branches: {ls_branch.stderr.strip()}")
    if ls_branch.stdout.strip():
        raise RuntimeError(f"Remote {remote} already has branch {branch_name}")


def _run_local_release_checks(wt: Path) -> None:
    """Validate package build in the isolated release worktree without touching main."""
    with tempfile.TemporaryDirectory(prefix="zima-release-build-") as dist_dir:
        _log("Local check [uv build]...")
        build_res = _run_cmd(["uv", "build", "--out-dir", dist_dir], cwd=wt)
        if build_res.returncode != 0:
            detail = (build_res.stderr or build_res.stdout).strip()
            raise RuntimeError(f"uv build check failed:\n{detail}")


def _wait_for_pr_checks(
    root: Path,
    pr_number: int,
    *,
    timeout: int = 600,
    poll_interval: int = 10,
) -> dict[str, Any]:
    """Poll GitHub PR checks until `quality-gate` and all active checks converge."""
    deadline = time.monotonic() + timeout
    last_detail = "init"
    while time.monotonic() < deadline:
        res = _gh(["pr", "view", str(pr_number), "--json", "statusCheckRollup,state"], root)
        if res.returncode != 0:
            raise RuntimeError(f"Failed to read PR #{pr_number} checks: {res.stderr.strip()}")
        data = json.loads(res.stdout or "{}")
        if data.get("state") != "OPEN":
            raise RuntimeError(f"PR #{pr_number} unexpectedly transitioned to {data.get('state')}")

        rollup = data.get("statusCheckRollup") or []
        state, detail = evaluate_pr_checks(rollup, required_name="quality-gate")
        if detail != last_detail:
            _log(f"PR #{pr_number} checks: {state} ({detail})")
            last_detail = detail

        if state == "passed":
            return {"state": state, "detail": detail, "checks_count": len(rollup)}
        if state == "failed":
            raise RuntimeError(f"PR #{pr_number} CI check failed: {detail}")

        time.sleep(poll_interval)

    raise RuntimeError(f"Timed out waiting for PR #{pr_number} CI (>{timeout}s): {last_detail}")


def _wait_for_publish_workflow(
    root: Path,
    tag_name: str,
    created_after_iso: str,
    *,
    timeout: int = 300,
    poll_interval: int = 10,
) -> dict[str, Any]:
    """Poll `.github/workflows/publish.yml` until the release publish run completes."""
    deadline = time.monotonic() + timeout
    run_id: int | None = None
    run_url: str | None = None

    while time.monotonic() < deadline:
        res = _gh(
            [
                "run",
                "list",
                "--workflow",
                "publish.yml",
                "--limit",
                "10",
                "--json",
                "databaseId,headBranch,status,conclusion,url,event,createdAt",
            ],
            root,
        )
        if res.returncode == 0:
            runs = json.loads(res.stdout or "[]")
            matched = None
            for r in runs:
                if run_id is not None and r.get("databaseId") == run_id:
                    matched = r
                    break
            if matched is None:
                for r in runs:
                    if r.get("event") == "release" and r.get("headBranch") == tag_name:
                        matched = r
                        break
            if matched is None:
                for r in runs:
                    if (
                        r.get("event") == "release"
                        and str(r.get("createdAt", "")) >= created_after_iso
                    ):
                        matched = r
                        break
            if matched:
                run_id = matched.get("databaseId")
                run_url = matched.get("url")
                status = str(matched.get("status", "")).lower()
                conclusion = str(matched.get("conclusion", "")).lower()
                _log(f"publish.yml run {run_id}: status={status} conclusion={conclusion or '-'}")
                if status == "completed":
                    if conclusion == "success":
                        return {
                            "status": "success",
                            "run_id": run_id,
                            "url": run_url,
                        }
                    raise RuntimeError(f"publish.yml failed (conclusion={conclusion}): {run_url}")
        time.sleep(poll_interval)

    return {
        "status": "timeout",
        "run_id": run_id,
        "url": run_url,
    }


def run_release(
    *,
    bump: str = "auto",
    dry_run: bool = False,
    force: bool = False,
    ci_timeout: int = 600,
    poll_interval: int = 10,
    wait_publish: bool = True,
    publish_timeout: int = 300,
    pypi_timeout: int = 300,
    root: Path = PROJECT_ROOT,
    remote: str = "origin",
    base_branch: str = "main",
) -> dict[str, Any]:
    """Execute end-to-end deterministic Layer A release to PyPI in an isolated worktree."""
    plan = check_release_plan(
        bump=bump,
        root=root,
        ref=f"{remote}/{base_branch}",
        fetch=True,
        remote=remote,
        base_branch=base_branch,
        force=force,
    )
    if not plan["should_release"]:
        _log(f"Skipping release: {plan['reason']} (last_tag={plan['last_tag']})")
        return plan

    new_version = plan["new_version"]
    current_version = plan["current_version"]
    branch_name = f"chore/bump-version-{new_version}"
    tag_name = f"v{new_version}"

    if dry_run:
        plan["status"] = "dry_run"
        plan["branch_name"] = branch_name
        plan["tag_name"] = tag_name
        plan["steps_planned"] = [
            f"create isolated worktree on {branch_name} from {remote}/{base_branch}",
            "update pyproject.toml, uv.lock, CHANGELOG.md (strip legacy Unreleased sections)",
            "verify strict 3-file diff and run uv build in isolated temp dir",
            f"push {branch_name} and open PR against {base_branch}",
            "wait for fast CI (detect-release-only + lint + quality-gate) and squash merge",
            f"fetch {remote}/{base_branch} and run fail-closed verify at mergeCommit SHA",
            f"gh release create {tag_name} --target <merge_sha>",
            "wait for publish.yml success and PyPI JSON API visibility (never touches local services)",
        ]
        return plan

    _check_gh_preflight(root, new_version, branch_name, remote)

    tmp_parent = Path(tempfile.mkdtemp(prefix=f"zima-release-{new_version}-"))
    wt_dir = tmp_parent / "wt"
    worktree_created = False
    local_branch_created = False

    try:
        _log(f"Creating isolated worktree: {wt_dir} ({branch_name})")
        wt_res = _git(
            ["worktree", "add", "-b", branch_name, str(wt_dir), f"{remote}/{base_branch}"],
            root,
        )
        if wt_res.returncode != 0:
            raise RuntimeError(f"Failed to create isolated worktree: {wt_res.stderr.strip()}")
        worktree_created = True
        local_branch_created = True

        unreleased_removed = update_release_files(wt_dir, new_version, plan["changelog_preview"])

        st_res = _git(["status", "--porcelain", "-uall"], wt_dir)
        if st_res.returncode != 0:
            raise RuntimeError(f"git status failed: {st_res.stderr.strip()}")
        changed_paths = {line[3:].strip() for line in st_res.stdout.splitlines() if len(line) >= 4}
        unexpected = changed_paths - ALLOWED_RELEASE_FILES
        if unexpected:
            raise RuntimeError(f"Unexpected file modifications in worktree: {sorted(unexpected)}")
        missing_expected = set(RELEASE_MODIFIED_FILES) - changed_paths
        if missing_expected:
            raise RuntimeError(f"Missing expected release file edits: {sorted(missing_expected)}")

        _run_local_release_checks(wt_dir)

        add_res = _git(["add", *RELEASE_MODIFIED_FILES], wt_dir)
        if add_res.returncode != 0:
            raise RuntimeError(f"git add failed: {add_res.stderr.strip()}")

        commit_msg = f"chore: bump version to {new_version}"
        commit_res = _git(["commit", "-m", commit_msg], wt_dir)
        if commit_res.returncode != 0:
            raise RuntimeError(
                f"git commit failed: {(commit_res.stderr or commit_res.stdout).strip()}"
            )

        _log(f"Pushing branch {branch_name} to {remote}...")
        push_res = _git(["push", "-u", remote, branch_name], wt_dir)
        if push_res.returncode != 0:
            raise RuntimeError(f"git push failed: {push_res.stderr.strip()}")

        pr_body = (
            f"## Summary\n\n"
            f"Bump version from `{current_version}` to `{new_version}`.\n\n"
            f"{plan['changelog_preview']}\n\n"
            f"Automated by `scripts/release.py` (#364).\n"
        )
        _log("Opening release PR...")
        pr_res = _gh(
            [
                "pr",
                "create",
                "--base",
                base_branch,
                "--head",
                branch_name,
                "--title",
                commit_msg,
                "--body",
                pr_body,
            ],
            wt_dir,
        )
        if pr_res.returncode != 0:
            raise RuntimeError(f"gh pr create failed: {pr_res.stderr.strip()}")
        pr_url = pr_res.stdout.strip().splitlines()[-1].strip()
        pr_num_match = re.search(r"/pull/(\d+)$", pr_url)
        if not pr_num_match:
            raise RuntimeError(f"Could not parse PR number from URL: {pr_url}")
        pr_number = int(pr_num_match.group(1))
        _log(f"Opened PR #{pr_number}: {pr_url}")
    finally:
        if worktree_created:
            rm_res = _git(["worktree", "remove", "--force", str(wt_dir)], root)
            if rm_res.returncode != 0:
                shutil.rmtree(wt_dir, ignore_errors=True)
                _git(["worktree", "prune"], root)
        if local_branch_created:
            _git(["branch", "-D", branch_name], root)
        shutil.rmtree(tmp_parent, ignore_errors=True)

    ci_summary = _wait_for_pr_checks(
        root, pr_number, timeout=ci_timeout, poll_interval=poll_interval
    )

    _log(f"CI passed; squash-merging PR #{pr_number}...")
    merge_res = _gh(["pr", "merge", str(pr_number), "--squash", "--delete-branch"], root)
    if merge_res.returncode != 0:
        raise RuntimeError(f"gh pr merge #{pr_number} failed: {merge_res.stderr.strip()}")

    view_res = _gh(["pr", "view", str(pr_number), "--json", "state,mergeCommit"], root)
    if view_res.returncode != 0:
        raise RuntimeError(f"Failed to read PR #{pr_number} mergeCommit: {view_res.stderr.strip()}")
    view_data = json.loads(view_res.stdout or "{}")
    merge_commit = view_data.get("mergeCommit") or {}
    merge_sha = str(merge_commit.get("oid") or "").strip()
    if not merge_sha:
        raise RuntimeError(f"PR #{pr_number} missing mergeCommit SHA; refusing to create Release")

    _log(f"Fetching {remote}/{base_branch} and verifying mergeCommit {merge_sha[:8]}...")
    ancestor_ok = False
    for attempt in range(3):
        post_fetch = _git(["fetch", remote, base_branch, "--tags"], root)
        if post_fetch.returncode != 0:
            raise RuntimeError(f"Post-merge git fetch failed: {post_fetch.stderr.strip()}")
        if is_ancestor(merge_sha, f"{remote}/{base_branch}", root):
            ancestor_ok = True
            break
        if attempt < 2:
            time.sleep(2)

    if not ancestor_ok:
        raise RuntimeError(
            f"Merge commit {merge_sha} is not an ancestor of {remote}/{base_branch}; "
            "refusing to create an orphan tag"
        )

    verify_res = verify(root, ref=merge_sha, expected_version=new_version)
    if not verify_res["ok"]:
        raise RuntimeError(
            f"Post-merge verify failed (possible concurrent PR race): "
            f"{json.dumps(verify_res, ensure_ascii=False)}. "
            f"Submit a docs(changelog) PR covering missing entries before creating {tag_name}."
        )

    merged_changelog = git_show_text(merge_sha, "CHANGELOG.md", root)
    release_notes = extract_release_section(merged_changelog, version=new_version)
    if not release_notes:
        raise RuntimeError(f"Could not extract ## [{new_version}] from {merge_sha}:CHANGELOG.md")

    release_started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", suffix=".md", delete=False
    ) as notes_fh:
        notes_fh.write(release_notes + "\n")
        notes_path = Path(notes_fh.name)

    try:
        _log(f"Creating GitHub Release {tag_name} pinned to --target {merge_sha[:8]}...")
        rel_res = _gh(
            [
                "release",
                "create",
                tag_name,
                "--target",
                merge_sha,
                "--title",
                tag_name,
                "--notes-file",
                str(notes_path),
            ],
            root,
        )
        if rel_res.returncode != 0:
            raise RuntimeError(f"gh release create {tag_name} failed: {rel_res.stderr.strip()}")
        release_url = rel_res.stdout.strip().splitlines()[-1].strip()
    finally:
        notes_path.unlink(missing_ok=True)

    _git(["fetch", remote, "--tags"], root)
    tag_reachable = is_ancestor(tag_name, f"{remote}/{base_branch}", root)
    if not tag_reachable:
        raise RuntimeError(f"Created tag {tag_name} is not an ancestor of {remote}/{base_branch}")

    publish_summary: dict[str, Any] = {"status": "not_waited"}
    pypi_summary: dict[str, Any] = {"status": "not_waited"}
    if wait_publish:
        _log("Waiting for publish.yml to upload to PyPI...")
        publish_summary = _wait_for_publish_workflow(
            root,
            tag_name,
            release_started_iso,
            timeout=publish_timeout,
            poll_interval=poll_interval,
        )
        if publish_summary.get("status") == "success":
            _log(f"Polling PyPI JSON API for {PACKAGE_NAME}=={new_version}...")
            pypi_summary = _wait_for_pypi_version(
                new_version,
                timeout=pypi_timeout,
                poll_interval=max(poll_interval, 15),
            )

    return {
        "ok": True,
        "status": "released",
        "current_version": current_version,
        "new_version": new_version,
        "tag": tag_name,
        "tag_reachable": tag_reachable,
        "merge_sha": merge_sha,
        "pr_number": pr_number,
        "pr_url": pr_url,
        "release_url": release_url,
        "unreleased_removed": unreleased_removed,
        "ci": ci_summary,
        "verify": verify_res,
        "publish": publish_summary,
        "pypi": pypi_summary,
    }


# =============================================================================
# Layer B: Strictly Decoupled Manual Local Service Upgrade (`upgrade-local`)
# =============================================================================


def _read_self_cgroup() -> str:
    """Read `/proc/self/cgroup` on Linux; returns empty string elsewhere."""
    cg_path = Path("/proc/self/cgroup")
    try:
        return cg_path.read_text(encoding="utf-8", errors="replace") if cg_path.exists() else ""
    except OSError:
        return ""


def _read_ancestor_cmdlines(start_pid: int | None = None, max_depth: int = 32) -> list[str]:
    """Walk ancestor process command lines via Linux `/proc` (read-only)."""
    if sys.platform != "linux":
        return []

    cmdlines: list[str] = []
    pid = os.getppid() if start_pid is None else start_pid
    visited: set[int] = set()

    for _ in range(max_depth):
        if pid <= 1 or pid in visited:
            break
        visited.add(pid)
        stat_path = Path(f"/proc/{pid}/stat")
        cmd_path = Path(f"/proc/{pid}/cmdline")
        try:
            raw_cmd = cmd_path.read_bytes()
            cmd_str = " ".join(
                part.decode("utf-8", errors="replace") for part in raw_cmd.split(b"\x00") if part
            )
            if cmd_str:
                cmdlines.append(cmd_str)
            stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
            # Field 4 (ppid) follows the closing ')' of comm field 2.
            rparen = stat_text.rfind(")")
            if rparen == -1:
                break
            fields = stat_text[rparen + 2 :].split()
            if len(fields) < 2:
                break
            pid = int(fields[1])
        except (OSError, ValueError):
            break

    return cmdlines


def _default_is_pid_alive(pid: int | None) -> bool:
    """Check whether `pid` currently exists on POSIX systems (read-only, never kills on Windows)."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        # Avoid os.kill(pid, 0) on Windows where it terminates the process.
        out = _run_cmd(["tasklist", "/FI", f"PID eq {pid}", "/NH"], cwd=PROJECT_ROOT)
        return out.returncode == 0 and str(pid) in out.stdout
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _default_pgrep_pids(pattern: str) -> list[int]:
    """Run `pgrep -f <pattern>` and parse matching integer PIDs."""
    if shutil.which("pgrep") is None:
        return []
    res = _run_cmd(["pgrep", "-f", pattern], cwd=PROJECT_ROOT)
    if res.returncode not in (0, 1):
        raise RuntimeError(f"pgrep failed for pattern {pattern!r}: {res.stderr.strip()}")
    pids: list[int] = []
    for line in res.stdout.splitlines():
        token = line.strip()
        if token.isdigit():
            pids.append(int(token))
    return pids


def list_inflight_jobs(
    zima_home: Path,
    *,
    self_pid: int | None = None,
    is_pid_alive: Callable[[int | None], bool] = _default_is_pid_alive,
    pgrep_runner: Callable[[str], list[int]] = _default_pgrep_pids,
) -> dict[str, Any]:
    """Inspect active PJobs across both state files (read-only) and process table (`pgrep`)."""
    me = os.getpid() if self_pid is None else self_pid
    history_jobs: list[dict[str, Any]] = []
    all_pids: set[int] = set()

    pjobs_dir = zima_home / "history" / "pjobs"
    if pjobs_dir.is_dir():
        for state_file in sorted(pjobs_dir.glob("*/*.json")):
            try:
                data = json.loads(state_file.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(data, dict) or data.get("status") != "running":
                continue
            pid = data.get("pid")
            if isinstance(pid, int) and pid != me and is_pid_alive(pid):
                all_pids.add(pid)
                history_jobs.append(
                    {
                        "pjob_code": data.get("pjob_code", state_file.parent.name),
                        "execution_id": data.get("execution_id", state_file.stem),
                        "pid": pid,
                    }
                )

    pgrep_pids: set[int] = set()
    for pattern in INFLIGHT_PGREP_PATTERNS:
        for pid in pgrep_runner(pattern):
            if pid != me:
                pgrep_pids.add(pid)
                all_pids.add(pid)

    return {
        "count": len(all_pids),
        "pids": sorted(all_pids),
        "history_jobs": history_jobs,
        "pgrep_pids": sorted(pgrep_pids),
    }


def wait_for_inflight_drain(
    zima_home: Path,
    *,
    timeout: int = 900,
    poll_interval: int = 30,
    confirm_interval: int = 3,
    required_consecutive_zeros: int = 2,
    inspector: Callable[[Path], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Wait until in-flight PJobs reach zero for `required_consecutive_zeros` consecutive probes."""
    probe = inspector or (lambda zh: list_inflight_jobs(zh))
    deadline = time.monotonic() + timeout
    consecutive_zeros = 0
    checks = 0
    last_snapshot: dict[str, Any] = {"count": 0, "pids": [], "history_jobs": [], "pgrep_pids": []}

    while True:
        checks += 1
        last_snapshot = probe(zima_home)
        count = int(last_snapshot.get("count", 0))
        if count == 0:
            consecutive_zeros += 1
            _log(
                f"Drain probe #{checks}: 0 in-flight jobs "
                f"({consecutive_zeros}/{required_consecutive_zeros} consecutive)"
            )
            if consecutive_zeros >= required_consecutive_zeros:
                return {
                    "drained": True,
                    "checks": checks,
                    "consecutive_zeros": consecutive_zeros,
                    "last_snapshot": last_snapshot,
                }
            wait_sec = min(confirm_interval, poll_interval)
        else:
            consecutive_zeros = 0
            _log(
                f"Drain probe #{checks}: {count} in-flight job(s) active "
                f"(pids={last_snapshot.get('pids')}); waiting {poll_interval}s..."
            )
            wait_sec = poll_interval

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {
                "drained": False,
                "checks": checks,
                "consecutive_zeros": consecutive_zeros,
                "last_snapshot": last_snapshot,
            }
        sleep_fn(min(wait_sec, remaining))


def _resolve_zima_home(override: str | None = None) -> Path:
    if override:
        return Path(override).expanduser().resolve()
    env_home = (os.environ.get("ZIMA_HOME") or "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve()
    return (Path.home() / ".zima").resolve()


def _resolve_global_zima_bin(uv_bin: str = "uv", explicit_bin: str | None = None) -> str:
    """Resolve the global `uv tool` zima binary rather than an active repo `.venv` shim."""
    if explicit_bin:
        return explicit_bin
    exe_name = "zima.exe" if os.name == "nt" else "zima"
    if shutil.which(uv_bin) is not None:
        res = _run_cmd([uv_bin, "tool", "dir", "--bin"], cwd=PROJECT_ROOT)
        if res.returncode == 0:
            bin_dir = res.stdout.strip()
            if bin_dir:
                candidate = Path(bin_dir) / exe_name
                if candidate.exists():
                    return str(candidate)
    local_candidate = Path.home() / ".local" / "bin" / exe_name
    if local_candidate.exists():
        return str(local_candidate)
    return "zima"


def _detect_local_zima_version(zima_bin: str = "zima") -> str | None:
    if not Path(zima_bin).is_file() and shutil.which(zima_bin) is None:
        return None
    res = _run_cmd([zima_bin, "--version"], cwd=PROJECT_ROOT)
    if res.returncode != 0:
        return None
    return parse_zima_version_output(res.stdout or res.stderr)


def _check_systemd_service_active(service: str) -> tuple[bool, str]:
    """Return `(is_active, state_detail)` for a Linux `systemd --user` service."""
    if sys.platform != "linux" or shutil.which("systemctl") is None:
        return False, "unsupported_platform"
    res = _run_cmd(["systemctl", "--user", "is-active", service], cwd=PROJECT_ROOT)
    state = (res.stdout or res.stderr).strip() or "unknown"
    return (res.returncode == 0 and state == "active"), state


def _check_zima_daemon_running(zima_bin: str = "zima") -> tuple[bool, str]:
    """Check whether legacy `zima daemon` is currently running."""
    if not Path(zima_bin).is_file() and shutil.which(zima_bin) is None:
        return False, "zima_not_found"
    res = _run_cmd([zima_bin, "daemon", "status"], cwd=PROJECT_ROOT)
    text = (res.stdout or res.stderr).strip()
    lower = text.lower()
    is_running = "running" in lower and "not running" not in lower
    return is_running, text


def run_upgrade_local(
    *,
    expected_version: str | None = None,
    extras: Sequence[str] | None = None,
    service: str = "zima-webhook.service",
    health_url: str = "http://127.0.0.1:8765/health",
    drain_timeout: int = 900,
    drain_interval: int = 30,
    pypi_timeout: int = 300,
    pypi_interval: int = 15,
    health_timeout: int = 30,
    zima_home: Path | None = None,
    dry_run: bool = False,
    zima_bin: str | None = None,
    uv_bin: str = "uv",
) -> dict[str, Any]:
    """Manual-only Layer B safe local upgrade with anti-suicide guard and in-flight draining."""
    if expected_version is not None and not SEMVER_RE.match(expected_version):
        raise ValueError(f"Invalid --version format: {expected_version!r} (expected X.Y.Z)")

    # Validate package spec upfront (also validates extras).
    package_spec = format_package_spec(extras=extras, version=None)
    install_cmd = build_upgrade_install_command(extras=extras, uv_bin=uv_bin)

    # Guard 1: Always enforce three-layer anti-suicide check (even during --dry-run).
    hazard = detect_self_upgrade_hazard(
        os.environ,
        _read_self_cgroup(),
        _read_ancestor_cmdlines(),
    )
    if hazard is not None:
        raise RuntimeError(
            f"Refusing upgrade-local inside Zima runtime ({hazard}). "
            "Run upgrade-local directly from an external operator shell."
        )

    resolved_home = zima_home or _resolve_zima_home()
    resolved_zima_bin = _resolve_global_zima_bin(uv_bin=uv_bin, explicit_bin=zima_bin)
    old_version = _detect_local_zima_version(zima_bin=resolved_zima_bin)
    service_active, service_state = _check_systemd_service_active(service)
    daemon_running, daemon_status_text = _check_zima_daemon_running(zima_bin=resolved_zima_bin)
    inflight_now = list_inflight_jobs(resolved_home)
    rollback_cmd = build_rollback_command(old_version, extras=extras, service=service)

    if dry_run:
        return {
            "ok": True,
            "status": "dry_run",
            "old_version": old_version,
            "expected_version": expected_version,
            "package_spec": package_spec,
            "install_cmd": install_cmd,
            "zima_bin": resolved_zima_bin,
            "zima_home": str(resolved_home),
            "service": service,
            "service_active": service_active,
            "service_state": service_state,
            "daemon_running": daemon_running,
            "daemon_status": daemon_status_text,
            "inflight": inflight_now,
            "rollback_cmd": rollback_cmd,
            "steps_planned": [
                "verify three-layer anti-suicide guard (passed)",
                (
                    f"poll PyPI JSON API for {PACKAGE_NAME}=={expected_version}"
                    if expected_version
                    else "skip explicit PyPI version wait (--version not set)"
                ),
                f"drain in-flight PJobs to 0 across 2 consecutive checks (timeout={drain_timeout}s)",
                f"run: {' '.join(install_cmd)}",
                (
                    f"re-verify 0 in-flight jobs, restart {service}, and verify /health at {health_url}"
                    if service_active
                    else f"skip service restart ({service} state={service_state})"
                ),
            ],
        }

    # Guard 2: Verify PyPI has published target version before touching local installation.
    pypi_result: dict[str, Any] = {"status": "not_checked"}
    if expected_version is not None:
        pypi_result = _wait_for_pypi_version(
            expected_version,
            timeout=pypi_timeout,
            poll_interval=pypi_interval,
        )
        if pypi_result.get("status") != "published":
            raise RuntimeError(
                f"PyPI did not publish {PACKAGE_NAME}=={expected_version} within {pypi_timeout}s "
                f"(last_seen={pypi_result.get('last_seen_version')!r})"
            )

    # Guard 3: Wait for in-flight PJobs to drain before modifying tool venv files.
    drain_start = time.monotonic()
    drain_before = wait_for_inflight_drain(
        resolved_home,
        timeout=drain_timeout,
        poll_interval=drain_interval,
    )
    if not drain_before["drained"]:
        raise RuntimeError(
            f"In-flight PJobs did not drain within {drain_timeout}s "
            f"(active pids={drain_before['last_snapshot'].get('pids')}). "
            "Aborted safely; local service remains on previous version."
        )

    # Step 4: Upgrade tool installation bypassing PyPI cache.
    _log(f"Installing upgraded tool: {' '.join(install_cmd)}")
    inst_res = _run_cmd(install_cmd, cwd=PROJECT_ROOT)
    if inst_res.returncode != 0:
        detail = (inst_res.stderr or inst_res.stdout).strip()
        raise RuntimeError(
            f"Tool upgrade failed:\n{detail}\nManual rollback command: {rollback_cmd}"
        )

    post_zima_bin = _resolve_global_zima_bin(uv_bin=uv_bin, explicit_bin=zima_bin)
    new_installed_version = _detect_local_zima_version(zima_bin=post_zima_bin)
    if expected_version and new_installed_version != expected_version:
        raise RuntimeError(
            f"Installed zima version mismatch: expected={expected_version}, "
            f"got={new_installed_version!r}. Manual rollback command: {rollback_cmd}"
        )

    # Step 5: Re-check drain, restart systemd service, and verify /health.
    restart_result: dict[str, Any] = {
        "restarted": False,
        "service": service,
        "service_state": service_state,
    }
    if service_active:
        remaining_budget = max(30, int(drain_timeout - (time.monotonic() - drain_start)))
        pre_restart_drain = wait_for_inflight_drain(
            resolved_home,
            timeout=remaining_budget,
            poll_interval=drain_interval,
            required_consecutive_zeros=1,
        )
        if not pre_restart_drain["drained"]:
            raise RuntimeError(
                "New in-flight PJob started before service restart and did not drain in time "
                f"(active pids={pre_restart_drain['last_snapshot'].get('pids')}). "
                f"Package is upgraded to {new_installed_version}; restart {service} manually once idle "
                f"or rollback: {rollback_cmd}"
            )

        _log(f"Restarting {service}...")
        rs_res = _run_cmd(["systemctl", "--user", "restart", service], cwd=PROJECT_ROOT)
        if rs_res.returncode != 0:
            raise RuntimeError(
                f"Failed to restart {service}: {(rs_res.stderr or rs_res.stdout).strip()}. "
                f"Manual rollback command: {rollback_cmd}"
            )

        health_deadline = time.monotonic() + health_timeout
        health_ok = False
        health_reason = "not_checked"
        health_payload: dict[str, Any] = {}
        active_after = False
        state_after = "unknown"

        while True:
            active_after, state_after = _check_systemd_service_active(service)
            if active_after:
                try:
                    raw_health = _fetch_url_text(health_url, timeout=5.0, bypass_proxy=True)
                    health_ok, health_reason, health_payload = parse_health_payload(
                        raw_health, expected_version=expected_version or new_installed_version
                    )
                    if health_ok:
                        break
                except Exception as exc:  # noqa: BLE001 - retry until health_timeout
                    health_reason = f"health_request_error:{exc}"
            else:
                health_reason = f"service_not_active:{state_after}"

            if time.monotonic() >= health_deadline:
                break
            time.sleep(2)

        if not (active_after and health_ok):
            raise RuntimeError(
                f"Post-restart health check failed for {service} "
                f"(state={state_after}, reason={health_reason}). "
                f"Manual rollback command: {rollback_cmd}"
            )

        restart_result = {
            "restarted": True,
            "service": service,
            "service_state": state_after,
            "health_url": health_url,
            "health": health_payload,
        }

    warnings: list[str] = []
    if daemon_running:
        warnings.append(
            "Legacy `zima daemon` was detected running; restart it manually with "
            "`zima daemon stop && zima daemon start --schedule <name>` once idle."
        )

    return {
        "ok": True,
        "status": "upgraded",
        "old_version": old_version,
        "new_version": new_installed_version,
        "zima_bin": post_zima_bin,
        "package_spec": package_spec,
        "pypi": pypi_result,
        "drain": drain_before,
        "restart": restart_result,
        "daemon_running": daemon_running,
        "warnings": warnings,
        "rollback_cmd": rollback_cmd,
    }


# =============================================================================
# CLI Entrypoint
# =============================================================================


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="zima-blue-cli deterministic release orchestrator and safe local upgrader"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_check = sub.add_parser(
        "check", help="Read-only check of releasable commits, guard result, and CHANGELOG preview"
    )
    p_check.add_argument("--bump", default="auto", help="auto/patch/minor/major or X.Y.Z")
    p_check.add_argument("--ref", default=None, help="Target git ref (default origin/main or HEAD)")
    p_check.add_argument("--fetch", action="store_true", help="Fetch origin main and tags first")
    p_check.add_argument("--force", action="store_true", help="Bypass empty-release guard")
    p_check.add_argument("--root", default=str(PROJECT_ROOT), help="Repository root directory")

    p_bump = sub.add_parser(
        "bump", help="Compute and update release files in target directory (legacy helper compat)"
    )
    p_bump.add_argument("version", help="auto/patch/minor/major or X.Y.Z")
    p_bump.add_argument("--dry-run", action="store_true", help="Preview only; write nothing")
    p_bump.add_argument("--root", default=str(PROJECT_ROOT), help="Repository root directory")

    p_verify = sub.add_parser(
        "verify",
        help="Verify all functional commits since last tag appear in CHANGELOG top section",
    )
    p_verify.add_argument("--ref", default=None, help="Git ref to inspect (default working tree)")
    p_verify.add_argument("--version", default=None, help="Expected semver version to validate")
    p_verify.add_argument("--root", default=str(PROJECT_ROOT), help="Repository root directory")

    p_run = sub.add_parser(
        "run",
        help="End-to-end Layer A release to PyPI in isolated worktree (never touches services)",
    )
    p_run.add_argument("--bump", default="auto", help="auto/patch/minor/major or X.Y.Z")
    p_run.add_argument("--dry-run", action="store_true", help="Preview plan with zero side effects")
    p_run.add_argument("--force", action="store_true", help="Bypass empty-release guard")
    p_run.add_argument("--ci-timeout", type=int, default=600, help="CI wait timeout in seconds")
    p_run.add_argument("--poll-interval", type=int, default=10, help="Polling interval in seconds")
    p_run.add_argument(
        "--no-wait-publish",
        action="store_true",
        help="Do not wait for publish.yml and PyPI after creating Release",
    )
    p_run.add_argument(
        "--publish-timeout", type=int, default=300, help="publish.yml wait timeout in seconds"
    )
    p_run.add_argument(
        "--pypi-timeout", type=int, default=300, help="PyPI JSON API wait timeout in seconds"
    )
    p_run.add_argument("--root", default=str(PROJECT_ROOT), help="Repository root directory")

    p_up = sub.add_parser(
        "upgrade-local",
        help="Manual-only Layer B safe local tool upgrade with anti-suicide guard and PJob drain",
    )
    p_up.add_argument("--version", default=None, help="Expected target version X.Y.Z on PyPI")
    p_up.add_argument(
        "--extra",
        action="append",
        default=[],
        help="Optional package extra to preserve/install (e.g. --extra tui)",
    )
    p_up.add_argument(
        "--service", default="zima-webhook.service", help="systemd --user service name to restart"
    )
    p_up.add_argument(
        "--health-url", default="http://127.0.0.1:8765/health", help="Loopback health check URL"
    )
    p_up.add_argument(
        "--drain-timeout", type=int, default=900, help="Max seconds to wait for in-flight PJobs"
    )
    p_up.add_argument("--drain-interval", type=int, default=30, help="Seconds between drain polls")
    p_up.add_argument(
        "--pypi-timeout", type=int, default=300, help="Max seconds to wait for PyPI release"
    )
    p_up.add_argument("--pypi-interval", type=int, default=15, help="Seconds between PyPI polls")
    p_up.add_argument(
        "--health-timeout", type=int, default=30, help="Max seconds to verify post-restart /health"
    )
    p_up.add_argument("--zima-home", default=None, help="Override ZIMA_HOME path")
    p_up.add_argument("--zima-bin", default=None, help="Override global zima executable path")
    p_up.add_argument("--dry-run", action="store_true", help="Inspect and print plan only")

    return parser


def main(argv: list[str] | None = None) -> None:
    os.environ.setdefault("PYTHONUTF8", "1")
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "check":
            root = Path(args.root).resolve()
            res = check_release_plan(
                bump=args.bump,
                root=root,
                ref=args.ref,
                fetch=args.fetch,
                force=args.force,
            )
            output_json(res)
            sys.exit(0)

        if args.command == "verify":
            root = Path(args.root).resolve()
            res = verify(root=root, ref=args.ref, expected_version=args.version)
            output_json(res)
            sys.exit(0 if res["ok"] else 1)

        if args.command == "bump":
            root = Path(args.root).resolve()
            current_version = read_version_at_ref(root, ref=None)
            new_version = parse_bump(args.version, current_version)
            last_tag = get_last_tag(root, ref="HEAD")
            range_spec = f"{last_tag}..HEAD" if last_tag else "HEAD"
            subjects = git_log_subjects(range_spec, root)
            entries, _ = classify_commit_subjects(subjects)
            changelog = generate_changelog(new_version, current_version, entries, last_tag)
            result: dict[str, Any] = {
                "current_version": current_version,
                "new_version": new_version,
                "last_tag": last_tag,
                "changelog_preview": changelog,
                "changelog_entries": entries,
                "changelog_summary": summarize_entries(entries),
                "files_modified": list(RELEASE_MODIFIED_FILES),
            }
            if not args.dry_run:
                unreleased_removed = update_release_files(root, new_version, changelog)
                result["unreleased_removed"] = unreleased_removed
            output_json(result)
            sys.exit(0)

        if args.command == "run":
            root = Path(args.root).resolve()
            res = run_release(
                bump=args.bump,
                dry_run=args.dry_run,
                force=args.force,
                ci_timeout=args.ci_timeout,
                poll_interval=args.poll_interval,
                wait_publish=not args.no_wait_publish,
                publish_timeout=args.publish_timeout,
                pypi_timeout=args.pypi_timeout,
                root=root,
            )
            output_json(res)
            sys.exit(0)

        if args.command == "upgrade-local":
            res = run_upgrade_local(
                expected_version=args.version,
                extras=args.extra,
                service=args.service,
                health_url=args.health_url,
                drain_timeout=args.drain_timeout,
                drain_interval=args.drain_interval,
                pypi_timeout=args.pypi_timeout,
                pypi_interval=args.pypi_interval,
                health_timeout=args.health_timeout,
                zima_home=_resolve_zima_home(args.zima_home),
                zima_bin=args.zima_bin,
                dry_run=args.dry_run,
            )
            output_json(res)
            sys.exit(0)
    except Exception as exc:  # noqa: BLE001 - top-level fail-closed JSON contract
        output_error(str(exc))


if __name__ == "__main__":
    main()
