#!/usr/bin/env python3
"""Extract latest CR metadata JSON from PR review comments.

Input (stdin): JSON output of `gh pr view <PR> --json reviews`.
  Either the full object {"reviews": [...]} (gh-native `submittedAt` key)
  or a stream of {body, submitted_at} records (one per line) as produced by
  the --jq filter. Both key spellings are accepted when ordering by timestamp.

Output (stdout): Latest matching CR metadata JSON object, or {} if not found.
Exit codes:
  0 success (including "no metadata found, output {}")
  2 invalid CLI arguments or stdin not valid JSON
"""

from __future__ import annotations

import argparse
import json
import re
import sys

DEFAULT_META_PREFIX = "pi-cr-meta"
DEFAULT_BOT_MARKER = "Generated with pi-coding-agent"
META_PREFIX_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

PI_MARKER = DEFAULT_BOT_MARKER
META_MARKER = f"<!-- {DEFAULT_META_PREFIX}"
META_RE = re.compile(rf"<!--\s*{re.escape(DEFAULT_META_PREFIX)}\s*\n(.*?)\n\s*-->", re.DOTALL)


def validate_meta_prefix(prefix: str) -> str:
    """Validate an HTML metadata prefix token (fail-closed)."""
    if not isinstance(prefix, str) or not META_PREFIX_RE.match(prefix):
        raise ValueError(
            f"invalid meta prefix {prefix!r}; expected lowercase alphanumeric/hyphen token"
        )
    return prefix


def validate_bot_marker(marker: str) -> str:
    """Validate a single-line bot signature marker (fail-closed)."""
    if not isinstance(marker, str) or not marker.strip() or _CTRL_CHAR_RE.search(marker):
        raise ValueError(f"invalid bot marker {marker!r}; must be non-empty single-line text")
    return marker


def load_reviews(raw: str) -> list[dict]:
    """Accept both {"reviews": [...]} and JSON-Lines from --jq."""
    raw = raw.strip()
    if not raw:
        return []
    # Try whole-document parse first.
    try:
        doc = json.loads(raw)
        if isinstance(doc, dict) and "reviews" in doc:
            return doc["reviews"]
        if isinstance(doc, list):
            return doc
        if isinstance(doc, dict):
            return [doc]
    except json.JSONDecodeError:
        pass
    # Fall back to JSON-Lines.
    out: list[dict] = []
    for line in raw.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def extract_latest_meta(
    reviews: list[dict],
    meta_prefix: str = DEFAULT_META_PREFIX,
    bot_marker: str = DEFAULT_BOT_MARKER,
) -> dict:
    validate_meta_prefix(meta_prefix)
    validate_bot_marker(bot_marker)
    meta_marker = f"<!-- {meta_prefix}"
    meta_re = re.compile(rf"<!--\s*{re.escape(meta_prefix)}\s*\n(.*?)\n\s*-->", re.DOTALL)

    candidates = [
        r
        for r in reviews
        if isinstance(r, dict)
        and isinstance(r.get("body"), str)
        and bot_marker in r["body"]
        and meta_marker in r["body"]
    ]
    if not candidates:
        return {}
    # gh emits `submittedAt` (camelCase) on full `--json reviews` objects; the
    # --jq stream variant renames it to `submitted_at`. Accept both spellings,
    # and coerce missing/null to "" so the stable sort doesn't silently collapse
    # every candidate to an equal key (which would return the OLDEST, not the
    # latest, review).
    candidates.sort(
        key=lambda r: r.get("submittedAt") or r.get("submitted_at") or "",
        reverse=True,
    )
    for review in candidates:
        match = meta_re.search(review["body"])
        if not match:
            continue
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            continue
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--meta-prefix",
        default=DEFAULT_META_PREFIX,
        help=f"HTML metadata comment prefix (default: {DEFAULT_META_PREFIX})",
    )
    parser.add_argument(
        "--bot-marker",
        default=DEFAULT_BOT_MARKER,
        help=f"Bot signature marker required in review body (default: {DEFAULT_BOT_MARKER})",
    )
    args = parser.parse_args(argv)
    try:
        meta_prefix = validate_meta_prefix(args.meta_prefix)
        bot_marker = validate_bot_marker(args.bot_marker)
    except ValueError as exc:
        print(f"parse_metadata: {exc}", file=sys.stderr)
        return 2

    raw = sys.stdin.read()
    try:
        reviews = load_reviews(raw)
    except Exception as exc:
        print(f"parse_metadata: failed to read stdin: {exc}", file=sys.stderr)
        return 2
    meta = extract_latest_meta(reviews, meta_prefix=meta_prefix, bot_marker=bot_marker)
    json.dump(meta, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
