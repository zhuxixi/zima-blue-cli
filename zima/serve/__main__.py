"""Detached child entry point for ``zima serve start`` (``python -m zima.serve``)."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from zima.serve.runtime import GatewayConfig, build_routes, run_gateway
from zima.utils import setup_windows_utf8

setup_windows_utf8()


def _enable_line_buffered_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(line_buffering=True)
        except (AttributeError, ValueError, OSError):
            pass


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Zima Unified Gateway Runner")
    parser.add_argument("--port", type=int, default=8765, help="Local HTTP port")
    parser.add_argument("--pjob", action="append", default=[], help="PJob code (repeatable)")
    parser.add_argument("--repo", action="append", default=[], help="Repo binding (repeatable)")
    parser.add_argument(
        "--route",
        action="append",
        default=[],
        help="Declarative Route config code (repeatable)",
    )
    parser.add_argument(
        "--poll-source",
        action="append",
        default=[],
        help="Declarative Pull Source config code (repeatable)",
    )
    parser.add_argument("--smee-url", default=None, help="smee.io channel URL")
    parser.add_argument("--allow-no-secret", action="store_true", help="Disable HMAC check")
    parser.add_argument(
        "--no-skip-draft",
        action="store_true",
        help="Trigger webhook reviews on draft PRs too",
    )
    parser.add_argument("--schedule", default=None, help="Schedule code for 32-cycle loop")
    parser.add_argument("--pid-file", default=None, help="Path to gateway PID JSON file")
    parser.add_argument(
        "--max-concurrency",
        type=int,
        default=None,
        help="Enable persistent dispatch queue with max global concurrency",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    _enable_line_buffered_streams()
    args = parse_args(argv)
    routes, route_errors = build_routes(args.pjob, args.repo)
    if route_errors:
        for err in route_errors:
            print(f"[serve] {err}", file=sys.stderr)
        return 1

    secret = os.environ.get("ZIMA_WEBHOOK_SECRET") or None
    cfg = GatewayConfig(
        port=args.port,
        routes=routes,
        route_codes=list(args.route),
        poll_sources=list(args.poll_source),
        secret=secret,
        allow_no_secret=args.allow_no_secret,
        skip_draft=not args.no_skip_draft,
        smee_url=args.smee_url,
        schedule=args.schedule,
        pid_file=Path(args.pid_file) if args.pid_file else None,
        max_concurrency=args.max_concurrency,
    )

    def _log_ready() -> None:
        parts = [f"port={cfg.port}", f"pid={os.getpid()}"]
        if cfg.webhook_enabled:
            parts.append(f"webhook={cfg.total_routes_count} route(s)")
        if cfg.poll_sources_enabled:
            parts.append(f"poll_sources={len(cfg.poll_sources)}")
        if cfg.smee_url:
            parts.append("smee=on")
        if cfg.schedule:
            parts.append(f"schedule={cfg.schedule}")
        print(f"[serve] gateway listening ({', '.join(parts)})", flush=True)

    try:
        run_gateway(cfg, on_ready=_log_ready)
    except ValueError as exc:
        print(f"[serve] configuration error: {exc}", file=sys.stderr, flush=True)
        return 1
    except OSError as exc:
        print(f"[serve] failed to start gateway: {exc}", file=sys.stderr, flush=True)
        return 1
    print(f"[serve] gateway stopped (pid={os.getpid()})", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
