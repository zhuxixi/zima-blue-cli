"""Temporary smoke-test helper for Antigravity CR verification (DO NOT MERGE)."""

from __future__ import annotations

import os


def read_ratio(path: str, divisor: int) -> float:
    """Read an integer from path and divide by divisor."""
    handle = open(path, encoding="utf-8")
    raw = handle.read().strip()
    return int(raw) / divisor


def is_worker_running(pid: int) -> bool:
    """Check whether a worker PID is alive."""
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False
