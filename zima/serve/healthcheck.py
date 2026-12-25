"""Container HEALTHCHECK entry point (`python -m zima.serve.healthcheck`, #313).

Reuses the single-source-of-truth loopback probe :func:`http_health_check`
(which explicitly bypasses ``HTTP_PROXY`` / ``ALL_PROXY`` and validates the
``zima-serve`` control-plane JSON contract) so Docker images do not need
``curl`` or ``wget`` installed.
"""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Mapping
from typing import Any, Callable, Optional

from zima.serve.process import DEFAULT_SERVE_PORT, http_health_check

DEFAULT_HEALTHCHECK_TIMEOUT: float = 3.0


def resolve_healthcheck_port(
    port_arg: Optional[int] = None,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[int]:
    """Resolve and validate the target gateway port (fail-closed -> ``None``).

    Precedence: explicit ``port_arg`` -> ``ZIMA_SERVE_PORT`` env var ->
    :data:`DEFAULT_SERVE_PORT` (8765).
    """
    if port_arg is not None:
        if isinstance(port_arg, bool) or not isinstance(port_arg, int):
            return None
        return port_arg if 1 <= port_arg <= 65535 else None

    source = os.environ if env is None else env
    raw = source.get("ZIMA_SERVE_PORT")
    if raw is None or raw.strip() == "":
        return DEFAULT_SERVE_PORT
    cleaned = raw.strip()
    if not cleaned.isascii() or not cleaned.isdigit() or len(cleaned) > 5:
        return None
    port = int(cleaned)
    return port if 1 <= port <= 65535 else None


def run_healthcheck(
    port: Optional[int] = None,
    *,
    timeout: float = DEFAULT_HEALTHCHECK_TIMEOUT,
    probe_fn: Optional[Callable[..., Optional[dict[str, Any]]]] = None,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    """Probe the local Zima gateway and return process exit code ``0`` or ``1``."""
    resolved_port = resolve_healthcheck_port(port, env=env)
    if resolved_port is None:
        return 1
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        return 1
    probe = http_health_check if probe_fn is None else probe_fn
    health = probe("127.0.0.1", resolved_port, timeout=float(timeout))
    return 0 if health is not None else 1


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    """Parse CLI options for ``python -m zima.serve.healthcheck``."""
    parser = argparse.ArgumentParser(description="Zima gateway container HEALTHCHECK probe")
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Gateway port to probe (defaults to ZIMA_SERVE_PORT or 8765)",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_HEALTHCHECK_TIMEOUT,
        help="HTTP probe timeout in seconds",
    )
    return parser.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    """CLI entry point for container ``HEALTHCHECK``."""
    args = parse_args(argv)
    return run_healthcheck(port=args.port, timeout=args.timeout)


if __name__ == "__main__":
    sys.exit(main())
