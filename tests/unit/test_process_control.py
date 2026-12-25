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
    terminate_pid,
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


def test_posix_target_reaped_pid_falls_back_to_pgid(posix):
    """ProcessLookupError from getpgid means the pid was reaped elsewhere.

    Under the tree=True contract (start_new_session=True) pgid == pid, so the
    group is still addressable and descendants in it must still be signalled
    (D10); only our own group stays off-limits.
    """
    posix.setattr(os, "getpgid", _raising(ProcessLookupError(PID)), raising=False)
    assert _posix_target(PID, tree=True) == ("pgid", PID)


def test_posix_target_reaped_pid_in_our_own_group_falls_back_to_pid(posix):
    """A reaped pid that IS our own group leader must never be signalled as a group."""
    posix.setattr(os, "getpgid", _raising(ProcessLookupError(PID)), raising=False)
    posix.setattr(os, "getpgrp", lambda: PID, raising=False)
    assert _posix_target(PID, tree=True) == ("pid", PID)


def test_posix_target_generic_oserror_falls_back_to_pid(posix):
    """Any other OSError (e.g. EPERM) keeps the pid-only fallback."""
    posix.setattr(os, "getpgid", _raising(OSError("boom")), raising=False)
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


def test_wait_exit_shares_single_grace_budget(posix):
    """_wait_exit passes remaining deadline budget to _wait_group_gone, not a second full grace."""
    ticks = iter([100.0, 104.0])  # child wait consumed 4.0s of a 10.0s grace
    posix.setattr(process_control.time, "monotonic", lambda: next(ticks), raising=False)
    seen_group_timeouts: list[float] = []
    posix.setattr(
        process_control,
        "_wait_group_gone",
        lambda pgid, timeout: (seen_group_timeouts.append(timeout), True)[1],
    )
    proc = FakeProcess(alive=False)
    assert process_control._wait_exit(proc, PGID, grace=10.0, child_alive=True) is True
    assert seen_group_timeouts == [6.0]


def test_signal_returns_false_when_target_is_gone(posix):
    posix.setattr(os, "kill", _raising(ProcessLookupError(PID)), raising=False)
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


def test_already_reaped_child_with_live_group_still_signals_group(posix):
    """D10 in production: the child was reaped elsewhere (getpgid raises), but
    live descendants keep its group alive -> the group is still signalled
    through the pgid == pid fallback."""
    posix.setattr(os, "getpgid", _raising(ProcessLookupError(PID)), raising=False)
    proc = FakeProcess(alive=False)
    sigs: list[tuple[int, int]] = []
    group_alive = [True]  # a grandchild keeps the group alive

    def killpg(pgid, sig):
        if sig == 0:
            if not group_alive[0]:
                raise ProcessLookupError(pgid)
            return
        sigs.append((pgid, sig))
        if sig == signal.SIGKILL:
            group_alive[0] = False  # the grandchild ignores SIGTERM, not SIGKILL

    posix.setattr(os, "killpg", killpg, raising=False)
    assert terminate_process(proc, grace_seconds=0.01) == OUTCOME_KILLED
    assert sigs == [(PGID, signal.SIGTERM), (PGID, signal.SIGKILL)]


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

    def fake_run(argv, capture_output, check, timeout=None):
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
    win32["hook"] = lambda argv: setattr(proc, "alive", "/F" not in argv)
    assert terminate_process(proc, grace_seconds=0.1) == OUTCOME_KILLED
    assert win32["calls"] == [
        ["taskkill", "/T", "/PID", str(PID)],
        ["taskkill", "/F", "/T", "/PID", str(PID)],
    ]


def test_windows_tree_taskkill_rejected_escalates_without_grace_wait(monkeypatch):
    """When graceful ``taskkill /T`` returns non-zero (e.g. CREATE_NO_WINDOW), escalate immediately."""
    monkeypatch.setattr(sys, "platform", "win32")
    proc = FakeProcess(alive=True)
    calls: list[list[str]] = []

    class _Completed:
        def __init__(self, rc: int):
            self.returncode = rc

    def fake_run(argv, capture_output, check, timeout=None):
        calls.append(list(argv))
        if "/F" in argv:
            proc.alive = False
            return _Completed(0)
        return _Completed(1)  # refused without /F

    monkeypatch.setattr(process_control.subprocess, "run", fake_run)
    assert terminate_process(proc, grace_seconds=30.0) == OUTCOME_KILLED
    assert calls == [
        ["taskkill", "/T", "/PID", str(PID)],
        ["taskkill", "/F", "/T", "/PID", str(PID)],
    ]
    # Only one wait (capped at TERMINATE_GRACE_SECONDS after /F), NOT a futile
    # 30s wait after the rejected graceful call.
    assert proc.calls == [("wait", process_control.TERMINATE_GRACE_SECONDS)]


def test_windows_tree_false_uses_terminate_then_kill(win32):
    proc = FakeProcess(alive=True)
    proc.terminate = lambda: proc.calls.append("terminate")  # does not kill it
    assert terminate_process(proc, tree=False, grace_seconds=0.1) == OUTCOME_KILLED
    assert "terminate" in proc.calls and "kill" in proc.calls
    assert proc.calls.index("kill") > proc.calls.index("terminate")
    assert win32["calls"] == []


def test_windows_taskkill_argv_and_swallows_oserror(monkeypatch):
    seen: list[list[str]] = []

    def fake_run(argv, capture_output, check, timeout=None):
        seen.append(list(argv))
        raise OSError("no taskkill")

    from zima.execution import process_control as pc

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    _windows_taskkill(PID, force=False)
    _windows_taskkill(PID, force=True)
    assert seen == [
        ["taskkill", "/T", "/PID", str(PID)],
        ["taskkill", "/F", "/T", "/PID", str(PID)],
    ]


def test_windows_taskkill_swallows_timeout_expired(monkeypatch):
    """A taskkill stuck past its own timeout must not escape the helper (#244)."""

    def fake_run(argv, capture_output, check, timeout=None):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

    from zima.execution import process_control as pc

    monkeypatch.setattr(pc.subprocess, "run", fake_run)
    _windows_taskkill(PID, force=False)  # must not raise
    _windows_taskkill(PID, force=True)  # must not raise


def test_never_raises_when_signal_raises_oserror(posix):
    proc = FakeProcess(alive=True)
    posix.setattr(os, "getpgid", lambda pid: PGID, raising=False)
    posix.setattr(os, "killpg", _raising(OSError("boom")), raising=False)
    # group probe raises OSError -> treated as alive; signalling fails -> falls through to kill
    assert terminate_process(proc, grace_seconds=0.01) == OUTCOME_KILLED


# --- terminate_pid (#312) -------------------------------------------------


def test_terminate_pid_rejects_invalid_and_self_pid(posix):
    assert terminate_pid(0) == OUTCOME_EXITED
    assert terminate_pid(-5) == OUTCOME_EXITED
    assert terminate_pid(True) == OUTCOME_EXITED  # type: ignore[arg-type]
    assert terminate_pid(os.getpid()) == OUTCOME_EXITED


def test_terminate_pid_posix_pgid_graceful_then_escalates(posix):
    proc = FakeProcess(alive=True)
    rec = KillpgRecorder(proc, obey_sigterm=True)
    posix.setattr(os, "killpg", rec, raising=False)
    assert terminate_pid(PID, grace_seconds=0.05, tree=True, is_alive=lambda p: proc.alive) == (
        OUTCOME_TERMINATED
    )
    assert (PGID, int(signal.SIGTERM)) in rec.calls

    proc2 = FakeProcess(alive=True)
    rec2 = KillpgRecorder(proc2, obey_sigterm=False, gone_after_sigkill=True)
    posix.setattr(os, "killpg", rec2, raising=False)
    assert terminate_pid(PID, grace_seconds=0.01, tree=True, is_alive=lambda p: proc2.alive) == (
        OUTCOME_KILLED
    )
    assert (PGID, int(signal.SIGTERM)) in rec2.calls
    assert (PGID, int(signal.SIGKILL)) in rec2.calls


def test_terminate_pid_posix_already_exited_returns_exited(posix):
    proc = FakeProcess(alive=False)
    rec = KillpgRecorder(proc)
    posix.setattr(os, "killpg", rec, raising=False)
    assert terminate_pid(PID, tree=True, is_alive=lambda p: False) == OUTCOME_EXITED


def test_terminate_pid_posix_own_group_uses_pid_only(posix):
    posix.setattr(os, "getpgrp", lambda: PGID, raising=False)
    killed: list[tuple[int, int]] = []
    state = {"alive": True}

    def fake_kill(pid, sig):
        killed.append((pid, sig))
        if sig == int(signal.SIGTERM):
            state["alive"] = False

    posix.setattr(os, "kill", fake_kill, raising=False)
    assert terminate_pid(PID, grace_seconds=0.05, tree=True, is_alive=lambda p: state["alive"]) == (
        OUTCOME_TERMINATED
    )
    assert killed == [(PID, int(signal.SIGTERM))]


def test_terminate_pid_windows_escalates_on_rejected_graceful(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(process_control.time, "sleep", lambda s: None)
    calls: list[list[str]] = []
    state = {"alive": True}

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        if "/F" in argv:
            state["alive"] = False
            return subprocess.CompletedProcess(argv, 0)
        return subprocess.CompletedProcess(argv, 1)

    monkeypatch.setattr(subprocess, "run", fake_run)
    outcome = terminate_pid(PID, grace_seconds=0.05, tree=True, is_alive=lambda p: state["alive"])
    assert outcome == OUTCOME_KILLED
    assert calls[0] == ["taskkill", "/T", "/PID", str(PID)]
    assert calls[1] == ["taskkill", "/F", "/T", "/PID", str(PID)]
