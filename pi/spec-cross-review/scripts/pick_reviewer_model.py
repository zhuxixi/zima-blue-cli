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
