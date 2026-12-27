"""Unified gateway CLI commands (`zima serve`, #312)."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import List, Optional

import click
import typer
from rich.console import Console

from zima.serve.process import (
    DEFAULT_SERVE_PORT,
    DEFAULT_STARTUP_TIMEOUT,
    DEFAULT_STOP_TIMEOUT,
    get_gateway_status,
    get_log_file,
    read_gateway_logs,
    start_gateway,
    stop_gateway,
)
from zima.serve.runtime import (
    GatewayConfig,
    build_routes,
    run_gateway,
    validate_gateway_config,
)
from zima.serve.service import load_serve_env_file

app = typer.Typer(
    name="serve",
    help="Unified Zima gateway (foreground container mode or self-hosted background mode)",
    invoke_without_command=True,
)
console = Console(legacy_windows=False)


def _enable_line_buffered_stdout() -> None:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except (AttributeError, ValueError, OSError):
        pass


def _build_validated_config(
    *,
    port: int,
    host: str = "127.0.0.1",
    pjob: List[str],
    repo: List[str],
    smee_url: Optional[str],
    secret: Optional[str],
    allow_no_secret: bool,
    skip_draft: bool,
    schedule: Optional[str],
    max_concurrency: Optional[int] = None,
    route_codes: Optional[List[str]] = None,
    poll_sources: Optional[List[str]] = None,
) -> GatewayConfig:
    routes, route_errors = build_routes(pjob, repo)
    if route_errors:
        for err in route_errors:
            console.print(f"[red]✗[/red] {err}")
        raise typer.Exit(1)

    cfg = GatewayConfig(
        port=port,
        host=host,
        routes=routes,
        route_codes=list(route_codes or []),
        poll_sources=list(poll_sources or []),
        secret=secret,
        allow_no_secret=allow_no_secret,
        skip_draft=skip_draft,
        smee_url=smee_url,
        schedule=schedule,
        max_concurrency=max_concurrency,
    )
    errors = validate_gateway_config(cfg)
    if errors:
        for err in errors:
            console.print(f"[red]✗[/red] {err}", highlight=False, soft_wrap=True)
        raise typer.Exit(1)

    if cfg.webhook_enabled and not cfg.secret:
        console.print(
            "[yellow]⚠[/yellow] Running with --allow-no-secret: HMAC signature "
            "verification is DISABLED. Only safe for local loopback — do NOT "
            "expose the server publicly."
        )
    return cfg


@app.callback()
def serve_callback(
    ctx: typer.Context,
    foreground: bool = typer.Option(
        False,
        "--foreground",
        help="Run the unified gateway in the foreground (for Docker, systemd/launchd, or debugging)",
    ),
    pjob: List[str] = typer.Option([], "--pjob", help="PJob code to trigger (repeatable)"),
    repo: List[str] = typer.Option(
        [],
        "--repo",
        help="Repo (owner/name) paired 1:1 with --pjob; omit for broadcast mode",
    ),
    route: List[str] = typer.Option(
        [],
        "--route",
        help="Declarative Route config code to evaluate for inbound events (repeatable)",
    ),
    poll_source: List[str] = typer.Option(
        [],
        "--poll-source",
        help="Declarative Pull Source config code to actively poll (repeatable)",
    ),
    smee_url: Optional[str] = typer.Option(None, "--smee-url", help="smee.io channel URL"),
    port: int = typer.Option(
        DEFAULT_SERVE_PORT,
        "--port",
        envvar="ZIMA_SERVE_PORT",
        help="Local HTTP control/webhook port (or ZIMA_SERVE_PORT env var)",
    ),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        envvar="ZIMA_SERVE_HOST",
        help="Bind host for foreground mode (default 127.0.0.1; use 0.0.0.0 inside containers)",
    ),
    secret: Optional[str] = typer.Option(
        None,
        "--secret",
        help="GitHub webhook secret (prefer ZIMA_WEBHOOK_SECRET env var)",
        envvar="ZIMA_WEBHOOK_SECRET",
        hidden=True,
    ),
    allow_no_secret: bool = typer.Option(
        False,
        "--allow-no-secret",
        help="INSECURE: run webhook receiver without HMAC verification (local loopback only)",
    ),
    skip_draft: bool = typer.Option(True, "--skip-draft/--no-skip-draft", help="Skip draft PRs"),
    schedule: Optional[str] = typer.Option(
        None,
        "--schedule",
        "-s",
        help="Optional Schedule code to run 32-cycle scheduling inside the gateway",
    ),
    env_file: Optional[Path] = typer.Option(
        None,
        "--env-file",
        envvar="ZIMA_SERVE_ENV_FILE",
        help="Optional 0600 KEY=VALUE env file loaded before starting (used by macOS launchd)",
    ),
    max_concurrency: Optional[int] = typer.Option(
        None,
        "--max-concurrency",
        envvar="ZIMA_MAX_CONCURRENCY",
        help="Enable persistent dispatch queue with max concurrent PJob executions (1..64)",
    ),
) -> None:
    """Run unified gateway in foreground (`--foreground`) or manage background instance."""
    if ctx.invoked_subcommand is not None:
        return

    if not foreground:
        console.print(
            "[yellow]ℹ[/yellow] Specify [bold]--foreground[/bold] for foreground/container mode, "
            "or use [bold]zima serve start[/bold] for self-hosted background mode."
        )
        console.print("   Run [bold]zima serve --help[/bold] for all subcommands and options.")
        raise typer.Exit(1)

    if env_file is not None:
        try:
            loaded_env = load_serve_env_file(env_file.expanduser())
        except ValueError as exc:
            console.print(f"[red]✗[/red] {exc}")
            raise typer.Exit(1) from exc
        for key, val in loaded_env.items():
            os.environ[key] = val
        cmd_source = click.core.ParameterSource.COMMANDLINE
        if ctx.get_parameter_source("secret") != cmd_source and "ZIMA_WEBHOOK_SECRET" in loaded_env:
            secret = loaded_env["ZIMA_WEBHOOK_SECRET"] or None
        if ctx.get_parameter_source("host") != cmd_source and "ZIMA_SERVE_HOST" in loaded_env:
            host = loaded_env["ZIMA_SERVE_HOST"]
        if ctx.get_parameter_source("port") != cmd_source and "ZIMA_SERVE_PORT" in loaded_env:
            raw_port = loaded_env["ZIMA_SERVE_PORT"].strip()
            if not raw_port.isascii() or not raw_port.isdigit() or len(raw_port) > 5:
                console.print(
                    f"[red]✗[/red] Invalid ZIMA_SERVE_PORT '{raw_port}' in {env_file}: "
                    "expected an integer between 1 and 65535"
                )
                raise typer.Exit(1)
            port = int(raw_port)
        if (
            ctx.get_parameter_source("max_concurrency") != cmd_source
            and "ZIMA_MAX_CONCURRENCY" in loaded_env
        ):
            raw_conc = loaded_env["ZIMA_MAX_CONCURRENCY"].strip()
            if not raw_conc.isascii() or not raw_conc.isdigit() or len(raw_conc) > 4:
                console.print(
                    f"[red]✗[/red] Invalid ZIMA_MAX_CONCURRENCY '{raw_conc}' in {env_file}: "
                    "expected a positive integer"
                )
                raise typer.Exit(1)
            max_concurrency = int(raw_conc)

    _enable_line_buffered_stdout()
    cfg = _build_validated_config(
        port=port,
        host=host,
        pjob=pjob,
        repo=repo,
        smee_url=smee_url,
        secret=secret,
        allow_no_secret=allow_no_secret,
        skip_draft=skip_draft,
        schedule=schedule,
        max_concurrency=max_concurrency,
        route_codes=route,
        poll_sources=poll_source,
    )

    display_host = "127.0.0.1" if cfg.host.lower() == "localhost" else cfg.host
    health_host = "127.0.0.1" if display_host == "0.0.0.0" else display_host

    def _on_ready() -> None:
        if cfg.smee_url:
            console.print(
                f"[green]✓[/green] Connected to smee.io, forwarding to "
                f"http://{health_host}:{cfg.port}/webhook"
            )
        if cfg.webhook_enabled:
            console.print(
                f"[green]✓[/green] Gateway webhook listening on "
                f"http://{display_host}:{cfg.port}/webhook ({cfg.total_routes_count} route(s))"
            )
        if cfg.poll_sources_enabled:
            console.print(
                f"[green]✓[/green] Gateway pull sources active ({len(cfg.poll_sources)}): "
                f"{', '.join(cfg.poll_sources)}"
            )
        if cfg.schedule:
            console.print(f"[green]✓[/green] Gateway scheduler active (schedule: {cfg.schedule})")
        console.print(
            f"[green]✓[/green] Gateway control plane ready at http://{health_host}:{cfg.port}/health"
        )

    try:
        run_gateway(cfg, on_ready=_on_ready)
    except OSError as exc:
        console.print(f"[red]✗[/red] Failed to start gateway: {exc}")
        raise typer.Exit(1) from exc


@app.command("start")
def start_cmd(
    pjob: List[str] = typer.Option([], "--pjob", help="PJob code to trigger (repeatable)"),
    repo: List[str] = typer.Option(
        [],
        "--repo",
        help="Repo (owner/name) paired 1:1 with --pjob; omit for broadcast mode",
    ),
    route: List[str] = typer.Option(
        [],
        "--route",
        help="Declarative Route config code to evaluate for inbound events (repeatable)",
    ),
    poll_source: List[str] = typer.Option(
        [],
        "--poll-source",
        help="Declarative Pull Source config code to actively poll (repeatable)",
    ),
    smee_url: Optional[str] = typer.Option(None, "--smee-url", help="smee.io channel URL"),
    port: int = typer.Option(
        DEFAULT_SERVE_PORT,
        "--port",
        envvar="ZIMA_SERVE_PORT",
        help="Local HTTP control/webhook port (or ZIMA_SERVE_PORT env var)",
    ),
    secret: Optional[str] = typer.Option(
        None,
        "--secret",
        help="GitHub webhook secret (prefer ZIMA_WEBHOOK_SECRET env var)",
        envvar="ZIMA_WEBHOOK_SECRET",
        hidden=True,
    ),
    allow_no_secret: bool = typer.Option(
        False,
        "--allow-no-secret",
        help="INSECURE: run webhook receiver without HMAC verification (local loopback only)",
    ),
    skip_draft: bool = typer.Option(True, "--skip-draft/--no-skip-draft", help="Skip draft PRs"),
    schedule: Optional[str] = typer.Option(
        None,
        "--schedule",
        "-s",
        help="Optional Schedule code to run 32-cycle scheduling inside the gateway",
    ),
    timeout: float = typer.Option(
        DEFAULT_STARTUP_TIMEOUT,
        "--timeout",
        help="Seconds to wait for /health readiness",
    ),
    max_concurrency: Optional[int] = typer.Option(
        None,
        "--max-concurrency",
        envvar="ZIMA_MAX_CONCURRENCY",
        help="Enable persistent dispatch queue with max concurrent PJob executions (1..64)",
    ),
) -> None:
    """Start the unified gateway as a detached background process (no systemd required)."""
    cfg = _build_validated_config(
        port=port,
        pjob=pjob,
        repo=repo,
        smee_url=smee_url,
        secret=secret,
        allow_no_secret=allow_no_secret,
        skip_draft=skip_draft,
        schedule=schedule,
        max_concurrency=max_concurrency,
        route_codes=route,
        poll_sources=poll_source,
    )
    result = start_gateway(cfg, startup_timeout=timeout)
    if not result.ok:
        prefix = "[yellow]⚠[/yellow]" if result.already_running else "[red]✗[/red]"
        console.print(f"{prefix} {result.error}")
        raise typer.Exit(1)

    console.print(f"[green]✓[/green] Gateway started (PID {result.pid}, port {result.port})")
    if cfg.webhook_enabled:
        console.print(
            f"   Webhook: http://127.0.0.1:{result.port}/webhook "
            f"({cfg.total_routes_count} route(s))"
        )
    if cfg.poll_sources_enabled:
        console.print(f"   Pull Sources: {', '.join(cfg.poll_sources)}")
    if cfg.schedule:
        console.print(f"   Schedule: {cfg.schedule}")
    console.print(f"   Health: http://127.0.0.1:{result.port}/health")
    console.print(f"   Log: {result.log_file}")


def _validate_optional_port(port: Optional[int]) -> None:
    if port is not None and not (1 <= port <= 65535):
        console.print(f"[red]✗[/red] Invalid --port '{port}': expected 1..65535")
        raise typer.Exit(1)


@app.command("stop")
def stop_cmd(
    port: Optional[int] = typer.Option(
        None,
        "--port",
        help="Explicit gateway port to stop (defaults to serve.pid or 8765)",
    ),
    timeout: float = typer.Option(
        DEFAULT_STOP_TIMEOUT,
        "--timeout",
        help="Seconds to wait for graceful /shutdown before escalating",
    ),
) -> None:
    """Stop the background gateway gracefully via POST /shutdown (fallback to process tree kill)."""
    _validate_optional_port(port)
    result = stop_gateway(port=port, timeout=timeout)
    if not result.ok:
        console.print(f"[red]✗[/red] {result.error}")
        raise typer.Exit(1)
    if not result.stopped:
        suffix = " (cleaned stale PID file)" if result.stale_pid_cleaned else ""
        console.print(f"[yellow]⚠[/yellow] Gateway is not running{suffix}")
        raise typer.Exit(0)
    console.print(f"[green]✓[/green] Gateway stopped (PID {result.pid}, method: {result.method})")


@app.command("status")
def status_cmd(
    port: Optional[int] = typer.Option(
        None,
        "--port",
        help="Explicit gateway port to probe (defaults to serve.pid or 8765)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print status as JSON"),
) -> None:
    """Inspect gateway health via GET /health and clean stale PID metadata."""
    _validate_optional_port(port)
    st = get_gateway_status(port=port, clean_stale_pid=True)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "running": st.running,
                    "host": st.host,
                    "port": st.port,
                    "pid": st.pid,
                    "stale_pid_cleaned": st.stale_pid_cleaned,
                    "unreachable_pid": st.unreachable_pid,
                    "health": st.health,
                },
                ensure_ascii=False,
            )
        )
        return

    if not st.running:
        if st.unreachable_pid is not None:
            console.print(
                f"[yellow]Gateway is not healthy[/yellow] "
                f"(PID {st.unreachable_pid} alive, but http://{st.host}:{st.port}/health unreachable)"
            )
            return
        suffix = " (cleaned stale PID file)" if st.stale_pid_cleaned else ""
        console.print(f"[yellow]Gateway is not running[/yellow]{suffix}")
        return

    health = st.health or {}
    console.print(f"[green]Gateway is running[/green] (PID {st.pid}, http://{st.host}:{st.port})")
    console.print(f"   Version: {health.get('version', 'unknown')}")
    console.print(f"   Uptime: {health.get('uptime_seconds', 0)}s")
    console.print(
        f"   Webhook: {'enabled' if health.get('webhook_enabled', True) else 'disabled'} "
        f"({health.get('routes_count', 0)} route(s))"
    )
    smee = health.get("smee") or {}
    if smee.get("enabled"):
        console.print(f"   Smee: {smee.get('status', 'unknown')}")
    sched = health.get("schedule") or {}
    if sched.get("enabled"):
        console.print(
            f"   Schedule: {sched.get('code')} "
            f"(running={sched.get('running')}, cycle={sched.get('current_cycle')}, "
            f"stage={sched.get('current_stage')}, active_pjobs={sched.get('active_pjobs', [])})"
        )
    pollers = health.get("pollers") or {}
    if isinstance(pollers, dict) and pollers:
        summary = ", ".join(
            f"{name}({info.get('status', 'unknown')}, errors={info.get('consecutive_errors', 0)})"
            for name, info in sorted(pollers.items())
            if isinstance(info, dict)
        )
        console.print(f"   Pull Sources: {summary}", markup=False, highlight=False, soft_wrap=True)


@app.command("logs")
def logs_cmd(
    tail: int = typer.Option(50, "--tail", "-n", help="Number of trailing lines to show"),
) -> None:
    """Show trailing lines from the background gateway log file."""
    log_path = get_log_file()
    if not log_path.exists():
        console.print("[yellow]No gateway logs found[/yellow]")
        raise typer.Exit(0)
    try:
        lines = read_gateway_logs(tail=tail, log_file=log_path)
    except OSError as exc:
        console.print(f"[red]✗[/red] Cannot read log file: {exc}")
        raise typer.Exit(1) from exc
    for line in lines:
        typer.echo(line)
