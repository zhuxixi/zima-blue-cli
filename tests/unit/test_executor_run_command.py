"""Real-subprocess tests for PJobExecutor._run_command (#244).

Scenario letters refer to the spec's root-cause table: A = streaming agent,
B = silent agent, C = agent closed stdio but stayed alive.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from zima.execution.executor import PJobExecutor
from zima.execution.history import _is_pid_alive

POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process-group semantics")


class _Stub:
    """Just enough of PJobExecutor for _run_command (which only sets _current_process)."""

    _current_process = None


def _assert_dead(pid: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.05)
    assert not _is_pid_alive(pid), f"pid {pid} survived"


STREAMING = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)\n"
SILENT = "import time\ntime.sleep(30)\n"


def _run_expecting_timeout(
    code: str, timeout: int
) -> tuple[_Stub, subprocess.TimeoutExpired, float]:
    stub = _Stub()
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired) as info:
        PJobExecutor._run_command(
            stub,
            [sys.executable, "-c", code],
            env=dict(os.environ),
            work_dir=str(Path.home()),
            timeout=timeout,
            stdin_file=None,
        )
    return stub, info.value, time.monotonic() - start


def test_scenario_a_streaming_agent_times_out_and_is_killed(monkeypatch):
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    stub, exc, elapsed = _run_expecting_timeout(STREAMING, timeout=1)
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    assert exc.timeout == 1
    assert "tick" in (exc.stdout or "")
    pid = stub._current_process.pid
    assert stub._current_process.poll() is not None  # direct child reaped
    _assert_dead(pid)


def test_scenario_b_silent_agent_times_out_and_is_killed(monkeypatch):
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    stub, exc, elapsed = _run_expecting_timeout(SILENT, timeout=1)
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    assert exc.stdout == ""
    _assert_dead(stub._current_process.pid)


@POSIX_ONLY
def test_scenario_c_closed_stdio_but_alive_times_out(monkeypatch):
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    code = (
        "import os, time\n"
        "print('done', flush=True)\n"
        "os.close(1)\n"
        "os.close(2)\n"
        "time.sleep(30)\n"
    )
    stub, exc, elapsed = _run_expecting_timeout(code, timeout=1)
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    assert exc.stdout == "done\n"
    _assert_dead(stub._current_process.pid)


@POSIX_ONLY
def test_grandchild_is_killed_with_the_tree(monkeypatch):
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    code = (
        "import subprocess, sys, time\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "print('GRANDCHILD', g.pid, flush=True)\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    stub, exc, _ = _run_expecting_timeout(code, timeout=1)
    grandchild = int(
        next(line for line in exc.stdout.splitlines() if line.startswith("GRANDCHILD")).split()[1]
    )
    child_pid = stub._current_process.pid
    try:
        _assert_dead(child_pid)
        _assert_dead(grandchild)
    finally:
        # A failed tree-kill must not leave a 300-s sleeper behind.
        for pid in (child_pid, grandchild):
            if _is_pid_alive(pid):
                os.kill(pid, signal.SIGTERM)


@POSIX_ONLY
def test_dead_child_with_grandchild_holding_stdout_is_tree_killed(monkeypatch):
    """D10 regression: the direct child dies (and becomes a zombie) while a
    grandchild holding stdout keeps the group alive.  The group target must be
    resolved BEFORE poll() reaps the zombie, or the group is never signalled."""
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    code = (
        "import subprocess, sys\n"
        "g = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(300)'])\n"
        "print('GRANDCHILD', g.pid, flush=True)\n"
        "sys.exit(0)\n"
    )
    stub, exc, elapsed = _run_expecting_timeout(code, timeout=1)
    # Windows taskkill /T without /F is refused for console apps, so each
    # Windows timeout costs about +5 s plus two taskkill spawns.
    assert elapsed < 1 + 4 * 0.5 + 6
    child_pid = stub._current_process.pid
    grandchild = int(
        next(line for line in exc.stdout.splitlines() if line.startswith("GRANDCHILD")).split()[1]
    )
    try:
        assert child_pid != grandchild
        _assert_dead(child_pid)
        _assert_dead(grandchild)
    finally:
        # A failed tree-kill must not leave a 300-s sleeper behind.
        for pid in (child_pid, grandchild):
            if _is_pid_alive(pid):
                os.kill(pid, signal.SIGTERM)


@POSIX_ONLY
def test_child_leads_its_own_process_group():
    stub = _Stub()
    rc, out, err, pid = PJobExecutor._run_command(
        stub,
        [sys.executable, "-c", "import os; print(os.getpgrp() == os.getpid())"],
        env=dict(os.environ),
        work_dir=str(Path.home()),
        timeout=10,
        stdin_file=None,
    )
    assert rc == 0 and out.strip() == "True"


def test_unexpected_error_after_popen_kills_the_child(monkeypatch):
    """An unexpected exception after Popen must not leave the agent running
    under execute()'s finally block — the child is reaped before re-raising."""

    def boom(process, emit, deadline):
        raise RuntimeError("boom")

    monkeypatch.setattr("zima.execution.executor._pump_streams", boom)
    stub = _Stub()
    with pytest.raises(RuntimeError, match="boom"):
        PJobExecutor._run_command(
            stub,
            [sys.executable, "-c", "import time; time.sleep(30)"],
            env=dict(os.environ),
            work_dir=str(Path.home()),
            timeout=10,
            stdin_file=None,
        )
    assert stub._current_process.poll() is not None  # direct child reaped
    _assert_dead(stub._current_process.pid)


def test_timeout_zero_means_no_deadline():
    stub = _Stub()
    rc, out, err, pid = PJobExecutor._run_command(
        stub,
        [sys.executable, "-c", "import time; time.sleep(1); print('late', flush=True)"],
        env=dict(os.environ),
        work_dir=str(Path.home()),
        timeout=0,
        stdin_file=None,
    )
    assert (rc, out, err) == (0, "late\n", "")


def test_normal_run_returns_both_streams():
    stub = _Stub()
    rc, out, err, pid = PJobExecutor._run_command(
        stub,
        [
            sys.executable,
            "-c",
            "import sys; print('o', flush=True); print('e', file=sys.stderr, flush=True)",
        ],
        env=dict(os.environ),
        work_dir=str(Path.home()),
        timeout=10,
        stdin_file=None,
    )
    assert rc == 0 and out == "o\n" and err == "e\n" and pid > 0


def test_stdin_file_is_piped_and_closed(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("hello from stdin", encoding="utf-8")
    stub = _Stub()
    rc, out, _, _ = PJobExecutor._run_command(
        stub,
        [sys.executable, "-c", "import sys; print(sys.stdin.read().upper(), end='')"],
        env=dict(os.environ),
        work_dir=str(Path.home()),
        timeout=10,
        stdin_file=prompt,
    )
    assert rc == 0 and out == "HELLO FROM STDIN"
