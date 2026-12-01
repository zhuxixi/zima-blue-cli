#!/usr/bin/env python3
"""Deterministic reviewer-model candidate picker for spec-cross-review (issue #284).

Pure functions plus a thin IO boundary. The skill orchestrates; this script
decides. Data source is the LIVE registry snapshot captured via codemode —
never the on-disk models store, which can diverge.

Design: docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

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

    `*` does not cross `/` and comparison is case-insensitive, mirroring pi's
    minimatch usage for the scoped-model set (model-resolver.js:268-269:
    `nocase: true`, matched against the full `provider/id` OR the bare id).
    """
    escaped = _SCOPED_ESCAPE.sub(lambda m: "\\" + m.group(0), pattern).replace("*", "[^/]*")
    return re.fullmatch(escaped, text, re.IGNORECASE) is not None


def has_unsupported_minimatch_meta(pattern: str) -> bool:
    """True when a pattern uses minimatch syntax this script does not reimplement."""
    return _MINIMATCH_META.search(pattern) is not None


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

    Every pattern is tried against BOTH arms — the full `provider/id` and the
    bare leaf id — with either hit counting (model-resolver.js:268-269), so a
    qualified pattern can still hit a leaf id that itself contains `/`.

    Returns `(ids, unsupported)`; `unsupported` is True when any pattern uses
    minimatch syntax this script does not reimplement, so the caller fails closed.
    """
    matched: list[str] = []
    for raw in enabled_models:
        head, sep, tail = raw.rpartition(":")
        pattern = head if sep and tail in THINKING_LEVELS else raw
        if has_unsupported_minimatch_meta(pattern):
            return [], True
        for full_id in registry_ids:
            leaf_id = full_id.partition("/")[2]
            hits = glob_match_scoped(pattern, full_id) or glob_match_scoped(pattern, leaf_id)
            if hits and full_id not in matched:
                matched.append(full_id)
    return matched, False


def effective_scope(user_settings: dict, project_settings: dict | None) -> tuple[dict | None, str]:
    """Pick the effective `subagents.modelScope`; project replaces user wholesale."""
    project_scope = (project_settings or {}).get("subagents", {}).get("modelScope")
    if isinstance(project_scope, dict):
        return project_scope, "project"
    user_scope = user_settings.get("subagents", {}).get("modelScope")
    if isinstance(user_scope, dict):
        return user_scope, "user"
    return None, "(unenforced)"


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
    global_allow = None
    global_gate_active = False
    agent_allow = None
    agent_gate_active = False
    if scope:
        global_allow = scope.get("allow")
        global_gate_active = (
            isinstance(global_allow, list)
            and len(global_allow) > 0
            and scope.get("enforce") is True
        )
        if global_gate_active:
            allow_effective = expand_allow(list(global_allow), parent_model, scoped_ids)
        # pi-subagents pushes the agent scope independently of the global one
        # (model-scope.js:112-135, resolveModelScopesForAgent): a globally
        # unenforced scope must not deactivate the per-agent allow list.
        agent_scope = (scope.get("agents") or {}).get(agent_name)
        if isinstance(agent_scope, dict):
            agent_allow = agent_scope.get("allow")
            agent_enforce = agent_scope.get("enforce", scope.get("enforce"))
            agent_gate_active = (
                isinstance(agent_allow, list) and len(agent_allow) > 0 and agent_enforce is True
            )
            if agent_gate_active:
                agent_patterns = expand_allow(list(agent_allow), parent_model, scoped_ids)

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

    # Both gates can degrade a `scoped` literal to the parent model: an
    # agent-only allow of ["scoped"] with an empty scoped set is also
    # scoped-degraded-to-inherit, even when the global gate is a plain glob
    # (spec §3.2 reason table).
    scoped_degraded = not scoped_ids and (
        (global_gate_active and isinstance(global_allow, list) and RESERVED_SCOPED in global_allow)
        or (agent_gate_active and isinstance(agent_allow, list) and RESERVED_SCOPED in agent_allow)
    )
    if not kept:
        reason = "scoped-degraded-to-inherit" if scoped_degraded else "no-heterogeneous-candidate"
        return _result(
            "empty",
            reason,
            allow_effective=allow_effective,
            scoped_ids=scoped_ids,
            excluded=excluded,
        )
    return _result(
        "ok",
        "ok",
        allow_effective=allow_effective,
        scoped_ids=scoped_ids,
        candidates=rank_candidates(kept, limit),
        excluded=excluded,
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
    if source == "project" and args.project_settings:
        payload["allowSource"] = args.project_settings
    elif source == "user":
        payload["allowSource"] = args.settings
    else:
        payload["allowSource"] = "(unenforced)"
    print(json.dumps(payload, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
