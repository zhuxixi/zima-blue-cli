"""Host OS autostart service wrapper commands (`zima service`, #314)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console

from zima.serve.process import DEFAULT_SERVE_PORT
from zima.serve.runtime import build_routes
from zima.serve.service import (
    ServiceSpec,
    default_service_name,
    detect_platform,
    get_default_env_file,
    get_service_status,
    install_service,
    render_service_config,
    resolve_zima_command,
    uninstall_service,
    validate_service_name,
)
from zima.utils import get_zima_home

app = typer.Typer(
    name="service",
    help="Thin host OS autostart wrappers (Linux systemd --user and macOS launchd)",
)
console = Console(legacy_windows=False)


def _resolve_platform_or_exit(platform: str) -> str:
    try:
        return detect_platform(platform)
    except ValueError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1) from exc


def _resolve_name_or_exit(name: Optional[str], platform: str) -> str:
    chosen = name if name is not None else default_service_name(platform)
    ok, err = validate_service_name(chosen, platform)
    if not ok:
        console.print(f"[red]✗[/red] {err}")
        raise typer.Exit(1)
    return chosen


def _build_spec_or_exit(
    *,
    platform: str,
    name: Optional[str],
    pjob: List[str],
    repo: List[str],
    smee_url: Optional[str],
    schedule: Optional[str],
    port: int,
    host: str,
    skip_draft: bool,
    allow_no_secret: bool,
    env_file: Optional[Path],
    zima_bin: Optional[str],
) -> ServiceSpec:
    resolved_platform = _resolve_platform_or_exit(platform)
    service_name = _resolve_name_or_exit(name, resolved_platform)
    routes, route_errors = build_routes(pjob, repo)
    if route_errors:
        for err in route_errors:
            console.print(f"[red]✗[/red] {err}")
        raise typer.Exit(1)

    try:
        zima_cmd = resolve_zima_command(zima_bin)
    except ValueError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1) from exc

    zima_home = get_zima_home()
    resolved_env = (
        env_file.expanduser() if env_file is not None else get_default_env_file(zima_home)
    )
    return ServiceSpec(
        platform=resolved_platform,
        service_name=service_name,
        zima_cmd=zima_cmd,
        env_file=resolved_env,
        zima_home=zima_home,
        port=port,
        host=host,
        routes=routes,
        smee_url=smee_url,
        schedule=schedule,
        skip_draft=skip_draft,
        allow_no_secret=allow_no_secret,
    )


@app.command("render")
def render_cmd(
    platform: str = typer.Option(
        "auto",
        "--platform",
        help="Target OS service platform: auto, linux (systemd --user), or macos (launchd)",
    ),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Service name/label (defaults: zima-serve on Linux, io.zima.serve on macOS)",
    ),
    pjob: List[str] = typer.Option([], "--pjob", help="PJob code to trigger (repeatable)"),
    repo: List[str] = typer.Option(
        [],
        "--repo",
        help="Repo (owner/name) paired 1:1 with --pjob; omit for broadcast mode",
    ),
    smee_url: Optional[str] = typer.Option(None, "--smee-url", help="smee.io channel URL"),
    schedule: Optional[str] = typer.Option(
        None,
        "--schedule",
        "-s",
        help="Optional Schedule code to co-host in the gateway",
    ),
    port: int = typer.Option(DEFAULT_SERVE_PORT, "--port", help="Gateway HTTP port"),
    host: str = typer.Option("127.0.0.1", "--host", help="Gateway bind host"),
    skip_draft: bool = typer.Option(True, "--skip-draft/--no-skip-draft", help="Skip draft PRs"),
    allow_no_secret: bool = typer.Option(
        False,
        "--allow-no-secret",
        help="INSECURE: disable HMAC verification (loopback only)",
    ),
    env_file: Optional[Path] = typer.Option(
        None,
        "--env-file",
        help="Path to 0600 env file (default: <ZIMA_HOME>/serve.env)",
    ),
    zima_bin: Optional[str] = typer.Option(
        None,
        "--zima-bin",
        help="Absolute path to zima executable (auto-detected if omitted)",
    ),
) -> None:
    """Render a systemd --user unit or macOS launchd plist to stdout (no files modified)."""
    spec = _build_spec_or_exit(
        platform=platform,
        name=name,
        pjob=pjob,
        repo=repo,
        smee_url=smee_url,
        schedule=schedule,
        port=port,
        host=host,
        skip_draft=skip_draft,
        allow_no_secret=allow_no_secret,
        env_file=env_file,
        zima_bin=zima_bin,
    )
    try:
        rendered = render_service_config(spec)
    except ValueError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1) from exc
    typer.echo(rendered, nl=False)


@app.command("install")
def install_cmd(
    platform: str = typer.Option(
        "auto",
        "--platform",
        help="Target OS service platform: auto, linux, or macos",
    ),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Service name/label (defaults: zima-serve on Linux, io.zima.serve on macOS)",
    ),
    pjob: List[str] = typer.Option([], "--pjob", help="PJob code to trigger (repeatable)"),
    repo: List[str] = typer.Option(
        [],
        "--repo",
        help="Repo (owner/name) paired 1:1 with --pjob; omit for broadcast mode",
    ),
    smee_url: Optional[str] = typer.Option(None, "--smee-url", help="smee.io channel URL"),
    schedule: Optional[str] = typer.Option(
        None,
        "--schedule",
        "-s",
        help="Optional Schedule code to co-host in the gateway",
    ),
    port: int = typer.Option(DEFAULT_SERVE_PORT, "--port", help="Gateway HTTP port"),
    host: str = typer.Option("127.0.0.1", "--host", help="Gateway bind host"),
    skip_draft: bool = typer.Option(True, "--skip-draft/--no-skip-draft", help="Skip draft PRs"),
    allow_no_secret: bool = typer.Option(
        False,
        "--allow-no-secret",
        help="INSECURE: disable HMAC verification (loopback only)",
    ),
    env_file: Optional[Path] = typer.Option(
        None,
        "--env-file",
        help="Path to 0600 env file (default: <ZIMA_HOME>/serve.env)",
    ),
    zima_bin: Optional[str] = typer.Option(
        None,
        "--zima-bin",
        help="Absolute path to zima executable (auto-detected if omitted)",
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Overwrite an existing managed service file (still refuses zima-webhook.service)",
    ),
    start: bool = typer.Option(
        True,
        "--start/--no-start",
        help="Start the service immediately after installing (skipped if webhook secret is unset)",
    ),
) -> None:
    """Install and register the host OS autostart service for `zima serve --foreground`."""
    spec = _build_spec_or_exit(
        platform=platform,
        name=name,
        pjob=pjob,
        repo=repo,
        smee_url=smee_url,
        schedule=schedule,
        port=port,
        host=host,
        skip_draft=skip_draft,
        allow_no_secret=allow_no_secret,
        env_file=env_file,
        zima_bin=zima_bin,
    )
    result = install_service(spec, force=force, start=start)
    if not result.ok:
        console.print(f"[red]✗[/red] {result.error}")
        raise typer.Exit(1)

    console.print(
        f"[green]✓[/green] Installed {result.platform} service '{result.service_name}': "
        f"{result.service_file}"
    )
    if result.env_file_created:
        console.print(f"   Created 0600 env file template: {result.env_file}")
    else:
        console.print(f"   Using 0600 env file: {result.env_file}")
    for warn in result.warnings:
        console.print(f"[yellow]⚠[/yellow] {warn}")
    if result.started:
        console.print("[green]✓[/green] Service enabled and started")
    elif result.pending_secret:
        if result.platform == "linux":
            console.print(
                f"   Next: set ZIMA_WEBHOOK_SECRET in {result.env_file}, then run "
                f"[bold]systemctl --user start {result.service_name}.service[/bold]"
            )
        else:
            console.print(
                f"   Next: set ZIMA_WEBHOOK_SECRET in {result.env_file}, then run "
                f"[bold]zima service install --force ...[/bold] or load the LaunchAgent"
            )
    if result.platform == "linux":
        console.print(
            "   Tip: for headless persistence after logout, ensure "
            "[bold]loginctl enable-linger $USER[/bold] is enabled."
        )


@app.command("uninstall")
def uninstall_cmd(
    platform: str = typer.Option(
        "auto",
        "--platform",
        help="Target OS service platform: auto, linux, or macos",
    ),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Service name/label (defaults: zima-serve on Linux, io.zima.serve on macOS)",
    ),
) -> None:
    """Stop, unregister, and remove the managed OS service file (preserves serve.env)."""
    resolved_platform = _resolve_platform_or_exit(platform)
    service_name = _resolve_name_or_exit(name, resolved_platform)
    result = uninstall_service(resolved_platform, service_name)
    if not result.ok:
        console.print(f"[red]✗[/red] {result.error}")
        raise typer.Exit(1)
    if not result.removed:
        console.print(
            f"[yellow]⚠[/yellow] Service '{result.service_name}' is not installed "
            f"({result.service_file})"
        )
        return
    for warn in result.warnings:
        console.print(f"[yellow]⚠[/yellow] {warn}")
    console.print(
        f"[green]✓[/green] Uninstalled {result.platform} service '{result.service_name}' "
        f"(removed {result.service_file}; serve.env preserved)"
    )


@app.command("status")
def status_cmd(
    platform: str = typer.Option(
        "auto",
        "--platform",
        help="Target OS service platform: auto, linux, or macos",
    ),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Service name/label (defaults: zima-serve on Linux, io.zima.serve on macOS)",
    ),
    port: Optional[int] = typer.Option(
        None,
        "--port",
        help="Gateway HTTP port to probe via /health (default: 8765)",
    ),
    env_file: Optional[Path] = typer.Option(
        None,
        "--env-file",
        help="Env file path to check permissions (default: <ZIMA_HOME>/serve.env)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output status as JSON"),
) -> None:
    """Show OS service registration, serve.env permissions, and live gateway /health status."""
    resolved_platform = _resolve_platform_or_exit(platform)
    service_name = _resolve_name_or_exit(name, resolved_platform)
    if port is not None and not (1 <= port <= 65535):
        console.print(f"[red]✗[/red] Invalid --port '{port}': expected 1..65535")
        raise typer.Exit(1)

    st = get_service_status(
        resolved_platform,
        service_name,
        port=port,
        env_file=env_file.expanduser() if env_file is not None else None,
    )
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "platform": st.platform,
                    "service_name": st.service_name,
                    "service_file": str(st.service_file),
                    "installed": st.installed,
                    "manager_enabled": st.manager_enabled,
                    "manager_active": st.manager_active,
                    "manager_detail": st.manager_detail,
                    "env_file": str(st.env_file) if st.env_file is not None else None,
                    "env_file_ok": st.env_file_ok,
                    "env_file_message": st.env_file_message,
                    "gateway_healthy": st.gateway_healthy,
                    "gateway_pid": st.gateway_pid,
                    "gateway_port": st.gateway_port,
                    "health": st.health,
                },
                ensure_ascii=False,
            )
        )
        return

    state_label = "[green]installed[/green]" if st.installed else "[yellow]not installed[/yellow]"
    console.print(f"Service [bold]{st.service_name}[/bold] ({st.platform}): {state_label}")
    console.print(f"   File: {st.service_file}")
    console.print(
        f"   Manager: enabled={st.manager_enabled}, active={st.manager_active}"
        + (f" ({st.manager_detail})" if st.manager_detail else "")
    )
    env_tag = "[green]ok[/green]" if st.env_file_ok else "[yellow]issue[/yellow]"
    console.print(f"   Env file: {st.env_file} [{env_tag}] {st.env_file_message}")
    if st.gateway_healthy:
        console.print(
            f"   Gateway /health: [green]healthy[/green] "
            f"(PID {st.gateway_pid}, http://127.0.0.1:{st.gateway_port}/health)"
        )
    else:
        console.print(
            f"   Gateway /health: [yellow]unreachable[/yellow] "
            f"(http://127.0.0.1:{st.gateway_port}/health)"
        )
