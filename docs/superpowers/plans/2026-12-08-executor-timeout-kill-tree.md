# Executor Timeout Enforcement + Process-Tree Kill + Partial Usage Ledger — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make `PJob.spec.execution.timeout` actually fire for agent subprocesses (streaming or silent), kill the whole agent process tree, then collect the usage ledger and clean the temp dir with the process already dead, marking the ledger `partial`.

**Architecture:** A new stdlib-only module `zima/execution/process_control.py` owns every signal/`taskkill` side effect behind one `terminate_process()` helper. `executor.py` gains a thread-per-pipe pump (`_pump_streams` → `PumpHandle`) so the deadline governs the *reading* phase, `_run_command` starts the child in its own session and guarantees "tree dead on return/raise", `execute()` reuses the helper in all three terminate sites and passes `partial_reason` to `collect_usage`. Spec: `docs/superpowers/specs/2026-12-08-executor-timeout-kill-tree-design.md`.

**Tech Stack:** Python 3.10+ stdlib (`subprocess`, `signal`, `os`, `threading`, `queue`, `time`, `dataclasses`), pytest, `unittest.mock`. No new dependencies.

## Global Constraints

- Spec §6.1: `terminate_process(process, *, grace_seconds: Optional[float] = None, tree: bool = True) -> str`; returns exactly `"exited"` / `"terminated"` / `"killed"`; never raises for `LookupError` / `OSError` / `subprocess.TimeoutExpired`; `grace_seconds=None` resolves `TERMINATE_GRACE_SECONDS` **at call time**.
- Spec §6.1: module only does `import signal`; `signal.SIGTERM` / `signal.SIGKILL` are referenced **only inside POSIX branches**; never `from signal import SIGKILL` at module top (Windows Python lacks it). `sys.platform` is read at call time (never `from sys import platform`).
- Spec §6.1: never signal our own process group — `_posix_target` falls back to `("pid", pid)` when `os.getpgid(pid) == os.getpgrp()`.
- Spec §6.1: Windows `taskkill` argv is exactly `["taskkill", "/T", "/PID", str(pid)]` and `["taskkill", "/F", "/T", "/PID", str(pid)]`.
- Spec D7: `_run_command` keeps its contract — returns `(returncode, stdout, stderr, pid)` or raises `subprocess.TimeoutExpired(command, timeout, output=<str>, stderr=<str>)`.
- Spec D4/D8: collected usage payload always carries `"partial": bool`; `"partial_reason"` only when partial; the failed shape `{"collected": False, "reason": ...}` gains **no** keys. `partial_reason ∈ {"timeout", "cancelled"}`.
- Spec §4: process liveness is checked only through `zima.execution.history._is_pid_alive`; tests never call `os.kill(pid, 0)` directly.
- Spec §8: every `monkeypatch.setattr` of a POSIX-only attribute (`os.getpgid`, `os.getpgrp`, `os.killpg`, `signal.SIGKILL`) passes `raising=False` so unit tests pass on `windows-latest` too. Real-signal tests use `pytest.mark.skipif(sys.platform == "win32", reason=...)`.
- Real subprocesses in tests are started with `[sys.executable, "-c", <code>]` (never `bash -c`); deadlines keep ≥ 5× margin.
- Repo conventions: Black line length 100, ruff clean, Google-style docstrings, English comments and commit messages, `type(scope): description` commits; `git add <file>` by name (never `-A`); files kebab-case.
- CI gates that must stay green (`.github/workflows/integration-test.yml` L62/L65/L68/L109): `uv run ruff check zima/ tests/ scripts/`, `uv run black --check zima/ tests/ scripts/ --line-length 100`, `uv run lint-imports`, `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60`.
- Work only inside the worktree `/home/elling/git-repo/github/zima-blue-cli/.pi/worktrees/issue-244-executor-timeout-kill-tree-partial-usage`; run every command with `uv run --project <that path>` or from inside it. Never touch the main checkout.

---

### Task 1: `process_control.terminate_process()` and helpers (A1)

**Files:**
- Create: `zima/execution/process_control.py`
- Test: `tests/unit/test_process_control.py`

**Interfaces:**
- Consumes: nothing.
- Produces: `TERMINATE_GRACE_SECONDS: float = 5.0`; `OUTCOME_EXITED = "exited"`, `OUTCOME_TERMINATED = "terminated"`, `OUTCOME_KILLED = "killed"`; `terminate_process(process: subprocess.Popen, *, grace_seconds: Optional[float] = None, tree: bool = True) -> str`; module-level `_posix_target(pid: int, tree: bool) -> tuple[str, int]`, `_group_gone(pgid: int) -> bool`, `_wait_group_gone(pgid: int, timeout: float) -> bool`, `_windows_taskkill(pid: int, *, force: bool) -> None`, `_signal(target: tuple[str, int], sig: int) -> bool`, `_wait(process, timeout: float) -> bool`.

- [ ] **Step 1: Write the failing tests**

Create `tests/unit/test_process_control.py`:

```python
"""Unit tests for zima.execution.process_control (#244).

Every test drives terminate_process() with a FakeProcess and monkeypatched
os/signal/subprocess entry points; no real process is ever signalled, so the
whole file also passes on windows-latest.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys

import pytest

from zima.execution import process_control
from zima.execution.process_control import (
    OUTCOME_EXITED,
    OUTCOME_KILLED,
    OUTCOME_TERMINATED,
    _group_gone,
    _posix_target,
    _signal,
    _wait,
    _wait_group_gone,
    _windows_taskkill,
    terminate_process,
)

PID = 4242
PGID = 4242  # start_new_session=True makes pgid == pid


def _raising(exc):
    """Return a callable that raises ``exc`` regardless of arguments."""

    def fn(*args):
        raise exc

    return fn


class FakeProcess:
    """Minimal Popen stand-in: records calls, exits only when a fake signal says so."""

    def __init__(self, *, alive: bool = True) -> None:
        self.pid = PID
        self.alive = alive
        self.calls: list = []

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.calls.append("terminate")
        self.alive = False

    def kill(self):
        self.calls.append("kill")
        self.alive = False

    def wait(self, timeout=None):
        self.calls.append(("wait", timeout))
        if self.alive:
            raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
        return 0


class KillpgRecorder:
    """Replacement for os.killpg that applies signals to a FakeProcess."""

    def __init__(self, proc: FakeProcess, *, obey_sigterm: bool = True, gone_after_sigkill=True):
        self.proc = proc
        self.obey_sigterm = obey_sigterm
        self.gone_after_sigkill = gone_after_sigkill
        self.calls: list[tuple[int, int]] = []
        self.group_alive = proc.alive

    def __call__(self, pgid, sig):
        self.calls.append((pgid, sig))
        if sig == 0:
            if not self.group_alive:
                raise ProcessLookupError(pgid)
            return
        if sig == int(getattr(signal, "SIGTERM", 15)) and self.obey_sigterm:
            self.proc.alive = False
            self.group_alive = False
        if sig == int(getattr(signal, "SIGKILL", 9)) and self.gone_after_sigkill:
            self.proc.alive = False
            self.group_alive = False


@pytest.fixture
def posix(monkeypatch):
    """Force the POSIX branch with fake os.getpgid/getpgrp/killpg/kill (raising=False)."""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "getpgid", lambda pid: PGID, raising=False)
    monkeypatch.setattr(os, "getpgrp", lambda: 99999, raising=False)
    monkeypatch.setattr(os, "killpg", lambda pgid, sig: None, raising=False)
    monkeypatch.setattr(os, "kill", lambda pid, sig: None, raising=False)
    monkeypatch.setattr(signal, "SIGKILL", 9, raising=False)
    monkeypatch.setattr(signal, "SIGTERM", 15, raising=False)
    monkeypatch.setattr(process_control.time, "sleep", lambda s: None)
    return monkeypatch


# --- pure helpers ---------------------------------------------------------


def test_posix_target_group_when_child_leads_own_group(posix):
    assert _posix_target(PID, tree=True) == ("pgid", PGID)


def test_posix_target_falls_back_to_pid_for_our_own_group(posix):
    monkeypatch = posix
    monkeypatch.setattr(os, "getpgrp", lambda: PGID, raising=False)
    assert _posix_target(PID, tree=True) == ("pid", PID)


def test_posix_target_pid_when_tree_disabled(posix):
    assert _posix_target(PID, tree=False) == ("pid", PID)


def test_posix_target_pid_when_getpgid_fails(posix):
    posix.setattr(os, "getpgid", _raising(ProcessLookupError(pid)), raising=False)
    assert _posix_target(PID, tree=True) == ("pid", PID)


@pytest.mark.parametrize(
    "exc, expected",
    [(ProcessLookupError(PGID), True), (PermissionError(PGID), False), (None, False)],
)
def test_group_gone_semantics(posix, exc, expected):
    def killpg(pgid, sig):
        if exc is not None:
            raise exc

    posix.setattr(os, "killpg", killpg, raising=False)
    assert _group_gone(PGID) is expected


def test_wait_group_gone_polls_until_gone(posix):
    sleeps: list[float] = []
    posix.setattr(process_control.time, "sleep", lambda s: sleeps.append(s), raising=False)
    posix.setattr(process_control, "_group_gone", lambda pgid: next(answer), raising=False)
    answer = iter([False, False, True])
    assert _wait_group_gone(PGID, timeout=5.0) is True
    assert len(sleeps) == 2


def test_wait_group_gone_times_out(posix):
    posix.setattr(process_control, "_group_gone", lambda pgid: False, raising=False)
    assert _wait_group_gone(PGID, timeout=0.0) is False


def test_signal_returns_false_when_target_is_gone(posix):
    posix.setattr(os, "kill", _raising(ProcessLookupError(pid)), raising=False)
    assert _signal(("pid", PID), signal.SIGTERM) is False


def test_wait_swallows_timeout_expired():
    assert _wait(FakeProcess(alive=True), timeout=0.01) is False
    assert _wait(FakeProcess(alive=False), timeout=0.01) is True


# --- terminate_process: POSIX ---------------------------------------------


def test_already_exited_and_group_gone_returns_exited_without_signals(posix):
    proc = FakeProcess(alive=False)
    rec = KillpgRecorder(proc)
    posix.setattr(os, "killpg", rec, raising=False)
    assert terminate_process(proc) == OUTCOME_EXITED
    assert all(sig == 0 for _, sig in rec.calls)  # only the signal-0 probe


def test_posix_tree_graceful_termination(posix):
    proc = FakeProcess(alive=True)
    rec = KillpgRecorder(proc, obey_sigterm=True)
    posix.setattr(os, "killpg", rec, raising=False)
    assert terminate_process(proc) == OUTCOME_TERMINATED
    assert (PGID, signal.SIGTERM) in rec.calls
    assert (PGID, signal.SIGKILL) not in rec.calls
    assert ("wait", process_control.TERMINATE_GRACE_SECONDS) in proc.calls


def test_posix_tree_escalates_to_sigkill(posix):
    proc = FakeProcess(alive=True)
    rec = KillpgRecorder(proc, obey_sigterm=False)
    posix.setattr(os, "killpg", rec, raising=False)
    assert terminate_process(proc) == OUTCOME_KILLED
    sigs = [sig for _, sig in rec.calls if sig != 0]
    assert sigs == [signal.SIGTERM, signal.SIGKILL]


def test_child_exited_but_group_alive_still_signals_group(posix):
    """R1-D5: direct child gone, descendants still hold the group -> no 'exited' shortcut."""
    proc = FakeProcess(alive=False)
    sigs: list[int] = []
    group_alive = [True]  # a grandchild keeps the group alive

    def killpg(pgid, sig):
        if sig == 0:
            if not group_alive[0]:
                raise ProcessLookupError(pgid)
            return
        sigs.append(sig)
        if sig == signal.SIGKILL:
            group_alive[0] = False  # the grandchild ignores SIGTERM, not SIGKILL

    posix.setattr(os, "killpg", killpg, raising=False)
    assert terminate_process(proc, grace_seconds=0.01) == OUTCOME_KILLED
    assert sigs == [signal.SIGTERM, signal.SIGKILL]


def test_same_group_falls_back_to_single_pid(posix):
    posix.setattr(os, "getpgrp", lambda: PGID, raising=False)
    kills: list[tuple[int, int]] = []
    proc = FakeProcess(alive=True)

    def kill(pid, sig):
        kills.append((pid, sig))
        proc.alive = False

    posix.setattr(os, "kill", kill, raising=False)
    assert terminate_process(proc) == OUTCOME_TERMINATED
    assert kills == [(PID, signal.SIGTERM)]


def test_grace_seconds_none_resolves_constant_at_call_time(posix):
    proc = FakeProcess(alive=True)
    rec = KillpgRecorder(proc)
    posix.setattr(os, "killpg", rec, raising=False)
    posix.setattr(process_control, "TERMINATE_GRACE_SECONDS", 0.25)
    terminate_process(proc)
    assert ("wait", 0.25) in proc.calls


def test_explicit_grace_seconds_is_used(posix):
    proc = FakeProcess(alive=True)
    rec = KillpgRecorder(proc)
    posix.setattr(os, "killpg", rec, raising=False)
    terminate_process(proc, grace_seconds=0.5)
    assert ("wait", 0.5) in proc.calls


def test_tree_false_uses_single_pid_sigterm(posix):
    proc = FakeProcess(alive=True)
    kills: list[tuple[int, int]] = []

    def kill(pid, sig):
        kills.append((pid, sig))
        proc.alive = False

    posix.setattr(os, "kill", kill, raising=False)
    assert terminate_process(proc, tree=False) == OUTCOME_TERMINATED
    assert kills == [(PID, signal.SIGTERM)]


# --- terminate_process: Windows -------------------------------------------


@pytest.fixture
def win32(monkeypatch):
    """Force the Windows branch and record every taskkill argv; ``state["hook"]`` may react."""
    monkeypatch.setattr(sys, "platform", "win32")
    state = {"calls": [], "hook": None}

    def fake_run(argv, capture_output, check):
        state["calls"].append(list(argv))
        if state["hook"] is not None:
            state["hook"](list(argv))

    monkeypatch.setattr(process_control.subprocess, "run", fake_run)
    return state


def test_windows_already_exited(win32):
    assert terminate_process(FakeProcess(alive=False)) == OUTCOME_EXITED
    assert win32["calls"] == []


def test_windows_tree_taskkill_graceful(win32):
    proc = FakeProcess(alive=True)
    win32["hook"] = lambda argv: setattr(proc, "alive", False)  # graceful taskkill worked
    assert terminate_process(proc) == OUTCOME_TERMINATED
    assert win32["calls"] == [["taskkill", "/T", "/PID", str(PID)]]


def test_windows_tree_taskkill_force_sequence(win32):
    proc = FakeProcess(alive=True)  # ignores the graceful taskkill
    win32["hook"] = lambda argv: setattr(proc, "alive", "/F" in argv)
    assert terminate_process(proc, grace_seconds=0.1) == OUTCOME_KILLED
    assert win32["calls"] == [
        ["taskkill", "/T", "/PID", str(PID)],
        ["taskkill", "/F", "/T", "/PID", str(PID)],
    ]


def test_windows_tree_false_uses_terminate_then_kill(win32):
    proc = FakeProcess(alive=True)
    proc.terminate = lambda: proc.calls.append("terminate")  # does not kill it
    assert terminate_process(proc, tree=False, grace_seconds=0.1) == OUTCOME_KILLED
    assert "terminate" in proc.calls and "kill" in proc.calls
    assert proc.calls.index("kill") > proc.calls.index("terminate")
    assert win32["calls"] == []


def test_windows_taskkill_argv_and_swallows_oserror(monkeypatch):
    seen: list[list[str]] = []

    def fake_run(argv, capture_output, check):
        seen.append(list(argv))
        raise OSError("no taskkill")

    from zima.execution import process_control as pc

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    _windows_taskkill(PID, force=False)
    _windows_taskkill(PID, force=True)
    assert seen == [["taskkill", "/T", "/PID", str(PID)], ["taskkill", "/F", "/T", "/PID", str(PID)]]


def test_never_raises_when_signal_raises_oserror(posix):
    proc = FakeProcess(alive=True)
    posix.setattr(os, "getpgid", lambda pid: PGID, raising=False)
    posix.setattr(os, "killpg", _raising(OSError("boom")), raising=False)
    # group probe raises OSError -> treated as alive; signalling fails -> falls through to kill
    assert terminate_process(proc, grace_seconds=0.01) == OUTCOME_KILLED
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `uv run --project <WT> pytest tests/unit/test_process_control.py -q`
Expected: collection error `ModuleNotFoundError: No module named 'zima.execution.process_control'`.

- [ ] **Step 3: Write `zima/execution/process_control.py`**

```python
"""Process termination helpers shared by the executor (#244).

Single home for the terminate -> wait(grace) -> kill chain that used to be
duplicated in ``PJobExecutor`` (the KeyboardInterrupt branch and ``cancel()``)
and that the timeout path now shares.

Side effects (signals, ``taskkill``) live only in :func:`terminate_process`,
:func:`_group_gone`, :func:`_wait_group_gone` and :func:`_windows_taskkill`;
every other helper is pure so it can be unit-tested with fakes.

Contract: :func:`terminate_process` never raises for process-lifecycle
errors (``LookupError`` / ``OSError`` / ``subprocess.TimeoutExpired``) -- a
lost race with an exiting process is reported through the return value.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from typing import Optional, Tuple

#: Default grace period between the graceful signal and the force kill.
TERMINATE_GRACE_SECONDS: float = 5.0

#: Poll interval while waiting for a process group to disappear.
_GROUP_POLL_SECONDS: float = 0.1

OUTCOME_EXITED = "exited"
OUTCOME_TERMINATED = "terminated"
OUTCOME_KILLED = "killed"


def _posix_target(pid: int, tree: bool) -> Tuple[str, int]:
    """Return ``("pgid", pgid)`` when the whole group may be signalled, else ``("pid", pid)``.

    A group target is only used when the child leads its own process group
    (``Popen(start_new_session=True)``).  We never signal our own group.
    """
    if not tree:
        return "pid", pid
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, OSError):
        return "pid", pid
    if pgid == os.getpgrp():
        return "pid", pid
    return "pgid", pgid


def _group_gone(pgid: int) -> bool:
    """Return True when no process remains in group ``pgid`` (signal-0 probe)."""
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        # Alive but not signalable (EPERM): treat as still alive.
        return False
    return False


def _wait_group_gone(pgid: int, timeout: float) -> bool:
    """Poll until group ``pgid`` is gone or ``timeout`` elapses; True if gone."""
    deadline = time.monotonic() + timeout
    while True:
        if _group_gone(pgid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_GROUP_POLL_SECONDS, remaining))


def _signal(target: Tuple[str, int], sig: int) -> bool:
    """Send ``sig`` to a ``_posix_target`` result; False if the target is already gone."""
    kind, value = target
    try:
        if kind == "pgid":
            os.killpg(value, sig)
        else:
            os.kill(value, sig)
    except ProcessLookupError:
        return False
    except OSError:
        return False
    return True


def _wait(process: subprocess.Popen, timeout: float) -> bool:
    """Wait for ``process`` to exit; True if it did, False on timeout. Never raises."""
    try:
        process.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        return False
    except OSError:
        return True


def _windows_taskkill(pid: int, *, force: bool) -> None:
    """Run ``taskkill /T`` (optionally ``/F``) against ``pid``. Never raises."""
    argv = ["taskkill", "/T", "/PID", str(pid)]
    if force:
        argv.insert(1, "/F")
    try:
        subprocess.run(argv, capture_output=True, check=False)
    except OSError:
        pass


def _wait_exit(
    process: subprocess.Popen, pgid: int, grace: float, child_alive: bool
) -> bool:
    """Wait for the direct child (if alive) and its group within one grace budget."""
    deadline = time.monotonic() + grace
    if child_alive and not _wait(process, max(0.0, deadline - time.monotonic())):
        return False
    return _wait_group_gone(pgid, max(0.0, deadline - time.monotonic()))


def terminate_process(
    process: subprocess.Popen,
    *,
    grace_seconds: Optional[float] = None,
    tree: bool = True,
) -> str:
    """Terminate ``process`` -- and with ``tree=True`` its whole process tree.

    Chain: graceful signal -> wait up to ``grace_seconds`` -> force kill -> wait again.
    ``grace_seconds=None`` resolves :data:`TERMINATE_GRACE_SECONDS` at call time
    (so tests can monkeypatch the constant).

    Args:
        process: The ``Popen`` to terminate. ``tree=True`` requires the child to have
            been started with ``start_new_session=True`` on POSIX.
        grace_seconds: Seconds to wait after each signal before escalating.
        tree: Signal the whole process group (POSIX) / run ``taskkill /T`` (Windows).

    Returns:
        ``"exited"`` if nothing had to be signalled, ``"terminated"`` if the graceful
        signal sufficed, ``"killed"`` if the force kill was needed.
    """
    grace = TERMINATE_GRACE_SECONDS if grace_seconds is None else grace_seconds
    pid = process.pid
    child_alive = process.poll() is None

    if sys.platform == "win32":
        if not child_alive:
            # taskkill /T enumerates children through their parent; with the parent
            # gone there is nothing left to walk.
            return OUTCOME_EXITED
        if tree:
            _windows_taskkill(pid, force=False)
        else:
            try:
                process.terminate()
            except OSError:
                pass
        if _wait(process, grace):
            return OUTCOME_TERMINATED
        if tree:
            _windows_taskkill(pid, force=True)
        else:
            try:
                process.kill()
            except OSError:
                pass
        _wait(process, grace)
        return OUTCOME_KILLED

    kind, target = _posix_target(pid, tree)
    if kind == "pgid":
        if not child_alive and _group_gone(target):
            return OUTCOME_EXITED
        if not _signal(target, signal.SIGTERM) and _group_gone(target):
            return OUTCOME_EXITED
        if _wait_exit(process, target, grace, child_alive):
            return OUTCOME_TERMINATED
        _signal(target, signal.SIGKILL)
        _wait_exit(process, target, grace, child_alive)
        return OUTCOME_KILLED

    if not child_alive:
        return OUTCOME_EXITED
    if _signal(target, signal.SIGTERM):
        if _wait(process, grace):
            return OUTCOME_TERMINATED
    elif process.poll() is not None:
        return OUTCOME_EXITED
    _signal(target, signal.SIGKILL)
    _wait(process, grace)
    return OUTCOME_KILLED
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `uv run --project <WT> pytest tests/unit/test_process_control.py -q`
Expected: all pass (≈ 25 tests).

- [ ] **Step 5: Lint and commit**

```bash
uv run --project <WT> ruff check zima/execution/process_control.py tests/unit/test_process_control.py
uv run --project <WT> black zima/execution/process_control.py tests/unit/test_process_control.py --line-length 100
git -C <WT> add zima/execution/process_control.py tests/unit/test_process_control.py
git -C <WT> commit -m "feat(executor): process_control.terminate_process — shared terminate/kill-tree helper (#244)"
```

---

### Task 2: Usage ledger `partial` flag (A5, part of A8)

**Files:**
- Modify: `zima/execution/usage_collector.py` (`collect_usage`, `format_usage_line`)
- Modify: `docs/superpowers/specs/2026-09-14-usage-ledger-design.md` (§5.2 落盘数据形状, §5.3 展示形状)
- Test: `tests/unit/test_usage_collector.py` (append)

**Interfaces:**
- Consumes: nothing.
- Produces: `collect_usage(session_dir: Optional[Path], agent_type: str = "pi", *, partial_reason: Optional[str] = None) -> dict`; collected payload gains `"partial": bool` and (only when partial) `"partial_reason": str`; `format_usage_line` appends `  ·  partial (<reason>)` when partial.

- [ ] **Step 1: Write the failing tests** — append to `tests/unit/test_usage_collector.py` (inside the existing module; reuse its helpers for writing a session file — look for the existing test `test_collects_parent_and_children_from_session_dir` and copy its session-file setup verbatim into a small helper `_write_one_assistant_message(session_dir)`):

```python
class TestPartialFlag:
    """#244: ledgers collected after zima terminated the agent are marked partial."""

    @staticmethod
    def _session_dir_with_one_message(tmp_path):
        session_dir = tmp_path / "pi-sessions"
        session_dir.mkdir()
        (session_dir / "s.jsonl").write_text(
            json.dumps(
                {
                    "type": "message",
                    "message": {
                        "role": "assistant",
                        "provider": "fake",
                        "model": "fake",
                        "usage": {
                            "input": 120,
                            "output": 30,
                            "cacheRead": 0,
                            "cacheWrite": 0,
                            "totalTokens": 150,
                            "cost": {"total": 0.0001},
                        },
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        return session_dir

    def test_partial_reason_adds_flag_and_reason(self, tmp_path):
        usage = collect_usage(self._session_dir_with_one_message(tmp_path), partial_reason="timeout")
        assert usage["collected"] is True
        assert usage["partial"] is True
        assert usage["partial_reason"] == "timeout"
        assert usage["totals"]["total_tokens"] == 150

    def test_cancelled_reason_is_accepted(self, tmp_path):
        usage = collect_usage(self._session_dir_with_one_message(tmp_path), partial_reason="cancelled")
        assert usage["partial"] is True and usage["partial_reason"] == "cancelled"

    def test_default_is_not_partial_and_has_no_reason_key(self, tmp_path):
        usage = collect_usage(self._session_dir_with_one_message(tmp_path))
        assert usage["partial"] is False
        assert "partial_reason" not in usage

    @pytest.mark.parametrize(
        "call, reason",
        [
            (lambda d: collect_usage(None), "no_session_dir"),
            (lambda d: collect_usage(d / "absent"), "no_session_dir"),
            (lambda d: collect_usage(d / "empty-dir"), "empty"),
            (lambda d: collect_usage(d, agent_type="claude"), "unsupported_agent_type"),
        ],
    )
    def test_failed_shapes_gain_no_partial_key(self, tmp_path, call, reason):
        (tmp_path / "empty-dir").mkdir()
        usage = call(tmp_path)
        assert usage == {"collected": False, "reason": reason}

    def test_parse_error_shape_has_no_partial_key(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            "zima.execution.usage_collector.merge_usage", lambda p, c: 1 / 0
        )
        usage = collect_usage(self._session_dir_with_one_message(tmp_path), partial_reason="timeout")
        assert usage == {"collected": False, "reason": "parse_error"}

    def test_format_usage_line_renders_partial_with_reason(self):
        usage = {
            "collected": True,
            "partial": True,
            "partial_reason": "timeout",
            "totals": {"input": 120, "output": 30, "total_tokens": 150, "cost_usd": 0.0001},
            "by_role": {"parent": {"total_tokens": 150}},
        }
        line = format_usage_line(usage)
        assert line.startswith("Usage:")
        assert line.endswith("  ·  partial (timeout)")

    def test_format_usage_line_partial_without_reason_falls_back(self):
        usage = {"collected": True, "partial": True, "totals": {}, "by_role": {}}
        assert format_usage_line(usage).endswith("  ·  partial (terminated)")

    def test_format_usage_line_legacy_record_without_partial_key_is_unchanged(self):
        usage = {
            "collected": True,
            "totals": {"input": 120, "output": 30, "total_tokens": 150, "cost_usd": 0.0001},
            "by_role": {"parent": {"total_tokens": 150}},
        }
        assert "partial" not in format_usage_line(usage)
```

(Ensure `import json` and `import pytest` already exist at the top of the test module — they do in the current file; keep `collect_usage` / `format_usage_line` imports as they are.)

- [ ] **Step 2: Run to verify failure**

Run: `uv run --project <WT> pytest tests/unit/test_usage_collector.py -q -k PartialFlag`
Expected: FAIL — `TypeError: collect_usage() got an unexpected keyword argument 'partial_reason'`.

- [ ] **Step 3: Implement**

In `zima/execution/usage_collector.py`:

```python
def collect_usage(
    session_dir: Optional[Path],
    agent_type: str = "pi",
    *,
    partial_reason: Optional[str] = None,
) -> dict:
```

Update the docstring `Args:` with:

```
        partial_reason: Set when zima itself terminated the agent before this
            collection (``"timeout"`` or ``"cancelled"``). The collected payload then
            carries ``partial: True`` and ``partial_reason``; the failed shape never
            gains these keys.
```

and replace the tail of the `try` block:

```python
        merged = merge_usage(parent, children)

        if merged["totals"]["total_tokens"] <= 0:
            return {"collected": False, "reason": "empty"}
        merged["partial"] = partial_reason is not None
        if partial_reason is not None:
            merged["partial_reason"] = partial_reason
        return merged
```

In `format_usage_line`, after computing `cost = _safe_float(totals.get("cost_usd"))`, add:

```python
    partial_note = ""
    if usage.get("partial"):
        partial_note = f"  ·  partial ({usage.get('partial_reason') or 'terminated'})"
```

and change the return to:

```python
    return (
        f"Usage:  in {_human_count(totals.get('input'))}"
        f" / out {_human_count(totals.get('output'))}"
        f"  ·  est. ${cost:.2f}"
        f"  ·  parent {parent_pct}% / children {child_pct}%"
        f"{partial_note}"
    )
```

Update `format_usage_line`'s docstring first line to: `"""Render one human-readable usage summary line (with an optional partial note)."""`

Then update the #213 design document `docs/superpowers/specs/2026-09-14-usage-ledger-design.md`: in §5.2 after the success JSON block add the paragraph

```markdown
**增量（#244）**：当 zima 自己终止了 agent（超时 / 取消）后再采集，账本额外带 `"partial": true` 与 `"partial_reason": "timeout" | "cancelled"`；正常完成的记录带 `"partial": false`，不带 `partial_reason`。失败形态 `{"collected": false, "reason": ...}` 不含这两个键。
```

and in §5.3's list of line shapes append

```markdown
（被 zima 终止）  Usage:  in 150 / out 30  ·  est. $0.00  ·  parent 100% / children 0%  ·  partial (timeout)
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run --project <WT> pytest tests/unit/test_usage_collector.py -q`
Expected: all pass (existing + 10 new).

- [ ] **Step 5: Lint and commit**

```bash
uv run --project <WT> ruff check zima/execution/usage_collector.py tests/unit/test_usage_collector.py
uv run --project <WT> black zima/execution/usage_collector.py tests/unit/test_usage_collector.py --line-length 100
git -C <WT> add zima/execution/usage_collector.py tests/unit/test_usage_collector.py docs/superpowers/specs/2026-09-14-usage-ledger-design.md
git -C <WT> commit -m "feat(observability): mark usage ledger partial when zima terminated the agent (#244)"
```

---

### Task 3: Pump with deadline — `PumpHandle`, `_pump_streams`, `drain_streams`, `_remaining`, `_console_emit` (A2, part of A8)

**Files:**
- Modify: `zima/execution/executor.py` (module-level additions near the `ExecutionResult` dataclass, after it; add imports `import queue`, `import threading`, `import time`, `from typing import Callable, Optional` and `from zima.execution.process_control import terminate_process`)
- Modify: `CLAUDE.md` and `AGENTS.md` (section `### Daemon / Subprocess Patterns`)
- Test: `tests/unit/test_executor_pump.py`

**Interfaces:**
- Consumes: Task 1 `terminate_process` (import only; used by Tasks 4–5).
- Produces:
  - `PumpHandle` frozen dataclass: `timed_out: bool`, `readers: tuple[threading.Thread, ...]`, `queue: "queue.Queue[tuple[str, Optional[str]]]"`.
  - `_pump_streams(process: subprocess.Popen, emit: Callable[[str, str], None], deadline: Optional[float]) -> PumpHandle`
  - `drain_streams(handle: PumpHandle, emit: Callable[[str, str], None], *, settle_seconds: float = 1.0) -> None`
  - `_remaining(deadline: Optional[float]) -> Optional[float]`
  - `_console_emit(tag: str, line: str, sinks: dict) -> None`

- [ ] **Step 1: Write the failing tests** — create `tests/unit/test_executor_pump.py`:

```python
"""Unit tests for the deadline-aware stdout/stderr pump in executor.py (#244).

Real but tiny subprocesses are used ([sys.executable, "-c", ...]); every deadline
keeps a >= 5x margin so the file is stable on slow CI runners and on Windows.
"""

from __future__ import annotations

import queue
import subprocess
import sys
import time
from collections import Counter

from zima.execution.executor import (
    PumpHandle,
    _console_emit,
    _pump_streams,
    _remaining,
    drain_streams,
)


def _spawn(code: str) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )


def _reap(proc: subprocess.Popen) -> None:
    proc.kill()
    proc.wait(timeout=5)
    for stream in (proc.stdout, proc.stderr):
        if stream:
            stream.close()


def test_both_streams_eof_before_deadline_returns_not_timed_out_in_per_stream_order():
    proc = _spawn(
        "import sys\n"
        "print('a', flush=True)\n"
        "print('b', file=sys.stderr, flush=True)\n"
        "print('c', flush=True)\n"
    )
    try:
        emitted: list[tuple[str, str]] = []
        handle = _pump_streams(
            proc, lambda tag, line: emitted.append((tag, line)), time.monotonic() + 10
        )
        assert handle.timed_out is False
        assert len(handle.readers) == 2
        # Contract: per-stream order is preserved; cross-stream order depends on
        # the two reader threads' scheduling, so only compare per-stream order
        # and the exact multiset of (tag, line) pairs.
        assert [line for tag, line in emitted if tag == "stdout"] == ["a\n", "c\n"]
        assert [line for tag, line in emitted if tag == "stderr"] == ["b\n"]
        assert Counter(emitted) == Counter(
            [("stdout", "a\n"), ("stderr", "b\n"), ("stdout", "c\n")]
        )
        assert proc.wait(timeout=5) == 0
    finally:
        _reap(proc)


def test_streaming_past_deadline_times_out():
    proc = _spawn(
        "import time\n"
        "while True:\n"
        "    print('tick', flush=True)\n"
        "    time.sleep(0.05)\n"
    )
    try:
        emitted: list[tuple[str, str]] = []
        start = time.monotonic()
        handle = _pump_streams(proc, lambda tag, line: emitted.append((tag, line)), start + 0.5)
        elapsed = time.monotonic() - start
        assert handle.timed_out is True
        assert elapsed < 4.0
        assert any(line == "tick\n" for _, line in emitted)
    finally:
        _reap(proc)


def test_silent_past_deadline_times_out():
    proc = _spawn("import time\ntime.sleep(30)\n")
    try:
        start = time.monotonic()
        handle = _pump_streams(proc, lambda tag, line: None, start + 0.5)
        assert handle.timed_out is True
        assert time.monotonic() - start < 4.0
    finally:
        _reap(proc)


def test_large_stderr_while_stdout_open_does_not_deadlock():
    # 200 KB on stderr exceeds the pipe buffer; sequential reading would deadlock.
    proc = _spawn(
        "import sys\n"
        "sys.stderr.write('x' * 200_000)\n"
        "sys.stderr.flush()\n"
        "print('done', flush=True)\n"
    )
    try:
        emitted: list[tuple[str, str]] = []
        handle = _pump_streams(proc, lambda tag, line: emitted.append((tag, line)), time.monotonic() + 10)
        assert handle.timed_out is False
        assert sum(len(line) for tag, line in emitted if tag == "stderr") == 200_000
        assert ("stdout", "done\n") in emitted
        assert proc.wait(timeout=5) == 0
    finally:
        _reap(proc)


def test_no_deadline_blocks_until_both_eof():
    proc = _spawn("import time\nprint('later', flush=True)\ntime.sleep(0.3)\nprint('end', flush=True)\n")
    try:
        emitted: list[tuple[str, str]] = []
        handle = _pump_streams(proc, lambda tag, line: emitted.append((tag, line)), None)
        assert handle.timed_out is False
        assert emitted == [("stdout", "later\n"), ("stdout", "end\n")]
    finally:
        _reap(proc)


class _FakeThread:
    def __init__(self):
        self.joined_with = None

    def join(self, timeout=None):
        self.joined_with = timeout


def test_drain_streams_flushes_queue_and_skips_eof_sentinels():
    q: "queue.Queue" = queue.Queue()
    q.put(("stdout", "x\n"))
    q.put(("stdout", None))
    q.put(("stderr", "y\n"))
    thread = _FakeThread()
    handle = PumpHandle(timed_out=True, readers=(thread,), queue=q)
    emitted: list[tuple[str, str]] = []
    drain_streams(handle, lambda tag, line: emitted.append((tag, line)), settle_seconds=0.5)
    assert emitted == [("stdout", "x\n"), ("stderr", "y\n")]
    assert thread.joined_with == 0.5
    assert q.empty()


def test_remaining_none_past_and_future():
    assert _remaining(None) is None
    assert _remaining(time.monotonic() - 10) == 0.0
    remaining = _remaining(time.monotonic() + 10)
    assert 9.0 < remaining <= 10.0


def test_console_emit_appends_and_guards_write_errors(monkeypatch, capsys):
    sinks = {"stdout": [], "stderr": []}
    _console_emit("stdout", "hello\n", sinks)
    assert sinks["stdout"] == ["hello\n"]
    assert capsys.readouterr().out == "hello\n"

    class Broken:
        def write(self, s):
            raise OSError(22, "Invalid argument")

        def flush(self):
            pass

    monkeypatch.setattr(sys, "stderr", Broken())
    _console_emit("stderr", "boom\n", sinks)  # must not raise
    assert sinks["stderr"] == ["boom\n"]
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run --project <WT> pytest tests/unit/test_executor_pump.py -q`
Expected: FAIL at import — `ImportError: cannot import name 'PumpHandle' from 'zima.execution.executor'`.

- [ ] **Step 3: Implement in `zima/execution/executor.py`**

Add to the top-level imports (alphabetical, after `import os`): `import queue`, `import subprocess` (exists), `import sys`, `import threading`, `import time`; extend `from typing import Optional` to `from typing import Callable, Optional, Tuple`. (Do **not** import `terminate_process` in this task — nothing uses it until Task 4, and an unused import fails the lint step.)

Insert the following **after** the `ExecutionResult` class (before `class ExecutionStatus` or wherever `ExecutionResult` ends — keep module-level order: dataclasses first, helpers after):

```python
# ---------------------------------------------------------------------------
# Deadline-aware stdout/stderr pumping (#244)
#
# The old _run_command read stdout to EOF, then stderr to EOF, and only then
# called wait(timeout=...) -- so the timeout never fired for a streaming or a
# silent agent, and a chatty stderr could deadlock the sequential reads.  The
# pump below reads both pipes concurrently on daemon threads while the caller's
# thread consumes lines with a deadline.
# ---------------------------------------------------------------------------

#: Queued as ``line`` when a stream reaches EOF.
_STREAM_EOF: Optional[str] = None


@dataclass(frozen=True)
class PumpHandle:
    """Result of :func:`_pump_streams`: deadline verdict plus readers and queue.

    ``readers``/``queue`` are handed back so the caller can drain whatever was
    buffered before the deadline tripped (see :func:`drain_streams`).
    """

    timed_out: bool
    readers: Tuple[threading.Thread, ...]
    queue: "queue.Queue[Tuple[str, Optional[str]]]"


def _reader(tag: str, stream, q: "queue.Queue") -> None:
    """Thread body: copy lines from ``stream`` into ``q``; always announce EOF."""
    try:
        for line in stream:
            q.put((tag, line))
    except (OSError, ValueError):
        pass
    finally:
        q.put((tag, _STREAM_EOF))


def _pump_streams(
    process: subprocess.Popen,
    emit: Callable[[str, str], None],
    deadline: Optional[float],
) -> PumpHandle:
    """Consume stdout and stderr until both reach EOF or ``deadline`` passes.

    ``emit(tag, line)`` always runs on the caller's thread (console/log writes
    stay single-threaded, as before).  Reader threads blocked by a descendant
    that still holds a pipe are daemon threads and are simply abandoned.
    """
    q: "queue.Queue[Tuple[str, Optional[str]]]" = queue.Queue()
    readers: list[threading.Thread] = []
    pending: set[str] = set()
    for tag, stream in (("stdout", process.stdout), ("stderr", process.stderr)):
        pending.add(tag)
        if stream is None:
            q.put((tag, _STREAM_EOF))
            continue
        thread = threading.Thread(
            target=_reader, args=(tag, stream, q), name=f"zima-pump-{tag}", daemon=True
        )
        thread.start()
        readers.append(thread)

    while pending:
        if deadline is None:
            tag, line = q.get()
        else:
            remaining = deadline - time.monotonic()
            try:
                tag, line = q.get(timeout=max(0.0, remaining))
            except queue.Empty:
                return PumpHandle(True, tuple(readers), q)
        if line is _STREAM_EOF:
            pending.discard(tag)
        else:
            emit(tag, line)
    return PumpHandle(False, tuple(readers), q)


def drain_streams(
    handle: PumpHandle,
    emit: Callable[[str, str], None],
    *,
    settle_seconds: float = 1.0,
) -> None:
    """After termination: join readers briefly and emit whatever is still queued."""
    for thread in handle.readers:
        thread.join(timeout=settle_seconds)
    while True:
        try:
            tag, line = handle.queue.get_nowait()
        except queue.Empty:
            return
        if line is not _STREAM_EOF:
            emit(tag, line)


def _remaining(deadline: Optional[float]) -> Optional[float]:
    """Seconds left until ``deadline`` (0.0 if passed); None when there is no deadline."""
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _console_emit(tag: str, line: str, sinks: dict) -> None:
    """Append ``line`` to ``sinks[tag]`` and mirror it to sys.stdout/stderr.

    The mirror is best-effort: Windows can raise ``OSError`` for some output,
    and a lost console line must never fail the execution.
    """
    sinks[tag].append(line)
    try:
        stream = sys.stdout if tag == "stdout" else sys.stderr
        stream.write(line)
        stream.flush()
    except (OSError, IOError):
        pass
```

Then update both guidance files. In `CLAUDE.md` and in `AGENTS.md`, inside the `### Daemon / Subprocess Patterns` bullet list, append this bullet (English in AGENTS.md's English list; CLAUDE.md's list is mixed Chinese/English — use the same English line in both):

```markdown
- Agent subprocesses are started with `start_new_session=True` (own process group). Terminate them only through `zima.execution.process_control.terminate_process` (POSIX `killpg` / Windows `taskkill /T`); never hand-write terminate→wait→kill. Check liveness only via `history._is_pid_alive` (never `os.kill(pid, 0)` — on Windows it kills the target).
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run --project <WT> pytest tests/unit/test_executor_pump.py -q`
Expected: 8 passed.

- [ ] **Step 5: Lint and commit**

```bash
uv run --project <WT> ruff check zima/execution/executor.py tests/unit/test_executor_pump.py
uv run --project <WT> black zima/execution/executor.py tests/unit/test_executor_pump.py --line-length 100
git -C <WT> add zima/execution/executor.py tests/unit/test_executor_pump.py CLAUDE.md AGENTS.md
git -C <WT> commit -m "feat(executor): deadline-aware stdout/stderr pump (#244)"
```

---

### Task 4: Rewrite `_run_command` — deadline covers reading, tree killed on timeout (A3)

**Files:**
- Modify: `zima/execution/executor.py` (`_run_command`, currently lines ~1101–1185)
- Test: `tests/unit/test_executor_run_command.py`

**Interfaces:**
- Consumes: Task 1 `terminate_process`; Task 3 `_pump_streams`, `drain_streams`, `_remaining`, `_console_emit`.
- Produces: unchanged `_run_command(command, env, work_dir, timeout, stdin_file=None) -> tuple[int, str, str, int]`; raises `subprocess.TimeoutExpired(command, timeout, output=str, stderr=str)` with the child tree dead.

- [ ] **Step 1: Write the failing tests** — create `tests/unit/test_executor_run_command.py`:

```python
"""Real-subprocess tests for PJobExecutor._run_command (#244).

Scenario letters refer to the spec's root-cause table: A = streaming agent,
B = silent agent, C = agent closed stdio but stayed alive.
"""

from __future__ import annotations

import os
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


def _run_expecting_timeout(code: str, timeout: int) -> tuple[_Stub, subprocess.TimeoutExpired, float]:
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
    assert elapsed < 1 + 2 * 0.5 + 2
    assert exc.timeout == 1
    assert "tick" in (exc.stdout or "")
    pid = stub._current_process.pid
    assert stub._current_process.poll() is not None  # direct child reaped
    _assert_dead(pid)


def test_scenario_b_silent_agent_times_out_and_is_killed(monkeypatch):
    monkeypatch.setattr("zima.execution.process_control.TERMINATE_GRACE_SECONDS", 0.5)
    stub, exc, elapsed = _run_expecting_timeout(SILENT, timeout=1)
    assert elapsed < 1 + 2 * 0.5 + 2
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
    assert elapsed < 1 + 2 * 0.5 + 2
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
    _assert_dead(stub._current_process.pid)
    _assert_dead(grandchild)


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
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run --project <WT> pytest tests/unit/test_executor_run_command.py -q`
Expected: the three scenario tests hang until pytest's collection… — avoid that: run only `uv run --project <WT> timeout 20 pytest tests/unit/test_executor_run_command.py -q -k "scenario_a"` and expect the outer `timeout 20` to kill it (exit 124) because the old `_run_command` never times out. The `timeout_zero`, `normal_run`, `stdin_file` tests may pass already — that is fine.

- [ ] **Step 3: Replace `_run_command`'s body**

In `zima/execution/executor.py`, first add `from zima.execution.process_control import terminate_process` next to the other `zima.execution` imports (Task 3 deliberately left it out because it was unused there). Then replace the whole `_run_command` method (from `def _run_command(` through the `finally:` block that closes `stdin_handle`) with:

```python
    def _run_command(
        self,
        command: list[str],
        env: dict[str, str],
        work_dir: str,
        timeout: int,
        stdin_file: Optional[Path] = None,
    ) -> tuple[int, str, str, int]:
        """
        Run the main agent command under a real deadline.

        The deadline covers the *reading* phase, not only the final ``wait()``:
        a streaming or a silent agent is terminated at ``timeout`` seconds (#244).
        On timeout the whole process tree is killed before
        :class:`subprocess.TimeoutExpired` is raised, carrying the output captured
        so far in ``output``/``stderr``.  On return or raise, the direct child has
        been reaped.

        Args:
            command: Command arguments
            env: Environment variables
            work_dir: Working directory
            timeout: Timeout in seconds (0 = no timeout)
            stdin_file: Optional file to pipe as stdin (for Claude Code)

        Returns:
            Tuple of (returncode, stdout, stderr, pid)

        Raises:
            subprocess.TimeoutExpired: If the deadline passed; the child tree is dead.
        """
        cwd = work_dir if work_dir else None
        if cwd:
            Path(cwd).mkdir(parents=True, exist_ok=True)

        # Open stdin file if provided (e.g., for Claude Code prompt piping)
        stdin_handle = None
        if stdin_file and stdin_file.exists():
            stdin_handle = open(stdin_file, "r", encoding="utf-8")

        try:
            process = subprocess.Popen(
                command,
                env=env,
                cwd=cwd,
                stdin=stdin_handle,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                # Own process group so terminate_process() can kill the whole tree.
                start_new_session=True,
            )
            self._current_process = process

            deadline = time.monotonic() + timeout if timeout > 0 else None
            sinks: dict[str, list[str]] = {"stdout": [], "stderr": []}

            def emit(tag: str, line: str) -> None:
                _console_emit(tag, line, sinks)

            handle = _pump_streams(process, emit, deadline)
            timed_out = handle.timed_out
            returncode: Optional[int] = None
            if not timed_out:
                try:
                    returncode = process.wait(timeout=_remaining(deadline))
                except subprocess.TimeoutExpired:
                    # Both pipes hit EOF but the child lingers (scenario C).
                    timed_out = True

            if timed_out:
                terminate_process(process)
                drain_streams(handle, emit)
                raise subprocess.TimeoutExpired(
                    command,
                    timeout,
                    output="".join(sinks["stdout"]),
                    stderr="".join(sinks["stderr"]),
                )

            assert returncode is not None
            return returncode, "".join(sinks["stdout"]), "".join(sinks["stderr"]), process.pid
        finally:
            # Ensure stdin file handle is closed
            if stdin_handle:
                try:
                    stdin_handle.close()
                except (OSError, IOError):
                    pass
```

Remove the now-unused `import sys` line that lived inside the old method body (the module imports `sys` at the top since Task 3).

- [ ] **Step 4: Run to verify pass**

Run: `uv run --project <WT> timeout 120 pytest tests/unit/test_executor_run_command.py -q`
Expected: 8 passed (3 skipped on Windows: scenario C, grandchild, own-process-group).

- [ ] **Step 5: Regression + lint + commit**

```bash
uv run --project <WT> pytest tests/unit/test_executor_dedup.py tests/unit/test_executor_preexec.py tests/unit/test_executor_fixes.py tests/integration/test_executor_actions.py -q
uv run --project <WT> ruff check zima/execution/executor.py tests/unit/test_executor_run_command.py
uv run --project <WT> black zima/execution/executor.py tests/unit/test_executor_run_command.py --line-length 100
git -C <WT> add zima/execution/executor.py tests/unit/test_executor_run_command.py
git -C <WT> commit -m "fix(executor): enforce execution.timeout while reading output and kill the agent tree (#244)"
```

---

### Task 5: `execute()` timeout/cancel paths, `cancel()` flag, `partial_reason` plumbing (A4)

**Files:**
- Modify: `zima/execution/executor.py` — `__init__` (~L196), `execute()` (`self._current_process = None` at ~L654; `except subprocess.TimeoutExpired` / `except KeyboardInterrupt` at ~L680–695; usage collection at ~L852–861), `cancel()` (~L1239–1252); add module-level `_partial_reason`.
- Test: `tests/unit/test_executor_timeout.py`

**Interfaces:**
- Consumes: Task 1 `terminate_process`; Task 2 `collect_usage(..., partial_reason=)`.
- Produces: `PJobExecutor._cancel_requested: bool`; `_partial_reason(status: ExecutionStatus, cancelled: bool = False) -> Optional[str]`.

- [ ] **Step 1: Write the failing tests** — create `tests/unit/test_executor_timeout.py`:

```python
"""Unit tests for execute()'s timeout/cancel paths and partial_reason plumbing (#244)."""

from __future__ import annotations

import subprocess
from unittest.mock import patch

import pytest

from zima.config.manager import ConfigManager
from zima.execution.executor import ExecutionStatus, PJobExecutor, _partial_reason
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig


class FakeProcess:
    def __init__(self, pid=777, *, alive=True):
        self.pid = pid
        self.alive = alive

    def poll(self):
        return None if self.alive else 0

    def terminate(self):
        self.alive = False

    def kill(self):
        self.alive = False

    def wait(self, timeout=None):
        return 0


@pytest.fixture
def pi_pjob(isolated_zima_home):
    """A minimal pi-type PJob so execute() injects --session-dir and collects usage."""
    manager = ConfigManager()
    agent = AgentConfig.create(code="pi-agent", name="Pi Agent", agent_type="pi", parameters={})
    manager.save_config("agent", "pi-agent", agent.to_dict())
    workflow = WorkflowConfig.create(code="wf", name="WF", template="say hi")
    manager.save_config("workflow", "wf", workflow.to_dict())
    pjob = PJobConfig.create(code="pi-pjob", name="Pi PJob", agent="pi-agent", workflow="wf")
    manager.save_config("pjob", "pi-pjob", pjob.to_dict())
    return "pi-pjob"


class _UsageSpy:
    """Wraps collect_usage to record kwargs; returns a canned payload."""

    def __init__(self):
        self.calls = []

    def __call__(self, session_dir, agent_type="pi", *, partial_reason=None):
        self.calls.append(
            {"session_dir": session_dir, "agent_type": agent_type, "partial_reason": partial_reason}
        )
        return {"collected": False, "reason": "empty"}


def test_partial_reason_mapping():
    assert _partial_reason(ExecutionStatus.TIMEOUT) == "timeout"
    assert _partial_reason(ExecutionStatus.CANCELLED) == "cancelled"
    assert _partial_reason(ExecutionStatus.FAILED, cancelled=True) == "cancelled"
    assert _partial_reason(ExecutionStatus.SUCCESS, cancelled=True) == "cancelled"
    for status in (ExecutionStatus.SUCCESS, ExecutionStatus.FAILED, ExecutionStatus.SKIPPED, ExecutionStatus.PENDING):
        assert _partial_reason(status) is None
    # timeout wins over the cancel flag (cannot both happen, but the mapping is total)
    assert _partial_reason(ExecutionStatus.TIMEOUT, cancelled=True) == "timeout"


def test_timeout_maps_status_and_preserves_output(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    exc = subprocess.TimeoutExpired(cmd=["pi"], timeout=1, output="partial out", stderr="partial err")
    with (
        patch.object(executor, "_run_command", side_effect=exc),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="exited") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.returncode == 124
    assert result.stdout == "partial out"
    assert result.stderr == "partial err"
    assert "Timeout after" in result.error_detail
    assert term.call_count == 0  # no process was ever started
    assert spy.calls[-1]["partial_reason"] == "timeout"
    assert result.temp_dir is None


def test_timeout_stderr_falls_back_to_message(pi_pjob):
    executor = PJobExecutor()
    with (
        patch.object(executor, "_run_command", side_effect=subprocess.TimeoutExpired(["pi"], 1)),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert result.stdout == ""
    assert result.stderr == "Execution timed out"


def test_timeout_terminate_is_defensive_and_idempotent(pi_pjob):
    executor = PJobExecutor()
    alive = FakeProcess()

    def raise_with_process(*args, **kwargs):
        executor._current_process = alive  # as _run_command would have set it
        raise subprocess.TimeoutExpired(["pi"], 1)

    with (
        patch.object(executor, "_run_command", side_effect=raise_with_process),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
        patch("zima.execution.executor.terminate_process", return_value="exited") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.TIMEOUT
    assert term.call_count == 1 and term.call_args.args[0] is alive
    assert executor._current_process is None  # reset in finally


def test_keyboard_interrupt_terminates_process_and_marks_cancelled(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    alive = FakeProcess()

    def interrupt(*args, **kwargs):
        executor._current_process = alive
        raise KeyboardInterrupt

    with (
        patch.object(executor, "_run_command", side_effect=interrupt),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="terminated") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.CANCELLED
    assert result.returncode == 130
    assert term.call_count == 1 and term.call_args.args[0] is alive
    assert spy.calls[-1]["partial_reason"] == "cancelled"


def test_keyboard_interrupt_before_popen_does_not_explode(pi_pjob):
    executor = PJobExecutor()
    with (
        patch.object(executor, "_run_command", side_effect=KeyboardInterrupt),
        patch("zima.execution.executor.collect_usage", _UsageSpy()),
        patch("zima.execution.executor.terminate_process") as term,
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.CANCELLED
    assert result.returncode == 130
    assert term.call_count == 0


def test_cancel_sets_flag_and_uses_helper():
    executor = PJobExecutor()
    assert executor.cancel() is False
    assert executor._cancel_requested is False
    alive = FakeProcess()
    executor._current_process = alive
    with patch("zima.execution.executor.terminate_process", return_value="terminated") as term:
        assert executor.cancel() is True
    assert executor._cancel_requested is True
    assert term.call_count == 1 and term.call_args.args[0] is alive
    executor._current_process = FakeProcess(alive=False)
    assert executor.cancel() is False


def test_external_cancel_path_marks_ledger_cancelled(pi_pjob):
    """pjob cancel -> SIGTERM -> executor.cancel() -> rc=-15 -> FAILED, but partial."""
    executor = PJobExecutor()
    spy = _UsageSpy()

    def run_then_cancelled(*args, **kwargs):
        executor._current_process = FakeProcess()
        assert executor.cancel() is True  # what the SIGTERM handler does
        return -15, "", "", 777

    with (
        patch.object(executor, "_run_command", side_effect=run_then_cancelled),
        patch("zima.execution.executor.collect_usage", spy),
        patch("zima.execution.executor.terminate_process", return_value="terminated"),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.FAILED
    assert result.returncode == -15
    assert spy.calls[-1]["partial_reason"] == "cancelled"


def test_success_has_no_partial_reason(pi_pjob):
    executor = PJobExecutor()
    spy = _UsageSpy()
    with (
        patch.object(executor, "_run_command", return_value=(0, "ok", "", 1)),
        patch("zima.execution.executor.collect_usage", spy),
    ):
        result = executor.execute("pi-pjob")
    assert result.status == ExecutionStatus.SUCCESS
    assert spy.calls[-1]["partial_reason"] is None


def test_cancel_flag_is_reset_per_execution(pi_pjob):
    executor = PJobExecutor()
    executor._cancel_requested = True  # left over from a previous run on the same executor
    spy = _UsageSpy()
    with (
        patch.object(executor, "_run_command", return_value=(0, "ok", "", 1)),
        patch("zima.execution.executor.collect_usage", spy),
    ):
        executor.execute("pi-pjob")
    assert spy.calls[-1]["partial_reason"] is None
```

- [ ] **Step 2: Run to verify failure**

Run: `uv run --project <WT> pytest tests/unit/test_executor_timeout.py -q`
Expected: FAIL at import — `ImportError: cannot import name '_partial_reason'`.

- [ ] **Step 3: Implement**

In `zima/execution/executor.py`:

(a) Add the pure mapping next to the pump helpers (module level, after `_console_emit`):

```python
#: Closed set of reasons a ledger can be marked partial with (#244).
PARTIAL_REASON_TIMEOUT = "timeout"
PARTIAL_REASON_CANCELLED = "cancelled"


def _partial_reason(status: "ExecutionStatus", cancelled: bool = False) -> Optional[str]:
    """Return why the usage ledger of this execution is partial, or None.

    ``cancelled`` is the executor's own flag (set by :meth:`PJobExecutor.cancel`),
    which also covers the external cancel path whose status ends up FAILED (rc=-15).
    """
    if status == ExecutionStatus.TIMEOUT:
        return PARTIAL_REASON_TIMEOUT
    if status == ExecutionStatus.CANCELLED or cancelled:
        return PARTIAL_REASON_CANCELLED
    return None
```

(`ExecutionStatus` must be defined above this point in the module; if it is defined after the pump helpers, place `_partial_reason` after the enum instead and keep the type hint as a string.)

(b) `__init__`: after `self._current_process: Optional[subprocess.Popen] = None` add `self._cancel_requested: bool = False`.

(c) In `execute()`, at the line `self._current_process = None` that precedes "Run main command" (comment `# 10. Run main command`), add directly below it: `self._cancel_requested = False`.

(d) Replace the two except branches:

```python
        except subprocess.TimeoutExpired as exc:
            result.status = ExecutionStatus.TIMEOUT
            result.returncode = 124
            result.stdout = exc.stdout or ""
            result.stderr = exc.stderr or "Execution timed out"
            result.error_detail = f"Timeout after {pjob.spec.execution.timeout}s"
            # _run_command already killed the tree; idempotent safety net for
            # other callers/mocks (returns "exited" immediately when nothing lives).
            if self._current_process is not None:
                terminate_process(self._current_process)
        except KeyboardInterrupt:
            result.status = ExecutionStatus.CANCELLED
            result.returncode = 130
            result.stderr = "Execution cancelled by user (Ctrl+C)"
            # Ctrl+C may land before Popen: guard like every other terminate site.
            if self._current_process is not None:
                terminate_process(self._current_process)
```

(e) Usage collection in `finally`:

```python
                    result.usage = collect_usage(
                        (temp_dir / "pi-sessions") if temp_dir else None,
                        agent_type=getattr(getattr(_bundle_for_usage, "agent", None), "type", ""),
                        partial_reason=_partial_reason(result.status, self._cancel_requested),
                    )
```

(f) `cancel()`:

```python
    def cancel(self) -> bool:
        """
        Cancel the current execution.

        Sets ``_cancel_requested`` so the usage ledger is marked partial even
        though the status ends up FAILED (rc=-15) on this external-cancel path.

        Returns:
            True if a live subprocess was terminated
        """
        if self._current_process is not None and self._current_process.poll() is None:
            self._cancel_requested = True
            terminate_process(self._current_process)
            return True
        return False
```

- [ ] **Step 4: Run to verify pass**

Run: `uv run --project <WT> pytest tests/unit/test_executor_timeout.py -q`
Expected: 10 passed.

- [ ] **Step 5: Regression + lint + commit**

```bash
uv run --project <WT> pytest tests/unit/ tests/integration/test_executor_actions.py tests/integration/test_pjob_lifecycle.py -q
uv run --project <WT> ruff check zima/execution/executor.py tests/unit/test_executor_timeout.py
uv run --project <WT> black zima/execution/executor.py tests/unit/test_executor_timeout.py --line-length 100
git -C <WT> add zima/execution/executor.py tests/unit/test_executor_timeout.py
git -C <WT> commit -m "fix(executor): route timeout/cancel through terminate_process and mark ledger partial (#244)"
```

---

### Task 6: End-to-end — hanging fake pi killed at timeout, ledger partial (A6)

**Files:**
- Create: `tests/fixtures/hanging_agent.py`
- Create: `tests/integration/test_issue244_timeout_kill.py`

**Interfaces:**
- Consumes: everything above. The fake agent prints `FAKE_AGENT_PID <pid>` as its first stdout line and writes `<session-dir>/fake-session.jsonl` with one assistant message carrying usage (so `collect_usage` reports `collected: True`).

- [ ] **Step 1: Write the fixture** `tests/fixtures/hanging_agent.py`:

```python
#!/usr/bin/env python3
"""Hanging fake pi agent for timeout/kill tests (#244).

Accepts every flag ``_build_pi_command()`` emits, drains the prompt from stdin,
writes one assistant message with usage into ``--session-dir`` (so
``collect_usage`` reports ``collected: True``), prints its own pid as the first
stdout line, then hangs in the mode chosen by ``ZIMA_FAKE_AGENT_MODE``:

- ``stream``          keep printing lines (scenario A)
- ``silent``          print nothing more (scenario B)
- ``stream-stubborn`` like ``stream`` but ignores SIGTERM (POSIX only) to force
                      the SIGKILL escalation
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider")
    parser.add_argument("--model")
    parser.add_argument("--thinking")
    parser.add_argument("--session-dir", required=True)
    parser.add_argument("--mode")
    args, _unknown = parser.parse_known_args()

    sys.stdin.read()  # drain the prompt piped by the executor

    mode = os.environ.get("ZIMA_FAKE_AGENT_MODE", "stream")
    session_dir = Path(args.session_dir)
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "fake-session.jsonl").write_text(
        json.dumps(
            {
                "type": "message",
                "message": {
                    "role": "assistant",
                    "provider": args.provider or "fake",
                    "model": args.model or "fake",
                    "usage": {
                        "input": 120,
                        "output": 30,
                        "cacheRead": 0,
                        "cacheWrite": 0,
                        "totalTokens": 150,
                        "cost": {"total": 0.0001},
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"FAKE_AGENT_PID {os.getpid()}", flush=True)

    if mode == "stream-stubborn" and sys.platform != "win32":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "silent":
        time.sleep(3600)
    while True:
        print("tick", time.time(), flush=True)
        time.sleep(0.05)


if __name__ == "__main__":
    sys.exit(main())
```

- [ ] **Step 2: Write the failing E2E test** `tests/integration/test_issue244_timeout_kill.py`:

```python
"""E2E for #244: a hanging agent is killed at ``execution.timeout`` and its
usage ledger is marked partial — through the real ``execute()`` path with a
fake pi agent plugged in via ``mockCommand``."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from zima.config.manager import ConfigManager
from zima.execution import process_control
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.execution.history import _is_pid_alive
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig

FIXTURE = Path(__file__).parent.parent / "fixtures" / "hanging_agent.py"

pytestmark = pytest.mark.integration


def _setup(timeout: int = 1) -> str:
    manager = ConfigManager()
    agent = AgentConfig.create(code="hang-pi", name="Hanging Pi", agent_type="pi", parameters={})
    data = agent.to_dict()
    data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(FIXTURE)]
    manager.save_config("agent", "hang-pi", data)
    workflow = WorkflowConfig.create(code="hang-wf", name="Hang WF", template="hang")
    manager.save_config("workflow", "hang-wf", workflow.to_dict())
    pjob = PJobConfig.create(code="hang-pjob", name="Hang PJob", agent="hang-pi", workflow="hang-wf")
    pjob.spec.execution.timeout = timeout
    manager.save_config("pjob", "hang-pjob", pjob.to_dict())
    return "hang-pjob"


def _pid_from_stdout(stdout: str) -> int:
    for line in stdout.splitlines():
        if line.startswith("FAKE_AGENT_PID "):
            return int(line.split()[1])
    raise AssertionError(f"no FAKE_AGENT_PID line in stdout: {stdout[:200]!r}")


def _wait_dead(pid: int, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and _is_pid_alive(pid):
        time.sleep(0.05)
    assert not _is_pid_alive(pid), f"agent pid {pid} survived"


@pytest.mark.parametrize("mode", ["stream", "silent"])
def test_hanging_agent_killed_at_timeout_with_partial_ledger(isolated_zima_home, monkeypatch, mode):
    code = _setup(timeout=1)
    monkeypatch.setattr(process_control, "TERMINATE_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("ZIMA_FAKE_AGENT_MODE", mode)

    executor = PJobExecutor()
    start = time.monotonic()
    result = executor.execute(code)
    elapsed = time.monotonic() - start

    assert result.status == ExecutionStatus.TIMEOUT
    assert result.returncode == 124
    assert elapsed < 1 + 2 * 0.5 + 2
    _wait_dead(_pid_from_stdout(result.stdout))
    assert result.usage is not None and result.usage.get("collected") is True
    assert result.usage.get("partial") is True
    assert result.usage.get("partial_reason") == "timeout"
    assert result.temp_dir is None
    assert result.execution_id  # an execution id was assigned


@pytest.mark.skipif(sys.platform == "win32", reason="SIG_IGN on SIGTERM is POSIX-only")
def test_stubborn_agent_is_force_killed(isolated_zima_home, monkeypatch):
    code = _setup(timeout=1)
    monkeypatch.setattr(process_control, "TERMINATE_GRACE_SECONDS", 0.5)
    monkeypatch.setenv("ZIMA_FAKE_AGENT_MODE", "stream-stubborn")

    outcomes: list[str] = []
    real_terminate = process_control.terminate_process

    def spy(process, **kwargs):
        outcome = real_terminate(process, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr("zima.execution.executor.terminate_process", spy)

    executor = PJobExecutor()
    start = time.monotonic()
    result = executor.execute(code)
    elapsed = time.monotonic() - start

    assert result.status == ExecutionStatus.TIMEOUT
    assert elapsed < 1 + 2 * 0.5 + 2
    assert "killed" in outcomes  # SIGTERM ignored -> SIGKILL escalation happened
    _wait_dead(_pid_from_stdout(result.stdout))
    assert result.usage is not None and result.usage.get("partial") is True
```

- [ ] **Step 3: Run to verify it fails on the old code path (sanity) and passes now**

Run: `uv run --project <WT> timeout 120 pytest tests/integration/test_issue244_timeout_kill.py -q`
Expected before Tasks 1–5: the `stream`/`silent` cases hang (outer `timeout` exit 124). After Tasks 1–5: `3 passed` (1 skipped on Windows).

- [ ] **Step 4: Lint and commit**

```bash
uv run --project <WT> ruff check tests/fixtures/hanging_agent.py tests/integration/test_issue244_timeout_kill.py
uv run --project <WT> black tests/fixtures/hanging_agent.py tests/integration/test_issue244_timeout_kill.py --line-length 100
git -C <WT> add tests/fixtures/hanging_agent.py tests/integration/test_issue244_timeout_kill.py
git -C <WT> commit -m "test(executor): e2e — hanging fake pi is killed at timeout with a partial ledger (#244)"
```

---

### Task 7: Repo-wide gates and acceptance sweep (A7, A8)

**Files:** none new; fixes only where the gates complain.

- [ ] **Step 1: Run the four CI gates exactly as the workflow does**

```bash
uv run --project <WT> ruff check zima/ tests/ scripts/
uv run --project <WT> black --check zima/ tests/ scripts/ --line-length 100
uv run --project <WT> lint-imports
uv run --project <WT> pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60
```

Expected: all four exit 0. If `black --check` lists files from Tasks 1–6, run `uv run --project <WT> black <those files> --line-length 100`, re-check, and commit as `style: black (#244)`. If `lint-imports` reports `process_control` importing outside its layer, fix the import (it must stay stdlib-only) and commit as `fix(executor): keep process_control within its layer (#244)`. Any other failure is a real regression — investigate with `uv run --project <WT> pytest <file> -q -x` before touching code, and report it in the task report.

- [ ] **Step 2: A8 static checks**

```bash
rg -n 'terminate_process' CLAUDE.md AGENTS.md
rg -n 'partial' docs/superpowers/specs/2026-09-14-usage-ledger-design.md
```

Expected: the first command hits ≥ 1 line in **each** file inside the `### Daemon / Subprocess Patterns` section; the second hits in both §5.2 and §5.3 of the #213 design doc.

- [ ] **Step 3: Commit any fixes (only if Step 1 needed changes)**

```bash
git -C <WT> add <changed files by name>
git -C <WT> commit -m "chore: gate fixes for #244"
```

---

## Acceptance traceability

| Spec ID | Task(s) | Verification |
|---|---|---|
| A1 | 1 | `uv run --project <WT> pytest tests/unit/test_process_control.py -q` |
| A2 | 3 | `uv run --project <WT> pytest tests/unit/test_executor_pump.py -q` |
| A3 | 4 | `uv run --project <WT> pytest tests/unit/test_executor_run_command.py -q` |
| A4 | 5 | `uv run --project <WT> pytest tests/unit/test_executor_timeout.py -q` |
| A5 | 2 | `uv run --project <WT> pytest tests/unit/test_usage_collector.py -q` |
| A6 | 6 | `uv run --project <WT> pytest tests/integration/test_issue244_timeout_kill.py -q` |
| A7 | 7 (and each task's lint step) | four CI gate commands |
| A8 | 2 (#213 doc), 3 (CLAUDE.md + AGENTS.md), 7 (rg checks) | `rg` commands in Task 7 Step 2 |
| U1 | — | user real-pi test after Task 7, before push (spec §10) |
| U2 | — | user real-pi cancel test (spec §10) |
| U3 | — | optional Windows manual check; CI windows-latest covers the code path |

Every implementation task maps to at least one acceptance ID, and every automated acceptance ID maps to a task. U1–U3 are user-run by design (spec §9/§10) and are tracked in the PR description, not in code.

---

## Fix wave after final review (2026-12-09)

The whole-branch review (3 Important + several Minor findings) was addressed in
one wave on top of `cd07773`; all fixes are TDD'd (RED → fix → GREEN):

1. **D10 was unreachable in production** — `terminate_process` computed
   `process.poll()` before `_posix_target(pid, tree)`; `poll()` reaps the
   zombie direct child, a reaped pid no longer answers `os.getpgid`, so a dead
   child with live grandchildren degraded to a pid-only no-op that returned
   `"exited"`. The POSIX branch now resolves the group target **before**
   `poll()` (a zombie still answers `getpgid`), and a `ProcessLookupError`
   from `getpgid` falls back to `("pgid", pid)` under the `tree=True`
   contract (`pid == os.getpgrp()` still returns `("pid", pid)`). Tests:
   `test_posix_target_reaped_pid_falls_back_to_pgid`,
   `test_posix_target_reaped_pid_in_our_own_group_falls_back_to_pid`,
   `test_posix_target_generic_oserror_falls_back_to_pid`,
   `test_already_reaped_child_with_live_group_still_signals_group`
   (`tests/unit/test_process_control.py`) and
   `test_dead_child_with_grandchild_holding_stdout_is_tree_killed`
   (`tests/unit/test_executor_run_command.py`, real processes).
2. **Unexpected exception after Popen left the agent alive** — everything after
   `self._current_process = process` in `_run_command` is now wrapped in
   `except BaseException: terminate_process(process); raise` (the stdin-handle
   `finally` stays outermost), so the docstring's "child reaped on return or
   raise" holds even when a reader thread fails to start. Test:
   `test_unexpected_error_after_popen_kills_the_child`
   (`tests/unit/test_executor_run_command.py`).
3. **Timeout/cancel output stayed diagnostic only** (spec §2 non-goal) —
   captured output on TIMEOUT/CANCELLED no longer opens the postExec
   `requireReview` gate (`has_review_signal=False`) and no longer feeds the
   failure guard (`classify_execution_result` sees `stdout=""`). Tests:
   `test_timeout_output_is_not_a_review_signal_for_postexec`,
   `test_timeout_output_is_not_a_review_signal_for_failure_guard`
   (`tests/unit/test_executor_timeout.py`).
4. **Pump deadline postponed by a fast producer** — after a successful
   `q.get(...)` past the deadline, the item is put back and
   `_pump_streams` returns `PumpHandle(True, ...)` instead of consuming the
   queue forever. Test: `test_deadline_trips_even_when_output_keeps_flowing`
   (`tests/unit/test_executor_pump.py`).
5. **Windows-safe timing** — `_windows_taskkill` caps `taskkill` at
   `timeout=10` and swallows its `TimeoutExpired`; elapsed budgets widened
   from `timeout + 2*grace + 2` to `timeout + 4*grace + 6` in the three
   scenario tests + the D10 regression test (`test_executor_run_command.py`)
   and the two E2E tests (`test_issue244_timeout_kill.py`). Test:
   `test_windows_taskkill_swallows_timeout_expired`
   (`tests/unit/test_process_control.py`).
6. **E2E hardening** — the #244 integration tests kill the parsed agent pid
   in a `finally` when an assertion fails (SIGTERM; SIGKILL for the
   `stream-stubborn` variant, which ignores SIGTERM), the grandchild unit
   tests do the same for child + grandchild, and
   `test_hanging_agent_killed_at_timeout_with_partial_ledger` now asserts
   `~/.zima/temp/pjobs/hang-pjob-<execution_id>` does not exist (spec §9 A6).

Spec §5 D6, §6.1 and §11 were aligned with the implemented ordering and
latency budget (see the spec's 2026-12-09 wording).
