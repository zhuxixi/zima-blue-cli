#!/usr/bin/env python3
"""Backward-compatible wrapper for zima-blue-cli release helper (#364).

The authoritative release orchestrator now lives at `scripts/release.py`.
This file preserves the legacy CLI contract and module exports for existing
Claude/Pi release skills without breaking callers.

Usage:
    python .claude/skills/release/release_helper.py <version|patch|minor|major> [--dry-run]
    python .claude/skills/release/release_helper.py verify [--ref REF] [--version X.Y.Z]
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_RELEASE_SCRIPT = PROJECT_ROOT / "scripts" / "release.py"


def _load_release_module() -> Any:
    spec = importlib.util.spec_from_file_location("zima_release_core", _RELEASE_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Failed to load release orchestrator: {_RELEASE_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_core = _load_release_module()

# Preserved module-level exports for compatibility.
output_json = _core.output_json
output_error = _core.output_error
parse_bump = _core.parse_bump
generate_changelog = _core.generate_changelog
summarize_entries = _core.summarize_entries
verify = _core.verify


def read_current_version() -> str:
    """Read current package version from pyproject.toml."""
    return _core.read_version_at_ref(PROJECT_ROOT, ref=None)


def get_last_tag() -> str:
    """Return latest reachable v* tag from HEAD."""
    return _core.get_last_tag(PROJECT_ROOT, ref="HEAD")


def main(argv: list[str] | None = None) -> None:
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw and raw[0] in ("check", "verify", "run", "upgrade-local"):
        _core.main(raw)
        return
    if not raw:
        output_error("Usage: release_helper.py <version|patch|minor|major|verify> [--dry-run]")
    _core.main(["bump", *raw])


if __name__ == "__main__":
    main()
