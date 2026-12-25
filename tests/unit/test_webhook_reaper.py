"""Unit tests for non-blocking webhook wrapper child reaping (#313)."""

from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

from zima.webhook import server as wh_server
from zima.webhook.payload import PullRequestLabeledEvent
from zima.webhook.server import (
    _REAPER_ACTIVE_INTERVAL,
    _REAPER_IDLE_INTERVAL,
    PjobRoute,
    _next_reaper_wait,
    _reap_children,
    _start_reaper_thread,
    trigger_pjobs,
)


class _StubProc:
    def __init__(self, poll_value=None, *, raise_exc: bool = False):
        self._poll_value = poll_value
        self._raise_exc = raise_exc

    def poll(self):
        if self._raise_exc:
            raise OSError("broken handle")
        return self._poll_value


@pytest.fixture(autouse=True)
def _clean_reaper_state():
    with wh_server._state_lock:
        wh_server._spawned_processes.clear()
        wh_server._recent_events.clear()
    yield
    with wh_server._state_lock:
        wh_server._spawned_processes.clear()
        wh_server._recent_events.clear()


class TestAdaptiveReaperHelpers:
    def test_next_reaper_wait_adapts_to_active_children(self):
        assert _next_reaper_wait(True) == _REAPER_ACTIVE_INTERVAL
        assert _next_reaper_wait(False) == _REAPER_IDLE_INTERVAL
        assert _REAPER_ACTIVE_INTERVAL < _REAPER_IDLE_INTERVAL

    def test_reap_children_returns_count_and_drops_finished_and_broken_handles(self):
        running = _StubProc(None)
        done_ok = _StubProc(0)
        done_err = _StubProc(1)
        broken = _StubProc(raise_exc=True)

        with wh_server._state_lock:
            wh_server._spawned_processes.extend([running, done_ok, done_err, broken])

        reaped = _reap_children()
        assert reaped == 3
        with wh_server._state_lock:
            assert wh_server._spawned_processes == [running]

    def test_trigger_pjobs_wakes_reaper_thread_for_real_short_lived_children(self, monkeypatch):
        """Spawn 3 real short-lived subprocesses and confirm background reaping clears
        all handles (and avoids lingering <defunct> zombies on POSIX) within 2 seconds."""
        _start_reaper_thread()

        real_procs: list[subprocess.Popen] = []
        real_popen = subprocess.Popen

        def spawn_short_lived(_args, **kwargs):
            proc = real_popen(
                [sys.executable, "-c", "import time; time.sleep(0.05)"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            real_procs.append(proc)
            return proc

        monkeypatch.setattr(wh_server.subprocess, "Popen", spawn_short_lived)

        for pr_num in (101, 102, 103):
            event = PullRequestLabeledEvent(
                "labeled",
                "zima:needs-review",
                "owner/repo",
                pr_num,
                f"sha-{pr_num}",
                False,
                "open",
            )
            statuses = trigger_pjobs(event, [PjobRoute("demo-cr")])
            assert statuses == {"demo-cr": "ok"}

        assert len(real_procs) == 3

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            with wh_server._state_lock:
                remaining = len(wh_server._spawned_processes)
            if remaining == 0:
                break
            time.sleep(0.05)

        with wh_server._state_lock:
            assert wh_server._spawned_processes == []

        for proc in real_procs:
            assert proc.returncode == 0
            if sys.platform.startswith("linux"):
                stat_file = Path(f"/proc/{proc.pid}/stat")
                if stat_file.exists():
                    # Reaped PID should either be gone or reused (never zombie 'Z').
                    state_token = (
                        stat_file.read_text(encoding="utf-8").rsplit(")", 1)[-1].split()[0]
                    )
                    assert state_token != "Z"
