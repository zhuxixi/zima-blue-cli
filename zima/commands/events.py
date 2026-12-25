"""Read-only CLI commands for inspecting the SQLite event ledger (`zima events`, #315)."""

from __future__ import annotations

import json
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.events.ledger import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    EventLedger,
    get_events_db_path,
)
from zima.projection.projector import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_EVENTS,
    MAX_EVENTS_LIMIT,
    MAX_MAX_BYTES,
    MIN_MAX_BYTES,
    ThreadProjector,
)

app = typer.Typer(
    name="events",
    help="Inspect normalized inbound events stored in the local event ledger",
)
console = Console(legacy_windows=False)


@app.command("list")
def list_cmd(
    source: Optional[str] = typer.Option(
        None,
        "--source",
        help="Filter by source identifier (e.g. github, feishu)",
    ),
    thread: Optional[str] = typer.Option(
        None,
        "--thread",
        help="Filter by exact thread_key (e.g. github:pr:owner/repo#123)",
    ),
    event_type: Optional[str] = typer.Option(
        None,
        "--type",
        help="Filter by normalized event_type (e.g. pr.review_requested)",
    ),
    limit: int = typer.Option(
        DEFAULT_LIST_LIMIT,
        "--limit",
        "-n",
        help=f"Maximum number of recent events to display (1..{MAX_LIST_LIMIT})",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print events as JSON array"),
) -> None:
    """List recent normalized events from ZIMA_HOME/events.db."""
    if not (1 <= limit <= MAX_LIST_LIMIT):
        console.print(f"[red]✗[/red] Invalid --limit '{limit}': expected 1..{MAX_LIST_LIMIT}")
        raise typer.Exit(1)

    db_path = get_events_db_path()
    if not db_path.exists():
        if as_json:
            typer.echo("[]")
        else:
            console.print("[yellow]No events recorded yet.[/yellow]")
        return

    ledger = EventLedger(db_path=db_path)
    events = ledger.list_events(
        source=source,
        thread_key=thread,
        event_type=event_type,
        limit=limit,
    )
    if as_json:
        typer.echo(json.dumps([ev.to_dict(include_raw=False) for ev in events], ensure_ascii=False))
        return

    if not events:
        console.print("[yellow]No matching events found.[/yellow]")
        return

    table = Table(title=f"Events ({len(events)})")
    table.add_column("Event ID", style="cyan", no_wrap=True)
    table.add_column("Source", style="green")
    table.add_column("Type")
    table.add_column("Thread Key")
    table.add_column("Actor", style="magenta")
    table.add_column("Received At", style="dim")

    for ev in events:
        table.add_row(
            ev.event_id,
            ev.source,
            ev.event_type,
            ev.thread_key,
            ev.actor,
            ev.received_at,
        )
    console.print(table)


@app.command("show")
def show_cmd(
    event_id: str = typer.Argument(..., help="Event ID to inspect"),
    as_json: bool = typer.Option(False, "--json", help="Print full event envelope as JSON"),
    include_raw: bool = typer.Option(
        False,
        "--raw",
        help="Include raw_payload in human-readable output (always included in --json)",
    ),
) -> None:
    """Show detailed metadata and payload for a single recorded event."""
    db_path = get_events_db_path()
    ev = EventLedger(db_path=db_path).get_by_id(event_id) if db_path.exists() else None
    if ev is None:
        console.print(f"[red]✗[/red] Event '{event_id}' not found")
        raise typer.Exit(1)

    if as_json:
        typer.echo(json.dumps(ev.to_dict(include_raw=True), indent=2, ensure_ascii=False))
        return

    console.print(f"[bold cyan]{ev.event_id}[/bold cyan]")
    console.print(f"  Source:          {ev.source}")
    console.print(f"  Event Type:      {ev.event_type}")
    console.print(f"  Thread Key:      {ev.thread_key}")
    console.print(f"  Actor:           {ev.actor}")
    console.print(f"  Idempotency Key: {ev.idempotency_key}")
    console.print(f"  Occurred At:     {ev.occurred_at}")
    console.print(f"  Received At:     {ev.received_at}")
    console.print("  Payload:")
    typer.echo(json.dumps(ev.payload, indent=2, ensure_ascii=False))
    if include_raw:
        console.print("  Raw Payload:")
        typer.echo(json.dumps(ev.raw_payload, indent=2, ensure_ascii=False))


@app.command("thread")
def thread_cmd(
    thread_key: str = typer.Argument(
        ..., help="Thread key to project chronologically (e.g. github:pr:owner/repo#42)"
    ),
    output_format: str = typer.Option(
        "md",
        "--format",
        "-f",
        help="Projection output format: md or json",
    ),
    limit: int = typer.Option(
        DEFAULT_MAX_EVENTS,
        "--limit",
        "-n",
        help=f"Maximum number of recent thread events to include (1..{MAX_EVENTS_LIMIT})",
    ),
    max_bytes: int = typer.Option(
        DEFAULT_MAX_BYTES,
        "--max-bytes",
        help=f"Maximum UTF-8 byte budget for Markdown projection ({MIN_MAX_BYTES}..{MAX_MAX_BYTES})",
    ),
) -> None:
    """Project chronological read-only context for a single thread_key."""
    fmt = output_format.strip().lower()
    if fmt not in {"md", "json"}:
        console.print(f"[red]✗[/red] Invalid --format '{output_format}': expected 'md' or 'json'")
        raise typer.Exit(1)
    if not (1 <= limit <= MAX_EVENTS_LIMIT):
        console.print(f"[red]✗[/red] Invalid --limit '{limit}': expected 1..{MAX_EVENTS_LIMIT}")
        raise typer.Exit(1)
    if not (MIN_MAX_BYTES <= max_bytes <= MAX_MAX_BYTES):
        console.print(
            f"[red]✗[/red] Invalid --max-bytes '{max_bytes}': "
            f"expected {MIN_MAX_BYTES}..{MAX_MAX_BYTES}"
        )
        raise typer.Exit(1)

    projector = ThreadProjector(db_path=get_events_db_path())
    try:
        projection = projector.project_thread(
            thread_key,
            max_events=limit,
            max_bytes=max_bytes,
        )
    except ValueError as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)

    if fmt == "json":
        typer.echo(projection.json_text, nl=False)
    else:
        typer.echo(projection.markdown, nl=False)
