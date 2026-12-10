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
