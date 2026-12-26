"""CLI commands for inspecting, validating, and dry-run testing event routes (`zima route`, #319)."""

from __future__ import annotations

import json
import sqlite3
from typing import List, Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.models.route import RouteConfig
from zima.router.engine import (
    RouteEngine,
    compile_legacy_pjob_routes,
    load_routes_with_errors,
)
from zima.sources.github import is_valid_repo
from zima.utils import validate_code_with_error

app = typer.Typer(
    name="route",
    help="Inspect, validate, and offline dry-run test declarative event routing rules",
)
console = Console(legacy_windows=False)
err_console = Console(stderr=True, legacy_windows=False)


def _route_sort_key(route: RouteConfig) -> tuple[int, int, str]:
    """Total-order sort key tolerant of malformed priority/code values."""
    valid_prio = isinstance(route.priority, int) and not isinstance(route.priority, bool)
    prio = route.priority if valid_prio else 0
    code = str(route.metadata.code) if route.metadata and route.metadata.code is not None else ""
    return (0 if valid_prio else 1, prio, code)


@app.command("list")
def list_cmd(
    as_json: bool = typer.Option(False, "--json", help="Print configured routes as JSON"),
) -> None:
    """List all configured declarative Route entities sorted by priority."""
    loaded, load_errors = load_routes_with_errors()
    for err in load_errors:
        err_console.print(f"[yellow]⚠[/yellow] Skipping invalid route '{err.code}': {err.error}")

    routes = sorted(loaded, key=_route_sort_key)
    if as_json:
        typer.echo(json.dumps([r.to_dict() for r in routes], indent=2, ensure_ascii=False))
        return

    if not routes:
        if load_errors:
            console.print("[yellow]No valid routes loaded.[/yellow]")
        else:
            console.print("[yellow]No routes configured.[/yellow]")
        return

    table = Table(title=f"Event Routes ({len(routes)})")
    table.add_column("Code", style="cyan", no_wrap=True)
    table.add_column("Priority", justify="right")
    table.add_column("Enabled")
    table.add_column("Source")
    table.add_column("Target PJob", style="green")
    table.add_column("Auth Gate")

    for r in routes:
        if r.auth.allow_any_actor is True:
            auth_label = "allowAnyActor"
        elif isinstance(r.auth.allowed_actors, list) and r.auth.allowed_actors:
            auth_label = f"allow({len(r.auth.allowed_actors)})"
        else:
            auth_label = "fail-closed (0 actors)"
        table.add_row(
            str(r.metadata.code or ""),
            str(r.priority),
            "yes" if r.enabled is True else "no",
            str(r.match.source or "*"),
            str(r.target.pjob or ""),
            auth_label,
        )
    console.print(table)


@app.command("show")
def show_cmd(
    code: str = typer.Argument(..., help="Route code"),
    as_json: bool = typer.Option(False, "--json", help="Print route config as JSON"),
) -> None:
    """Show details of a declarative Route configuration."""
    manager = ConfigManager()
    if not manager.config_exists("route", code):
        console.print(f"[red]✗[/red] Route '{code}' not found")
        raise typer.Exit(1)

    loaded, load_errors = load_routes_with_errors(manager, codes=[code])
    if load_errors or not loaded:
        detail = load_errors[0].error if load_errors else "unknown load error"
        console.print(f"[red]✗[/red] Failed to load route '{code}': {detail}")
        raise typer.Exit(1)

    route = loaded[0]
    if as_json:
        typer.echo(json.dumps(route.to_dict(), indent=2, ensure_ascii=False))
        return

    typer.echo(route.to_yaml())


@app.command("validate")
def validate_cmd(
    code: Optional[str] = typer.Argument(None, help="Route code (omit to validate all routes)"),
    resolve_refs: bool = typer.Option(
        False,
        "--resolve-refs",
        help="Also verify that target PJobs exist in local config",
    ),
) -> None:
    """Validate one or all declarative Route configurations."""
    manager = ConfigManager()
    if code is not None:
        if not manager.config_exists("route", code):
            console.print(f"[red]✗[/red] Route '{code}' not found")
            raise typer.Exit(1)
        routes, load_errors = load_routes_with_errors(manager, codes=[code])
    else:
        routes, load_errors = load_routes_with_errors(manager)
        if not routes and not load_errors:
            console.print("[yellow]No routes configured.[/yellow]")
            return

    failed = False
    for err in load_errors:
        failed = True
        console.print(f"[red]✗[/red] Route '{err.code}' invalid:")
        console.print(f"   - Failed to load: {err.error}")

    for route in routes:
        errors = route.validate(resolve_refs=resolve_refs, config_store=manager)
        if errors:
            failed = True
            console.print(f"[red]✗[/red] Route '{route.metadata.code}' invalid:")
            for err in errors:
                console.print(f"   - {err}")
        else:
            console.print(f"[green]✓[/green] Route '{route.metadata.code}' valid")
    if failed:
        raise typer.Exit(1)


@app.command("test")
def test_cmd(
    event_id: str = typer.Argument(..., help="Event ID recorded in ZIMA_HOME/events.db"),
    route: List[str] = typer.Option(
        [],
        "--route",
        help="Evaluate only specific Route code(s) (repeatable; default: all configured routes)",
    ),
    pjob: List[str] = typer.Option(
        [],
        "--pjob",
        help="Simulate legacy --pjob bindings instead of YAML routes (repeatable)",
    ),
    repo: List[str] = typer.Option(
        [],
        "--repo",
        help="Repo binding paired 1:1 with --pjob for legacy route simulation",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Output structured evaluation trace as JSON"
    ),
) -> None:
    """Offline dry-run: explain which route matches or rejects a recorded ledger event."""
    if route and (pjob or repo):
        console.print("[red]✗[/red] Cannot combine --route with legacy --pjob/--repo options")
        raise typer.Exit(1)
    if repo and not pjob:
        console.print("[red]✗[/red] --repo requires at least one --pjob")
        raise typer.Exit(1)

    db_path = get_events_db_path()
    if not db_path.exists():
        console.print(
            f"[red]✗[/red] Event '{event_id}' not found (ledger {db_path} does not exist)"
        )
        raise typer.Exit(1)

    try:
        ledger = EventLedger(db_path=db_path, read_only=True)
        envelope = ledger.get_by_id(event_id)
    except sqlite3.OperationalError as exc:
        console.print(f"[red]✗[/red] Failed to read event ledger ({db_path}): {exc}")
        raise typer.Exit(1)

    if envelope is None:
        console.print(f"[red]✗[/red] Event '{event_id}' not found in {db_path}")
        raise typer.Exit(1)

    routes_to_eval: list[RouteConfig]
    if pjob:
        for pjob_code in pjob:
            ok, err = validate_code_with_error(pjob_code)
            if not ok:
                console.print(f"[red]✗[/red] Invalid --pjob '{pjob_code}': {err}")
                raise typer.Exit(1)
        if repo:
            if len(repo) != len(pjob):
                console.print(
                    f"[red]✗[/red] --repo count ({len(repo)}) must equal --pjob count ({len(pjob)})"
                )
                raise typer.Exit(1)
            for r_val in repo:
                if not is_valid_repo(r_val):
                    console.print(f"[red]✗[/red] Invalid --repo '{r_val}': expected 'owner/name'")
                    raise typer.Exit(1)
            pairs = list(zip(pjob, repo))
        else:
            pairs = [(pjob_code, None) for pjob_code in pjob]
        routes_to_eval = compile_legacy_pjob_routes(pairs)
    else:
        manager = ConfigManager()
        if route:
            for r_code in route:
                if not manager.config_exists("route", r_code):
                    console.print(f"[red]✗[/red] Route '{r_code}' not found")
                    raise typer.Exit(1)
            routes_to_eval, load_errors = load_routes_with_errors(manager, codes=route)
            if load_errors:
                for err in load_errors:
                    console.print(f"[red]✗[/red] Failed to load route '{err.code}': {err.error}")
                raise typer.Exit(1)
        else:
            routes_to_eval, load_errors = load_routes_with_errors(manager)
            for err in load_errors:
                err_console.print(
                    f"[yellow]⚠[/yellow] Skipping invalid route '{err.code}': {err.error}"
                )

    evaluation = RouteEngine(routes_to_eval).evaluate(envelope)

    if as_json:
        typer.echo(json.dumps(evaluation.to_dict(), indent=2, ensure_ascii=False))
        return

    console.print(
        f"[bold cyan]Event {evaluation.event_id}[/bold cyan] "
        f"({evaluation.source} / {evaluation.event_type}, actor={evaluation.actor}, "
        f"thread={evaluation.thread_key})"
    )
    console.print(f"  Outcome: [bold]{evaluation.outcome.upper()}[/bold]")

    if evaluation.matched:
        console.print(f"\n[green]Matched routes ({len(evaluation.matched)}):[/green]")
        for m in evaluation.matched:
            console.print(
                f"  - [cyan]{m.route_code}[/cyan] (priority={m.priority}) -> "
                f"pjob=[bold]{m.pjob_code}[/bold] | {m.reason}"
            )
            if m.variables:
                console.print(f"      variables: {json.dumps(m.variables, ensure_ascii=False)}")

    if evaluation.denied:
        console.print(f"\n[red]Denied routes ({len(evaluation.denied)}):[/red]")
        for d in evaluation.denied:
            console.print(
                f"  - [cyan]{d.route_code}[/cyan] (priority={d.priority}) -> "
                f"pjob=[bold]{d.pjob_code}[/bold] | {d.reason}"
            )

    if evaluation.observed:
        console.print(f"\n[yellow]Observed routes ({len(evaluation.observed)}):[/yellow]")
        for o in evaluation.observed:
            console.print(
                f"  - [cyan]{o.route_code}[/cyan] (priority={o.priority}) -> "
                f"pjob=[bold]{o.pjob_code}[/bold] | {o.reason}"
            )

    if evaluation.skipped:
        console.print(f"\n[dim]Skipped routes ({len(evaluation.skipped)}):[/dim]")
        for s in evaluation.skipped:
            console.print(f"  - {s.route_code} (priority={s.priority}): {s.reason}")
