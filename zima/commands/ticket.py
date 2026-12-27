"""CLI commands for Tickets, multi-thread subscriptions, and immutable Mandates (`zima ticket`, #321)."""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.events.ledger import get_events_db_path
from zima.projection.projector import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_EVENTS,
    MAX_EVENTS_LIMIT,
    MAX_MAX_BYTES,
    MIN_MAX_BYTES,
    ThreadProjector,
)
from zima.tickets.store import (
    DEFAULT_TICKET_LIMIT,
    MAX_TICKET_LIMIT,
    VALID_SUBSCRIPTION_MODES,
    VALID_TICKET_STATUSES,
    TicketStore,
)

app = typer.Typer(
    name="ticket",
    help="Inspect and manage Tickets, cross-thread subscriptions, and immutable Mandates",
)
console = Console(legacy_windows=False)


@app.command("create")
def create_cmd(
    title: str = typer.Argument(..., help="Human-readable Ticket title"),
    ticket_id: Optional[str] = typer.Option(
        None,
        "--id",
        help="Optional explicit Ticket ID (default: auto-generated tkt_<hex>)",
    ),
    thread: Optional[str] = typer.Option(
        None,
        "--thread",
        help="Optional initial thread_key to subscribe",
    ),
    mode: str = typer.Option(
        "observe",
        "--mode",
        help="Subscription mode when --thread is provided: observe or authorize",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output created Ticket as JSON"),
) -> None:
    """Create a new Ticket work item (optionally linking an initial Thread)."""
    norm_mode = mode.strip().lower()
    if norm_mode not in VALID_SUBSCRIPTION_MODES:
        console.print(
            f"[red]✗[/red] Invalid --mode '{mode}': expected one of "
            f"{sorted(VALID_SUBSCRIPTION_MODES)}"
        )
        raise typer.Exit(1)

    store = TicketStore(db_path=get_events_db_path())
    try:
        ticket = store.create_ticket(title, ticket_id=ticket_id)
        link = None
        if thread is not None and thread.strip():
            link = store.link_thread(
                ticket.ticket_id, thread.strip(), mode=norm_mode, linked_by="cli"
            )
    except (ValueError, sqlite3.Error) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)

    if as_json:
        payload = ticket.to_dict()
        payload["threads"] = [link.to_dict()] if link is not None else []
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    console.print(
        f"[green]✓[/green] Created ticket [bold cyan]{ticket.ticket_id}[/bold cyan]: {ticket.title}"
    )
    if link is not None:
        console.print(f"  Linked thread `{link.thread_key}` ({link.mode})")


@app.command("list")
def list_cmd(
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help=f"Filter by status ({', '.join(sorted(VALID_TICKET_STATUSES))})",
    ),
    limit: int = typer.Option(
        DEFAULT_TICKET_LIMIT,
        "--limit",
        "-n",
        help=f"Maximum number of tickets to display (1..{MAX_TICKET_LIMIT})",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output tickets as JSON array"),
) -> None:
    """List tracked Tickets from ZIMA_HOME/events.db (read-only)."""
    if not (1 <= limit <= MAX_TICKET_LIMIT):
        console.print(f"[red]✗[/red] Invalid --limit '{limit}': expected 1..{MAX_TICKET_LIMIT}")
        raise typer.Exit(1)
    if status is not None and status.strip().lower() not in VALID_TICKET_STATUSES:
        console.print(
            f"[red]✗[/red] Invalid --status '{status}': expected one of "
            f"{sorted(VALID_TICKET_STATUSES)}"
        )
        raise typer.Exit(1)

    store = TicketStore(db_path=get_events_db_path(), read_only=True)
    try:
        tickets = store.list_tickets(status=status, limit=limit)
    except (ValueError, sqlite3.Error) as exc:
        console.print(f"[red]✗[/red] Failed to read tickets: {exc}")
        raise typer.Exit(1)

    if as_json:
        rows = []
        for t in tickets:
            item = t.to_dict()
            item["threads"] = [lk.to_dict() for lk in store.list_ticket_threads(t.ticket_id)]
            rows.append(item)
        typer.echo(json.dumps(rows, indent=2, ensure_ascii=False))
        return

    if not tickets:
        console.print("[yellow]No tickets found.[/yellow]")
        return

    table = Table(title=f"Tickets ({len(tickets)})")
    table.add_column("Ticket ID", style="cyan", no_wrap=True)
    table.add_column("Status", style="green")
    table.add_column("Threads", justify="right")
    table.add_column("Title")
    table.add_column("Updated At", style="dim")

    for t in tickets:
        threads = store.list_ticket_threads(t.ticket_id)
        table.add_row(
            t.ticket_id,
            t.status,
            str(len(threads)),
            t.title,
            t.updated_at,
        )
    console.print(table)


@app.command("show")
def show_cmd(
    ticket_id: str = typer.Argument(..., help="Ticket ID to inspect"),
    context: bool = typer.Option(
        False,
        "--context",
        help="Print aggregated cross-thread projection context instead of metadata summary",
    ),
    output_format: str = typer.Option(
        "md",
        "--format",
        "-f",
        help="Projection format when --context is set: md or json",
    ),
    limit: int = typer.Option(
        DEFAULT_MAX_EVENTS,
        "--limit",
        "-n",
        help=f"Maximum events for --context projection (1..{MAX_EVENTS_LIMIT})",
    ),
    max_bytes: int = typer.Option(
        DEFAULT_MAX_BYTES,
        "--max-bytes",
        help=f"UTF-8 byte cap for --context Markdown ({MIN_MAX_BYTES}..{MAX_MAX_BYTES})",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Print ticket details, threads, and mandates as JSON"
    ),
) -> None:
    """Show Ticket details, subscribed Threads, immutable Mandates, and execution audits."""
    db_path = get_events_db_path()
    store = TicketStore(db_path=db_path, read_only=True)
    try:
        ticket = store.get_ticket(ticket_id)
    except sqlite3.Error as exc:
        console.print(f"[red]✗[/red] Failed to read ticket '{ticket_id}': {exc}")
        raise typer.Exit(1)

    if ticket is None:
        console.print(f"[red]✗[/red] Ticket '{ticket_id}' not found")
        raise typer.Exit(1)

    if context:
        fmt = output_format.strip().lower()
        if fmt not in {"md", "json"}:
            console.print(
                f"[red]✗[/red] Invalid --format '{output_format}': expected 'md' or 'json'"
            )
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
        try:
            proj = ThreadProjector(db_path=db_path).project_ticket(
                ticket_id, max_events=limit, max_bytes=max_bytes
            )
        except (ValueError, sqlite3.Error) as exc:
            console.print(f"[red]✗[/red] Failed to project ticket '{ticket_id}': {exc}")
            raise typer.Exit(1)
        if fmt == "json":
            typer.echo(proj.json_text, nl=False)
        else:
            typer.echo(proj.markdown, nl=False)
        return

    correlations = store.list_ticket_correlations(ticket_id)
    threads = store.list_ticket_threads(ticket_id)
    mandates = store.list_mandates(ticket_id=ticket_id)
    audits = store.list_execution_audits(ticket_id=ticket_id, latest_only=True)

    if as_json:
        payload = {
            **ticket.to_dict(),
            "correlation_keys": correlations,
            "threads": [lk.to_dict() for lk in threads],
            "mandates": [m.to_dict() for m in mandates],
            "executions": [a.to_dict() for a in audits],
        }
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    console.print(f"[bold cyan]{ticket.ticket_id}[/bold cyan] — {ticket.title}")
    console.print(f"  Status:     {ticket.status}")
    console.print(f"  Created At: {ticket.created_at}")
    console.print(f"  Updated At: {ticket.updated_at}")
    if correlations:
        console.print(
            f"  Correlations: {', '.join(correlations)}",
            markup=False,
            highlight=False,
            soft_wrap=True,
        )

    console.print(f"\n[bold]Subscribed Threads ({len(threads)}):[/bold]")
    if not threads:
        console.print("  [dim](none)[/dim]")
    for lk in threads:
        console.print(f"  - {lk.thread_key}  [magenta]\\[{lk.mode}][/magenta] (by {lk.linked_by})")

    console.print(f"\n[bold]Immutable Mandates ({len(mandates)}):[/bold]")
    if not mandates:
        console.print("  [dim](none)[/dim]")
    for m in mandates:
        console.print(
            f"  - {m.mandate_id}  granted_by={m.granted_by}  "
            f"trigger_event={m.trigger_event_id}  pjob={m.target_pjob or '-'}"
        )

    if audits:
        console.print(f"\n[bold]Mandate Executions ({len(audits)}):[/bold]")
        for a in audits:
            console.print(
                f"  - exec={a.execution_id}  pjob={a.pjob_code}  status={a.status}  "
                f"mandate={a.mandate_id}  trigger_event={a.trigger_event_id}  by={a.granted_by}"
            )


@app.command("link-thread")
def link_thread_cmd(
    ticket_id: str = typer.Argument(..., help="Existing Ticket ID"),
    thread_key: str = typer.Argument(..., help="Thread key to link (e.g. github:pr:owner/repo#42)"),
    mode: str = typer.Option(
        "observe",
        "--mode",
        help="Subscription mode: observe (context-only) or authorize (can trigger execution)",
    ),
    linked_by: str = typer.Option(
        "cli",
        "--by",
        help="Actor recorded as linking the thread",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output link record as JSON"),
) -> None:
    """Link a Thread to a Ticket in observe or authorize mode."""
    norm_mode = mode.strip().lower()
    if norm_mode not in VALID_SUBSCRIPTION_MODES:
        console.print(
            f"[red]✗[/red] Invalid --mode '{mode}': expected one of "
            f"{sorted(VALID_SUBSCRIPTION_MODES)}"
        )
        raise typer.Exit(1)

    store = TicketStore(db_path=get_events_db_path())
    try:
        link = store.link_thread(ticket_id, thread_key, mode=norm_mode, linked_by=linked_by)
    except (ValueError, sqlite3.Error) as exc:
        console.print(f"[red]✗[/red] {exc}")
        raise typer.Exit(1)

    if as_json:
        typer.echo(json.dumps(link.to_dict(), indent=2, ensure_ascii=False))
        return

    console.print(
        f"[green]✓[/green] Linked [cyan]{link.thread_key}[/cyan] -> "
        f"[bold]{link.ticket_id}[/bold] (mode={link.mode})"
    )
