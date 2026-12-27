"""Integration tests for out-of-process CliPollingSource guardrails (#350)."""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

import pytest

from zima.execution.history import _is_pid_alive
from zima.serve.poller import CliPollingSource
from zima.sources.exceptions import SourcePollError, SourceProtocolError

REPO_ROOT = Path(__file__).resolve().parents[2]


class TestCliPollingSourceIntegration:
    def test_valid_cli_plugin_and_secret_scrubbing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "top-secret-webhook-key")
        monkeypatch.setenv("ZIMA_THREAD_CONTEXT_MD", "/tmp/secret-thread.md")
        monkeypatch.setenv("ZIMA_MANDATE_ID", "mnd_leak_test")

        script = tmp_path / "good_plugin.py"
        script.write_text(
            """
import json, os, sys
req = json.loads(sys.stdin.read())
leaked = [
    k for k in ("ZIMA_WEBHOOK_SECRET", "ZIMA_THREAD_CONTEXT_MD", "ZIMA_MANDATE_ID")
    if k in os.environ
]
if leaked:
    sys.stderr.write("LEAKED:" + ",".join(leaked) + "\\n")
    sys.exit(2)

frame = {
    "type": "event",
    "event": {
        "event_type": "ticket.created",
        "thread_key": "ext:1",
        "actor": "alice",
        "idempotency_key": f"{req['source']}:1",
        "occurred_at": "2026-12-27T09:00:00Z",
        "payload": {
            "received_cursor": req["cursor"],
            "env_cursor": os.environ.get("ZIMA_POLL_CURSOR"),
            "tag": req["config"].get("tag"),
        },
    },
}
sys.stdout.write(json.dumps(frame) + "\\n")
sys.stdout.write(json.dumps({"type": "cursor", "cursor": "next-2", "has_more": False}) + "\\n")
""",
            encoding="utf-8",
        )

        poller = CliPollingSource(
            source_name="ext-tickets",
            command=[sys.executable, str(script)],
            timeout_seconds=10.0,
        )
        batch = poller.poll("prev-1", {"tag": "ops"}, max_events=10)
        assert len(batch.events) == 1
        ev = batch.events[0]
        assert ev.source == "ext-tickets"
        assert ev.payload == {"received_cursor": "prev-1", "env_cursor": "prev-1", "tag": "ops"}
        assert batch.next_cursor == "next-2"
        assert batch.cursor_provided is True

    def test_nonzero_exit_discards_emitted_events_and_redacts_stderr(self, tmp_path):
        script = tmp_path / "fail_plugin.py"
        script.write_text(
            """
import json, sys
sys.stdout.write(json.dumps({
    "type": "event",
    "event": {
        "event_type": "ticket.created",
        "thread_key": "ext:1",
        "actor": "alice",
        "idempotency_key": "ext:1",
    },
}) + "\\n")
sys.stdout.flush()
sys.stderr.write("upstream auth failed with token ghp_0123456789abcdef0123456789abcdef0123\\n")
sys.exit(3)
""",
            encoding="utf-8",
        )
        poller = CliPollingSource(
            source_name="fail-src",
            command=[sys.executable, str(script)],
            timeout_seconds=10.0,
        )
        with pytest.raises(SourcePollError) as exc_info:
            poller.poll(None, {}, max_events=10)
        msg = str(exc_info.value)
        assert "exited with code 3" in msg
        assert "ghp_0123456789abcdef0123456789abcdef0123" not in msg
        assert "[REDACTED]" in msg

    def test_stdout_byte_cap_aborts_and_kills_plugin(self, tmp_path):
        script = tmp_path / "flood_plugin.py"
        script.write_text(
            """
import sys, time
chunk = "x" * 4096
for _ in range(100):
    sys.stdout.write(chunk)
    sys.stdout.flush()
time.sleep(5)
""",
            encoding="utf-8",
        )
        poller = CliPollingSource(
            source_name="flood-src",
            command=[sys.executable, str(script)],
            timeout_seconds=10.0,
            max_output_bytes=2048,
            terminate_grace_seconds=0.5,
        )
        t0 = time.monotonic()
        with pytest.raises(SourceProtocolError, match="max_output_bytes"):
            poller.poll(None, {}, max_events=10)
        assert time.monotonic() - t0 < 5.0

    def test_timeout_kills_entire_process_tree_including_grandchild(self, tmp_path):
        pid_file = tmp_path / "grandchild.pid"
        script = tmp_path / "hang_tree.py"
        script.write_text(
            f"""
import subprocess, sys, time
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
    fh.write(str(child.pid))
time.sleep(60)
""",
            encoding="utf-8",
        )
        poller = CliPollingSource(
            source_name="hang-src",
            command=[sys.executable, str(script)],
            timeout_seconds=0.6,
            terminate_grace_seconds=0.5,
        )
        with pytest.raises(SourcePollError, match="timed out"):
            poller.poll(None, {}, max_events=10)

        assert pid_file.exists()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give OS a short moment to reap the killed grandchild
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline and _is_pid_alive(grandchild_pid):
            time.sleep(0.05)
        assert not _is_pid_alive(grandchild_pid)

    def test_exited_child_with_lingering_pipe_grandchild_fails_and_cleans_up(self, tmp_path):
        pid_file = tmp_path / "linger_grandchild.pid"
        script = tmp_path / "linger_pipe.py"
        script.write_text(
            f"""
import json, subprocess, sys
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
    fh.write(str(child.pid))
sys.stdout.write(json.dumps({{
    "type": "event",
    "event": {{
        "event_type": "ticket.created",
        "thread_key": "linger:1",
        "actor": "alice",
        "idempotency_key": "linger:1",
    }},
}}) + "\\n")
sys.stdout.write(json.dumps({{"type": "cursor", "cursor": "c1"}}) + "\\n")
sys.stdout.flush()
sys.exit(0)
""",
            encoding="utf-8",
        )
        poller = CliPollingSource(
            source_name="linger-src",
            command=[sys.executable, str(script)],
            timeout_seconds=10.0,
            terminate_grace_seconds=0.5,
        )
        with pytest.raises(SourcePollError, match="left stdout/stderr pipes open"):
            poller.poll(None, {}, max_events=10)

        assert pid_file.exists()
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())
        if sys.platform != "win32":
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and _is_pid_alive(grandchild_pid):
                time.sleep(0.05)
            assert not _is_pid_alive(grandchild_pid)
        else:
            from zima.execution.process_control import terminate_pid

            terminate_pid(grandchild_pid, grace_seconds=1.0, tree=True)

    def test_detached_grandchild_holding_pipe_returns_within_bounded_grace(self, tmp_path):
        from zima.execution.process_control import terminate_pid

        pid_file = tmp_path / "detached_grandchild.pid"
        script = tmp_path / "detached_pipe.py"
        script.write_text(
            f"""
import subprocess, sys
kwargs = (
    {{"start_new_session": True}}
    if sys.platform != "win32"
    else {{
        "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW,
        "close_fds": False,
        "stdout": sys.stdout,
        "stderr": sys.stderr,
    }}
)
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(25)"], **kwargs)
with open({str(pid_file)!r}, "w", encoding="utf-8") as fh:
    fh.write(str(child.pid))
sys.exit(0)
""",
            encoding="utf-8",
        )
        poller = CliPollingSource(
            source_name="detached-src",
            command=[sys.executable, str(script)],
            timeout_seconds=10.0,
            terminate_grace_seconds=0.5,
        )
        t0 = time.monotonic()
        try:
            with pytest.raises(SourcePollError, match="left stdout/stderr pipes open"):
                poller.poll(None, {}, max_events=10)
            elapsed = time.monotonic() - t0
            # Must return promptly after bounded reader joins, NOT block for the 25s grandchild
            assert elapsed < 10.0
        finally:
            if pid_file.exists():
                detached_pid = int(pid_file.read_text(encoding="utf-8").strip())
                terminate_pid(detached_pid, grace_seconds=1.0, tree=True)

    def test_stop_event_interrupts_running_plugin(self, tmp_path):
        script = tmp_path / "sleep_plugin.py"
        script.write_text("import time; time.sleep(30)\n", encoding="utf-8")
        stop_ev = threading.Event()
        timer = threading.Timer(0.25, stop_ev.set)
        timer.start()
        try:
            poller = CliPollingSource(
                source_name="stop-src",
                command=[sys.executable, str(script)],
                timeout_seconds=15.0,
                terminate_grace_seconds=0.5,
            )
            t0 = time.monotonic()
            with pytest.raises(SourcePollError, match="interrupted"):
                poller.poll(None, {}, max_events=10, stop_event=stop_ev)
            assert time.monotonic() - t0 < 4.0
        finally:
            timer.cancel()

    def test_example_poll_tickets_script_end_to_end(self, tmp_path):
        example_script = REPO_ROOT / "examples" / "polling-source" / "poll-tickets.py"
        assert example_script.is_file()

        feed_file = tmp_path / "demo-tickets.json"
        feed_file.write_text(
            json.dumps(
                [
                    {
                        "id": 10,
                        "key": "OPS-10",
                        "title": "Latency spike",
                        "severity": "high",
                        "actor": "alice",
                        "occurred_at": "2026-12-27T08:00:00Z",
                    },
                    {
                        "id": 11,
                        "key": "OPS-11",
                        "title": "Cert expiring",
                        "severity": "medium",
                        "actor": "ops-bot",
                        "occurred_at": "2026-12-27T08:05:00Z",
                    },
                ]
            ),
            encoding="utf-8",
        )

        poller = CliPollingSource(
            source_name="ticket-feed",
            command=[sys.executable, str(example_script)],
            timeout_seconds=10.0,
        )
        b1 = poller.poll(None, {"feed_file": str(feed_file)}, max_events=1)
        assert len(b1.events) == 1
        assert b1.events[0].payload["ticket_key"] == "OPS-10"
        assert b1.next_cursor == "10"
        assert b1.has_more is True

        b2 = poller.poll(b1.next_cursor, {"feed_file": str(feed_file)}, max_events=5)
        assert len(b2.events) == 1
        assert b2.events[0].payload["ticket_key"] == "OPS-11"
        assert b2.next_cursor == "11"
        assert b2.has_more is False

        b3 = poller.poll(b2.next_cursor, {"feed_file": str(feed_file)}, max_events=5)
        assert b3.events == []
        assert b3.next_cursor == "11"
