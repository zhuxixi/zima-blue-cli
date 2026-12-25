#!/usr/bin/env python3
"""Compress a unified diff for prompt embedding.

Steps:
  1. Optionally drop test-related files (--filter-tests).
  2. If still too long, keep only +/- hunks plus N lines of context.
  3. If still too long, hard-truncate at --max-len chars (sets diff_truncated).

Input (stdin): unified diff (output of `gh pr diff <PR>`).
Output (stdout): compressed diff.

--meta-file PATH (#120 / #326): also write a coverage-meta JSON sidecar
({diff_truncated, total_files, kept_files, covered_files, dropped_test_files,
truncated_dropped_files, runtime_files, runtime_added_lines, input_chars,
output_chars}) so the status report can surface partial coverage and delta
reviews can deterministically gate Step Δ2a. Omit it to keep the legacy
stdout-only behavior.

Examples:
    gh pr diff 123 | python compress_diff.py --max-len 4000
    gh pr diff 123 | python compress_diff.py --filter-tests --max-len 4000 --meta-file /tmp/meta.json
"""

from __future__ import annotations

import argparse
import json
import re
import sys

from issue_policy import (
    DOC_PATH_RE as DOC_PATH_RE,
)
from issue_policy import (
    TEST_PATH_RE as TEST_PATH_RE,
)
from issue_policy import (
    is_non_runtime_file,
    is_test_path,
)

FILE_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")
HUNK_HEADER_RE = re.compile(r"^@@ ")


def split_files(diff: str) -> list[list[str]]:
    """Return a list of file-blocks (each a list of lines including its header)."""
    files: list[list[str]] = []
    current: list[str] = []
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            if current:
                files.append(current)
            current = [line]
        else:
            if not current:
                # Stray preamble; keep as its own block.
                current = []
            current.append(line)
    if current:
        files.append(current)
    return files


def _block_paths(block: list[str]) -> tuple[str, str] | None:
    """Return the `(a_path, b_path)` pair for a file-block, or None for stray preamble."""
    header = block[0] if block else ""
    m = FILE_HEADER_RE.match(header)
    return (m.group(1), m.group(2)) if m else None


def _block_path(block: list[str]) -> str | None:
    """The 'a/...' path of a file-block, or None for stray preamble."""
    paths = _block_paths(block)
    return paths[0] if paths else None


def _block_is_test(block: list[str]) -> bool:
    paths = _block_paths(block)
    if not paths:
        return False
    return is_test_path(paths[0]) or is_test_path(paths[1])


def _count_added_lines(block: list[str]) -> int:
    """Count added content lines inside a file-block, excluding diff headers."""
    body = block[1:]
    has_hunk = any(HUNK_HEADER_RE.match(line) for line in body)
    if not has_hunk:
        return sum(1 for line in body if line.startswith("+") and not line.startswith("+++ "))

    in_hunk = False
    count = 0
    for line in body:
        if HUNK_HEADER_RE.match(line):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            count += 1
    return count


def _runtime_diff_stats(blocks: list[list[str]]) -> tuple[list[str], int]:
    """Compute changed runtime file paths and total added lines across raw blocks (#326).

    Computed before test filtering and length truncation so Step Δ2a gating
    always reflects the true runtime change scope.
    """
    runtime_files: list[str] = []
    seen: set[str] = set()
    runtime_added_lines = 0

    for block in blocks:
        paths = _block_paths(block)
        if not paths:
            continue
        a_path, b_path = paths
        a_runtime = not is_non_runtime_file(a_path)
        b_runtime = not is_non_runtime_file(b_path)
        if not (a_runtime or b_runtime):
            continue
        canonical = b_path if b_runtime else a_path
        if canonical not in seen:
            seen.add(canonical)
            runtime_files.append(canonical)
        runtime_added_lines += _count_added_lines(block)

    return runtime_files, runtime_added_lines


def keep_hunks_only(diff: str, context_lines: int = 2) -> str:
    """Drop lines that aren't +/-/hunk-header/file-header or within `context_lines`."""
    lines = diff.splitlines()
    n = len(lines)
    keep_idx: set[int] = set()
    for i, line in enumerate(lines):
        if line.startswith("diff --git ") or line.startswith("---") or line.startswith("+++"):
            keep_idx.add(i)
        elif HUNK_HEADER_RE.match(line):
            keep_idx.add(i)
        elif line.startswith(("+", "-")):
            for j in range(max(0, i - context_lines), min(n, i + context_lines + 1)):
                keep_idx.add(j)
    return "\n".join(lines[i] for i in sorted(keep_idx))


def truncate(diff: str, max_len: int) -> str:
    if len(diff) <= max_len:
        return diff
    return diff[:max_len] + "\n... (diff truncated due to length)"


def _block_rank(block: list[str]) -> int:
    """Reorder priority for a file-block (#169): source(0) < test(1) < doc(2)."""
    path = _block_path(block)
    if path is None:
        return 1  # stray preamble stays in the middle
    if DOC_PATH_RE.search(path):
        return 2
    if is_test_path(path):
        return 1
    return 0


def reorder_blocks(blocks: list[list[str]]) -> list[list[str]]:
    """Stable source → test → docs reorder (#169).

    Python's sort is stable, so blocks keep their relative input order within
    each class. This makes alphabetical diffs stop starving core code when the
    budget cuts the tail — docs get eaten first now.
    """
    return sorted(blocks, key=_block_rank)


def compress(
    diff: str,
    *,
    filter_tests: bool,
    max_len: int,
    reorder: bool = True,
) -> tuple[str, dict]:
    """Compress the diff and report coverage meta (#120 / #326).

    Returns (compressed_diff, meta). `meta["diff_truncated"]` is True iff the
    hard char-ceiling cut content — the signal the status report surfaces so the
    scheduler knows coverage was partial rather than a clean PASS.
    """
    blocks = split_files(diff)
    total_files = sum(1 for b in blocks if _block_path(b))
    if reorder:
        blocks = reorder_blocks(blocks)
    runtime_files, runtime_added_lines = _runtime_diff_stats(blocks)

    if filter_tests:
        kept = [b for b in blocks if not _block_is_test(b)]
        dropped_test_files = [p for p in (_block_path(b) for b in blocks) if p and is_test_path(p)]
    else:
        kept = list(blocks)
        dropped_test_files = []
    kept_paths = [p for p in (_block_path(b) for b in kept) if p]

    out = "\n".join(line for b in kept for line in b)
    diff_truncated = False
    if len(out) > max_len:
        out = keep_hunks_only(out, context_lines=2)
    if len(out) > max_len:
        out = truncate(out, max_len)
        diff_truncated = True

    covered = []
    for line in out.splitlines():
        m = FILE_HEADER_RE.match(line)
        if m:
            covered.append(m.group(1))
    covered_set = set(covered)
    truncated_dropped_files = [p for p in kept_paths if p not in covered_set]

    meta = {
        "filter_tests": filter_tests,
        "reordered": bool(reorder),
        "diff_truncated": diff_truncated,
        "total_files": total_files,
        "kept_files": len(kept_paths),
        "covered_files": len(covered_set),
        "dropped_test_files": dropped_test_files,
        "truncated_dropped_files": truncated_dropped_files,
        "runtime_files": runtime_files,
        "runtime_added_lines": runtime_added_lines,
        "input_chars": len(diff),
        "output_chars": len(out),
    }
    return out, meta


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--filter-tests",
        action="store_true",
        help="Drop test-related files (tests/, *_test.py, .spec., etc.)",
    )
    ap.add_argument(
        "--max-len",
        type=int,
        default=4000,
        help="Hard length ceiling in characters (default: 4000)",
    )
    ap.add_argument(
        "--no-reorder",
        action="store_true",
        help="Preserve input file order (default: stable source → test → docs reorder, #169)",
    )
    ap.add_argument(
        "--meta-file",
        metavar="PATH",
        default=None,
        help="Write coverage meta JSON to PATH (#120); omit for legacy behavior",
    )
    args = ap.parse_args()
    diff = sys.stdin.read()
    out, meta = compress(
        diff,
        filter_tests=args.filter_tests,
        max_len=args.max_len,
        reorder=not args.no_reorder,
    )
    sys.stdout.write(out)
    if not out.endswith("\n"):
        sys.stdout.write("\n")
    if args.meta_file:
        with open(args.meta_file, "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False)
            fh.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
