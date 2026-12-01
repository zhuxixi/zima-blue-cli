#!/usr/bin/env python3
"""Deterministic reviewer-model candidate picker for spec-cross-review (issue #284).

Pure functions plus a thin IO boundary. The skill orchestrates; this script
decides. Data source is the LIVE registry snapshot captured via codemode —
never the on-disk models store, which can diverge.

Design: docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md
"""

from __future__ import annotations

import re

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

    `*` does not cross `/` and comparison is case-sensitive, mirroring pi's
    minimatch usage for the scoped-model set (pi docs/extensions.md:1220).
    """
    escaped = _SCOPED_ESCAPE.sub(lambda m: "\\" + m.group(0), pattern).replace("*", "[^/]*")
    return re.fullmatch(escaped, text) is not None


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

    Returns `(ids, unsupported)`; `unsupported` is True when any pattern uses
    minimatch syntax this script does not reimplement, so the caller fails closed.
    """
    matched: list[str] = []
    for raw in enabled_models:
        head, sep, tail = raw.rpartition(":")
        pattern = head if sep and tail in THINKING_LEVELS else raw
        if has_unsupported_minimatch_meta(pattern):
            return [], True
        qualified = "/" in pattern
        for full_id in registry_ids:
            target = full_id if qualified else full_id.partition("/")[2]
            if glob_match_scoped(pattern, target) and full_id not in matched:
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
