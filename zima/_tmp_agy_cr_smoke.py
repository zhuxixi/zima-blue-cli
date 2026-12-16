"""Temporary smoke-test helper for Antigravity CR verification (DO NOT MERGE)."""

from __future__ import annotations

from pathlib import Path

from zima.execution.history import _is_pid_alive


def read_ratio(path: str, divisor: int) -> float:
    """Read an integer from path and divide by a non-zero divisor."""
    if divisor == 0:
        raise ValueError("divisor must not be zero")
    raw = Path(path).read_text(encoding="utf-8").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"expected integer in {path!r}, got {raw!r}") from exc
    return value / divisor


def is_worker_running(pid: int) -> bool:
    """Check whether a worker PID is alive using zima's cross-platform helper."""
    if pid <= 0:
        return False
    return _is_pid_alive(pid)
