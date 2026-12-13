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
        "import time\n" "while True:\n" "    print('tick', flush=True)\n" "    time.sleep(0.05)\n"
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
        handle = _pump_streams(
            proc, lambda tag, line: emitted.append((tag, line)), time.monotonic() + 10
        )
        assert handle.timed_out is False
        assert sum(len(line) for tag, line in emitted if tag == "stderr") == 200_000
        assert ("stdout", "done\n") in emitted
        assert proc.wait(timeout=5) == 0
    finally:
        _reap(proc)


def test_no_deadline_blocks_until_both_eof():
    proc = _spawn(
        "import time\nprint('later', flush=True)\ntime.sleep(0.3)\nprint('end', flush=True)\n"
    )
    try:
        emitted: list[tuple[str, str]] = []
        handle = _pump_streams(proc, lambda tag, line: emitted.append((tag, line)), None)
        assert handle.timed_out is False
        assert emitted == [("stdout", "later\n"), ("stdout", "end\n")]
    finally:
        _reap(proc)


def test_deadline_trips_even_when_output_keeps_flowing():
    """A producer faster than emit must not postpone the deadline indefinitely.

    Without re-checking the deadline after a successful get(), a flood of
    queued lines keeps the loop busy far past the deadline (200 lines * 20 ms
    of emit time would pump for ~4 s past a 0.1 s deadline).
    """

    class FakeProc:
        """Only .stdout/.stderr are needed; both are plain iterators."""

        def __init__(self):
            self.stdout = iter(f"line {i}\n" for i in range(200))
            self.stderr = iter(())

    def emit(tag, line):
        time.sleep(0.02)

    start = time.monotonic()
    handle = _pump_streams(FakeProc(), emit, start + 0.1)
    elapsed = time.monotonic() - start
    assert handle.timed_out is True
    assert elapsed < 2.0


def test_timed_out_handle_drains_every_line_in_stream_order():
    """Tripping the deadline must not reorder captured output (#244 CR round-1).

    Re-queueing the dequeued line at the tail of the queue puts it after later
    lines of the same stream, so ``drain_streams`` would replay it last.  The
    queue must stay untouched after the deadline instead.
    """
    lines = [f"out-{i:02d}\n" for i in range(50)]

    class FakeProc:
        def __init__(self):
            self.stdout = iter(lines)
            self.stderr = iter(())

    emitted: list[tuple[str, str]] = []

    def emit(tag, line):
        emitted.append((tag, line))
        time.sleep(0.002)

    handle = _pump_streams(FakeProc(), emit, time.monotonic() + 0.02)
    assert handle.timed_out is True

    drain_streams(handle, emit, settle_seconds=5.0)

    # Pump-emitted prefix + drained remainder must be the contiguous full order.
    assert [line for tag, line in emitted if tag == "stdout"] == lines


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
