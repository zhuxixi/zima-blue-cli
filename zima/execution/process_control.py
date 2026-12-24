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

    A ``ProcessLookupError`` from ``os.getpgid`` means the pid was already
    reaped elsewhere; under the ``tree=True`` contract (``start_new_session``
    makes pgid == pid) the group is still addressable, so the fallback is
    ``("pgid", pid)`` — unless that pid leads our own group.  Any other
    ``OSError`` keeps the pid-only fallback.
    """
    if not tree:
        return "pid", pid
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        if pid == os.getpgrp():
            return "pid", pid
        return "pgid", pid
    except OSError:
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


def _windows_taskkill(pid: int, *, force: bool) -> Optional[int]:
    """Run ``taskkill /T`` (optionally ``/F``) against ``pid``.

    Returns the ``taskkill`` exit code when available, or ``None`` if invoking
    ``taskkill`` failed or timed out. Never raises.
    """
    argv = ["taskkill", "/T", "/PID", str(pid)]
    if force:
        argv.insert(1, "/F")
    try:
        completed = subprocess.run(argv, capture_output=True, check=False, timeout=10)
        rc = getattr(completed, "returncode", None)
        return rc if isinstance(rc, int) else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _wait_exit(process: subprocess.Popen, pgid: int, grace: float, child_alive: bool) -> bool:
    """Wait for the direct child (if alive) and its group within a single ``grace`` budget."""
    deadline = time.monotonic() + grace
    if child_alive and not _wait(process, grace):
        return False
    remaining = max(0.0, deadline - time.monotonic())
    return _wait_group_gone(pgid, remaining)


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
    kill_wait = min(grace, TERMINATE_GRACE_SECONDS)
    pid = process.pid

    if sys.platform == "win32":
        # os.getpgid does not exist on Windows, so poll() first is safe here.
        child_alive = process.poll() is None
        if not child_alive:
            # taskkill /T enumerates children through their parent; with the parent
            # gone there is nothing left to walk.
            return OUTCOME_EXITED
        graceful_rejected = False
        if tree:
            rc = _windows_taskkill(pid, force=False)
            # Graceful ``taskkill /T`` fails immediately (non-zero rc) for
            # CREATE_NO_WINDOW console processes without a message loop; skip
            # the futile grace wait and escalate directly to ``/F``.
            graceful_rejected = rc is not None and rc != 0
        else:
            try:
                process.terminate()
            except OSError:
                pass
        if graceful_rejected:
            if process.poll() is not None:
                return OUTCOME_TERMINATED
        elif _wait(process, grace):
            return OUTCOME_TERMINATED
        if tree:
            _windows_taskkill(pid, force=True)
        else:
            try:
                process.kill()
            except OSError:
                pass
        _wait(process, kill_wait)
        return OUTCOME_KILLED

    # POSIX: resolve the group target BEFORE reaping the direct child. poll()
    # reaps a zombie, and a reaped pid no longer answers os.getpgid, so
    # resolving the target after poll() would degrade a dead direct child
    # (whose descendants still live in its group) to a pid-only no-op — the
    # exact scenario the tree contract exists for (#244).
    target = _posix_target(pid, tree)
    child_alive = process.poll() is None
    kind, value = target
    if kind == "pgid":
        if not child_alive and _group_gone(value):
            return OUTCOME_EXITED
        if not _signal(target, signal.SIGTERM) and _group_gone(value):
            return OUTCOME_EXITED
        if _wait_exit(process, value, grace, child_alive):
            return OUTCOME_TERMINATED
        _signal(target, signal.SIGKILL)
        _wait_exit(process, value, kill_wait, child_alive)
        return OUTCOME_KILLED

    if not child_alive:
        return OUTCOME_EXITED
    if _signal(target, signal.SIGTERM):
        if _wait(process, grace):
            return OUTCOME_TERMINATED
    elif process.poll() is not None:
        return OUTCOME_EXITED
    _signal(target, signal.SIGKILL)
    _wait(process, kill_wait)
    return OUTCOME_KILLED
