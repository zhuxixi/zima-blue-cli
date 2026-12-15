#!/usr/bin/env python3
"""Thin cross-platform dispatcher for Antigravity CR batch scripts.

Routes CLI calls to the single source of truth under
``pi/github-code-review-batch/scripts/`` (overridable via
``ZIMA_CR_SCRIPTS_DIR``), and automatically injects Antigravity metadata flags
(``--meta-prefix agy-cr-meta --bot-marker "Generated with Antigravity"``) for
the three marker-aware scripts unless explicitly provided by the caller.

Usage:
  python3 run_cr_script.py <script_name.py> [script_args...]

Exit codes:
  Passes through the target script's exit code verbatim (e.g. 0/1/2 for
  ``trivial_check.py --report``). Dispatcher validation or resolution errors
  write to stderr with a ``run_cr_script:`` prefix and exit 2.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Mapping, Sequence

AGY_META_PREFIX = "agy-cr-meta"
AGY_BOT_MARKER = "Generated with Antigravity"

ALLOWED_SCRIPTS: frozenset[str] = frozenset(
    {
        "apply_suppressions.py",
        "build_review_body.py",
        "compress_diff.py",
        "match_committer_response.py",
        "merge_strategy.py",
        "parse_metadata.py",
        "render_status_report.py",
        "run_tool_layer.py",
        "trivial_check.py",
    }
)

MARKER_SCRIPTS: frozenset[str] = frozenset(
    {
        "build_review_body.py",
        "parse_metadata.py",
        "trivial_check.py",
    }
)


def resolve_scripts_dir(
    env: Mapping[str, str] | None = None,
    anchor: Path | None = None,
) -> Path:
    """Resolve the shared CR scripts directory (env override or repo-relative)."""
    env_map = os.environ if env is None else env
    override = (env_map.get("ZIMA_CR_SCRIPTS_DIR") or "").strip()
    if override:
        return Path(override).expanduser()

    base = Path(__file__).resolve() if anchor is None else Path(anchor).resolve()
    # <repo>/antigravity/skills/github-code-review-batch/scripts/run_cr_script.py
    # parents[0]=scripts, [1]=skill, [2]=skills, [3]=antigravity, [4]=<repo>
    if len(base.parents) < 5:
        raise ValueError(
            "run_cr_script: cannot derive repo root from script path; "
            "set ZIMA_CR_SCRIPTS_DIR to pi/github-code-review-batch/scripts"
        )
    return base.parents[4] / "pi" / "github-code-review-batch" / "scripts"


def _args_before_double_dash(args: Sequence[str]) -> list[str]:
    """Return CLI arguments preceding ``--`` (option-parsing region)."""
    out: list[str] = []
    for arg in args:
        if arg == "--":
            break
        out.append(arg)
    return out


def _has_flag(args: Sequence[str], flag: str) -> bool:
    """True when ``--flag`` or ``--flag=...`` appears before ``--``."""
    prefix = f"{flag}="
    return any(arg == flag or arg.startswith(prefix) for arg in _args_before_double_dash(args))


def build_target_command(
    script_name: str,
    extra_args: Sequence[str],
    scripts_dir: Path,
    python_exe: str = sys.executable,
) -> list[str]:
    """Validate script name and assemble the target subprocess command."""
    if not isinstance(script_name, str) or script_name not in ALLOWED_SCRIPTS:
        raise ValueError(
            f"run_cr_script: unsupported script {script_name!r}; "
            f"allowed: {', '.join(sorted(ALLOWED_SCRIPTS))}"
        )

    target_path = Path(scripts_dir) / script_name
    injected: list[str] = []
    option_region = _args_before_double_dash(extra_args)
    if script_name in MARKER_SCRIPTS and not any(a in ("-h", "--help") for a in option_region):
        if not _has_flag(extra_args, "--meta-prefix"):
            injected.extend(["--meta-prefix", AGY_META_PREFIX])
        if not _has_flag(extra_args, "--bot-marker"):
            injected.extend(["--bot-marker", AGY_BOT_MARKER])

    return [python_exe, str(target_path), *injected, *extra_args]


def main(argv: Sequence[str] | None = None) -> int:
    """Slice raw argv and forward execution to the shared CR script."""
    raw_args = list(sys.argv[1:] if argv is None else argv)
    if not raw_args:
        print(
            "run_cr_script: missing script name. "
            "Usage: run_cr_script.py <script_name.py> [args...]",
            file=sys.stderr,
        )
        return 2

    if raw_args[0] in ("-h", "--help"):
        print(
            "Usage: run_cr_script.py <script_name.py> [args...]\n"
            f"Allowed scripts: {', '.join(sorted(ALLOWED_SCRIPTS))}"
        )
        return 0

    script_name, extra_args = raw_args[0], raw_args[1:]
    try:
        scripts_dir = resolve_scripts_dir()
        cmd = build_target_command(script_name, extra_args, scripts_dir)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2

    target_path = Path(cmd[1])
    if not target_path.is_file():
        print(
            f"run_cr_script: shared script not found at {target_path}; "
            "verify the zima-blue-cli repository checkout or set ZIMA_CR_SCRIPTS_DIR",
            file=sys.stderr,
        )
        return 2

    completed = subprocess.run(cmd, check=False)
    return completed.returncode


if __name__ == "__main__":
    sys.exit(main())
