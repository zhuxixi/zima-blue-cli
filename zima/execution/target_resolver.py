"""Execution target resolution and PR dynamic-variable sanitization (#318).

Decouples GitHub PR-specific validation, alias reconciliation, byte-capping,
and postExec target safety nets (#158, #181, #201, #202) from
``PJobExecutor.execute()`` while introducing a unified :class:`ExecutionTarget`
abstraction that supports both legacy PR targets and generic non-PR
``target_key`` / ``thread_key`` executions.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Optional

from zima.execution.actions_runner import normalize_pr_number, pr_number_ok, repo_ok
from zima.execution.failure_guard import (
    FailureTarget,
    normalize_generic_target,
    normalize_target,
)
from zima.models.config_bundle import ConfigBundle
from zima.models.pjob import Overrides

# Byte-based cap for free-text scan values (pr_title/pr_url/pr_diff).
# The kernel limits a single argv/envp string to MAX_ARG_STRLEN = 131072
# BYTES (incl. the "KEY=" prefix and trailing NUL), so a char-based cap
# cannot bound byte length for CJK text (1 char = 3 bytes UTF-8) — #158's
# 1 MiB char cap never actually prevented E2BIG (#201).
_DISCOVERED_TEXT_MAX_BYTES = 100_000

_GENERIC_TARGET_KEY_MAX_LEN = 256
_GENERIC_REVISION_MAX_LEN = 128


def truncate_utf8_bytes(text: str, limit: int) -> str:
    """Truncate text to at most ``limit`` UTF-8 bytes without splitting a
    codepoint; the partial tail is dropped via ``errors='ignore'`` (#201).
    """
    if limit < 0:
        raise ValueError(f"limit must be >= 0, got {limit}")
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


@dataclass(frozen=True)
class ExecutionTarget:
    """Normalized execution target driving dedup and FailureGuard accounting.

    - ``kind == "pr"``: GitHub PR target backed by ``(repo, pr_number, head_sha)``,
      preserving exact #158/#181/#202 storage keys and ``scan_pr_result`` shape.
    - ``kind == "generic"``: Non-PR target backed by ``(target_key, revision)``
      (for example a ``thread_key`` such as ``feishu:thread:oc_1:om_2``).
    """

    pjob_code: str
    kind: str  # "pr" | "generic"
    target_key: str
    revision: str = ""
    repo: str = ""
    pr_number: str = ""
    head_sha: str = ""

    @property
    def expect_review_verdict(self) -> bool:
        """PR review targets expect a valid review signal; generic targets do not."""
        return self.kind == "pr"

    @property
    def has_failure_guard_key(self) -> bool:
        """True when this target carries enough identity for FailureGuard tracking.

        Preserves #202's exact predicate for PR targets: both ``repo`` and
        ``pr_number`` are required so repo-only scans do not probe an unwritten
        bucket.
        """
        if self.kind == "pr":
            return bool(self.repo and self.pr_number)
        return bool(self.target_key)

    def to_failure_target(self) -> FailureTarget:
        """Map this target into a :class:`FailureTarget` for FailureGuard."""
        if self.kind == "pr":
            return normalize_target(
                pjob_code=self.pjob_code,
                repo=self.repo,
                pr_number=self.pr_number,
                head_sha=self.head_sha,
            )
        return normalize_generic_target(
            pjob_code=self.pjob_code,
            target_key=self.target_key,
            revision=self.revision,
        )

    def to_scan_pr_result(self) -> Optional[dict]:
        """Return the legacy ``scan_pr_result`` dict (omitting empty values, #158 R22)."""
        if self.kind != "pr":
            return None
        payload = {
            k: v
            for k, v in {
                "repo": self.repo,
                "pr_number": self.pr_number,
                "head_sha": self.head_sha,
            }.items()
            if v
        }
        return payload or None


def sanitize_pr_dynamic_vars(
    dynamic_vars: dict,
    bundle: ConfigBundle,
    env_vars: dict,
) -> tuple[dict, bool]:
    """Validate, reconcile, and cap PR-specific preExec dynamic variables (#158, #201).

    Rewrites stale static/config holders on shallow-copied ``bundle.overrides``
    and ``bundle.variable`` (never mutating the caller's ``Overrides``) when a
    valid scanned ``pr_number`` is present, enforces the repo / ``pr_url`` /
    alias gates, and caps ``pr_*`` free-text values in UTF-8 bytes.

    Returns:
        ``(sanitized_dynamic_vars, scan_valid)`` where ``scan_valid`` is
        ``False`` when an invalid ``pr_number`` caused the PR scan result to be
        discarded entirely.
    """
    sanitized = dict(dynamic_vars)
    scan_valid = True  # no pr_number -> nothing to validate

    if "pr_number" in sanitized:
        scanned_pr = normalize_pr_number(sanitized["pr_number"])
        # Length limits are part of validity (#158 R14)
        scan_valid = pr_number_ok(scanned_pr)
        if not scan_valid:
            # Single invariant (#158 R13): discard every scan-discovered PR key
            # so merge-back / injection / postExec keep configured values and
            # nothing is persisted.
            print(
                f"Warning: scan returned invalid pr_number "
                f"(non-numeric or overlong; len={len(scanned_pr)}); "
                f"discarding the scan result entirely (#158)"
            )
            sanitized = {
                k: v
                for k, v in sanitized.items()
                if k not in ("pr_number", "pr", "repo") and not k.startswith("pr_")
            }
        else:
            scanned_repo = str(sanitized.get("repo") or "").strip()
            if scanned_repo and not repo_ok(scanned_repo):
                scanned_repo = ""
            bundle.overrides = copy.copy(bundle.overrides)
            bundle.overrides.variable_values = dict(bundle.overrides.variable_values)
            bundle.overrides.env_vars = dict(bundle.overrides.env_vars)
            if bundle.variable:
                bundle.variable = copy.copy(bundle.variable)
                bundle.variable.values = dict(bundle.variable.values)
            changed: set[str] = set()
            for holder in (
                bundle.overrides.variable_values,
                bundle.overrides.env_vars,
                env_vars,
            ):
                for key in ("pr_number", "pr"):
                    if key not in holder:
                        continue
                    raw = str(holder[key])
                    if raw == scanned_pr:
                        continue  # already in canonical form
                    holder[key] = scanned_pr
                    if normalize_pr_number(raw) != scanned_pr and raw.strip():
                        changed.add(key)
                cur_repo_h = str(holder.get("repo") or "").strip()
                if scanned_repo and cur_repo_h and cur_repo_h.lower() != scanned_repo.lower():
                    holder["repo"] = scanned_repo
                    changed.add("repo")
            if bundle.variable:
                for key in ("pr_number", "pr"):
                    if key in bundle.variable.values:
                        raw = str(bundle.variable.values[key])
                        if raw == scanned_pr:
                            continue
                        bundle.variable.values[key] = scanned_pr
                        if normalize_pr_number(raw) != scanned_pr and raw.strip():
                            changed.add(key)
                cur_repo_v = str(bundle.variable.values.get("repo") or "").strip()
                if scanned_repo and cur_repo_v and cur_repo_v.lower() != scanned_repo.lower():
                    bundle.variable.values["repo"] = scanned_repo
                    changed.add("repo")
            if changed:
                print(
                    f"Warning: stale/empty override/config value(s) "
                    f"{sorted(changed)} differ from scanned "
                    f"pr_number={scanned_pr}; using the scanned "
                    f"value for rendering and postExec"
                )
            sanitized = {
                **sanitized,
                "pr_number": scanned_pr,
            }
            if scanned_repo:
                sanitized["repo"] = scanned_repo
            else:
                print(
                    "Warning: scan returned invalid repo "
                    "(format/length gate failed); dropping it "
                    "— configured repo will be used (#158)"
                )
                sanitized.pop("repo", None)

    # Alias-family single sink (#158 R20/R21)
    for pr_key in ("pr_number", "pr"):
        if pr_key in sanitized:
            raw_pk = str(sanitized[pr_key])
            pv = normalize_pr_number(raw_pk)
            if pv and pr_number_ok(pv):
                sanitized[pr_key] = pv
            else:
                print(
                    f"Warning: discovered {pr_key} is invalid "
                    f"(non-numeric or overlong; len={len(raw_pk)}); "
                    f"dropping it (#158)"
                )
                sanitized.pop(pr_key, None)

    # Alias reconciliation: pr_number is authoritative (#158 R21/R23/R24)
    auth_pr = normalize_pr_number(
        bundle.overrides.variable_values.get("pr_number") or sanitized.get("pr_number") or ""
    )
    if not pr_number_ok(auth_pr):
        auth_pr = ""
    if auth_pr and "pr" in sanitized:
        sanitized["pr"] = auth_pr

    if "pr_url" in sanitized:
        pr_url = str(sanitized.get("pr_url") or "").strip()
        if pr_url and not (
            pr_url.lower().startswith("https://") or pr_url.lower().startswith("http://")
        ):
            print(
                f"Warning: discovered pr_url is invalid "
                f"(scheme gate failed; len={len(pr_url)}); "
                f"dropping it (#158 R23/R24)"
            )
            sanitized.pop("pr_url", None)

    # Single-sink repo gate (#158 R19)
    if "repo" in sanitized:
        dv_repo = str(sanitized.get("repo") or "").strip()
        if dv_repo and repo_ok(dv_repo):
            sanitized["repo"] = dv_repo
        else:
            print(
                f"Warning: discovered repo is invalid "
                f"(format/length gate failed; len={len(dv_repo)}); "
                f"dropping it — configured repo will be used (#158)"
            )
            sanitized.pop("repo", None)

    # Byte-based cap on free-text pr_* values to prevent E2BIG (#201)
    for dk in [k for k in sanitized if k.startswith("pr_")]:
        dv = str(sanitized[dk])
        if len(dv.encode("utf-8")) > _DISCOVERED_TEXT_MAX_BYTES:
            print(
                f"Warning: discovered {dk} exceeds "
                f"{_DISCOVERED_TEXT_MAX_BYTES} bytes "
                f"(len={len(dv)} chars); truncating (#201)"
            )
            sanitized[dk] = truncate_utf8_bytes(dv, _DISCOVERED_TEXT_MAX_BYTES)

    return sanitized, scan_valid


def reconcile_post_exec_pr_env(action_env: dict, scan_pr_result: Optional[dict]) -> None:
    """Enforce scanned PR/repo safety net on ``action_env`` before postExec (#158)."""
    spr = scan_pr_result or {}
    scanned = normalize_pr_number(spr.get("pr_number") or "")
    if scanned and not pr_number_ok(scanned):
        print(
            f"Warning: scan returned invalid pr_number "
            f"(non-numeric or overlong; len={len(scanned)}); "
            f"skipping pr correction in postExec"
        )
        scanned = ""
    if scanned:
        for key in ("pr_number", "pr"):
            cur = normalize_pr_number(action_env.get(key) or "")
            if cur != scanned:
                if cur:
                    print(
                        f"Warning: override {key} (len={len(cur)}) "
                        f"differs from scanned pr_number={scanned}; "
                        f"using the scanned value for postExec"
                    )
                action_env[key] = scanned

    scanned_repo = str(spr.get("repo") or "").strip()
    if not repo_ok(scanned_repo):
        scanned_repo = ""
    cur_repo = str(action_env.get("repo") or "").strip()
    if scanned_repo and cur_repo and cur_repo.lower() != scanned_repo.lower():
        print(
            f"Warning: override repo differs from scanned "
            f"repo={scanned_repo}; using the scanned "
            f"value for postExec"
        )
        action_env["repo"] = scanned_repo


def _first_non_empty(sources: tuple[dict, ...], keys: tuple[str, ...]) -> str:
    for src in sources:
        for key in keys:
            val = src.get(key)
            if val is not None:
                cleaned = str(val).strip()
                if cleaned:
                    return cleaned
    return ""


def resolve_execution_target(
    *,
    pjob_code: str,
    dynamic_vars: dict,
    scan_valid: bool,
    runtime_overrides: Optional[Overrides],
    bundle_overrides: Optional[Overrides],
) -> Optional[ExecutionTarget]:
    """Resolve either a PR target (from valid scan results) or a generic target_key (#318)."""
    bundle_vars = bundle_overrides.variable_values if bundle_overrides else {}
    runtime_vars = runtime_overrides.variable_values if runtime_overrides else {}

    persistable_pr = normalize_pr_number(dynamic_vars.get("pr_number") or "")
    persistable_repo = str(dynamic_vars.get("repo") or "").strip()
    persistable_head = str(bundle_vars.get("head_sha") or "").strip().lower()

    if scan_valid and (persistable_pr or persistable_repo):
        pr_target_key = (
            f"github:pr:{persistable_repo.lower()}#{persistable_pr}"
            if (persistable_repo and persistable_pr)
            else (
                f"github:repo:{persistable_repo.lower()}"
                if persistable_repo
                else f"github:pr:#{persistable_pr}"
            )
        )
        return ExecutionTarget(
            pjob_code=pjob_code,
            kind="pr",
            target_key=pr_target_key,
            revision=persistable_head,
            repo=persistable_repo,
            pr_number=persistable_pr,
            head_sha=persistable_head,
        )

    # Generic non-PR target resolution: prefer explicit target_key, then thread_key.
    var_sources = (runtime_vars, dynamic_vars, bundle_vars)
    raw_target_key = _first_non_empty(var_sources, ("target_key", "thread_key"))
    if not raw_target_key:
        return None
    if len(raw_target_key) > _GENERIC_TARGET_KEY_MAX_LEN:
        raw_target_key = raw_target_key[:_GENERIC_TARGET_KEY_MAX_LEN]
    raw_revision = _first_non_empty(
        var_sources, ("revision", "trigger_event_id", "event_id", "head_sha")
    ).lower()
    if len(raw_revision) > _GENERIC_REVISION_MAX_LEN:
        raw_revision = raw_revision[:_GENERIC_REVISION_MAX_LEN]
    return ExecutionTarget(
        pjob_code=pjob_code,
        kind="generic",
        target_key=raw_target_key.lower(),
        revision=raw_revision,
    )
