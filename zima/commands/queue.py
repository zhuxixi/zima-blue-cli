"""Read-only CLI commands for inspecting the persistent dispatch queue (`zima queue`, #317)."""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.events.ledger import get_events_db_path
from zima.queue.store import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    VALID_QUEUE_STATUSES,
    DispatchQueueStore,
)

app = typer.Typer(
    name="queue",
    help="Inspect persistent dispatch queue status, running tasks, and dead letters",
)
console = Console(legacy_windows=False)


@app.command("status")
def status_cmd(
    as_json: bool = typer.Option(False, "--json", help="Print queue status summary as JSON"),
) -> None:
    """Show aggregate counts for pending, running, done, failed, and dead-letter tasks."""
    db_path = get_events_db_path()
    try:
        store = DispatchQueueStore(db_path=db_path, read_only=True)
        stats = store.get_stats()
    except sqlite3.OperationalError as exc:
        console.print(f"[red]✗[/red] Failed to read dispatch queue ({db_path}): {exc}")
        raise typer.Exit(1)

    if as_json:
        payload = {
            "db_path": str(db_path),
            "db_exists": db_path.exists(),
            **stats.to_dict(),
        }
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    table = Table(title="Dispatch Queue Status")
    table.add_column("State", style="cyan")
    table.add_column("Count", justify="right", style="bold")
    table.add_row("pending", str(stats.pending))
    table.add_row("running", str(stats.running))
    table.add_row("done", str(stats.done))
    table.add_row("failed", str(stats.failed))
    table.add_row("dead_letter", str(stats.dead_letter))
    table.add_row("total", str(stats.total))
    console.print(table)
    if stats.active_threads:
        console.print(f"Active thread locks ({len(stats.active_threads)}):")
        for thread_key in stats.active_threads:
            console.print(f"  - {thread_key}")


@app.command("list")
def list_cmd(
    status: Optional[str] = typer.Option(
        None,
        "--status",
        help="Filter by task status (pending|running|done|failed|dead_letter)",
    ),
    thread: Optional[str] = typer.Option(
        None,
        "--thread",
        help="Filter by exact thread_key (e.g. github:pr:owner/repo#42)",
    ),
    limit: int = typer.Option(
        DEFAULT_LIST_LIMIT,
        "--limit",
        "-n",
        help=f"Maximum number of tasks to display (1..{MAX_LIST_LIMIT})",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print tasks as a JSON array"),
) -> None:
    """List tasks stored in the persistent dispatch queue (newest first)."""
    if not (1 <= limit <= MAX_LIST_LIMIT):
        console.print(f"[red]✗[/red] Invalid --limit '{limit}': expected 1..{MAX_LIST_LIMIT}")
        raise typer.Exit(1)
    if status is not None and status.strip().lower() not in VALID_QUEUE_STATUSES:
        console.print(
            f"[red]✗[/red] Invalid --status '{status}': expected one of "
            f"{', '.join(sorted(VALID_QUEUE_STATUSES))}"
        )
        raise typer.Exit(1)

    db_path = get_events_db_path()
    try:
        store = DispatchQueueStore(db_path=db_path, read_only=True)
        tasks = store.list_tasks(status=status, thread_key=thread, limit=limit)
    except sqlite3.OperationalError as exc:
        console.print(f"[red]✗[/red] Failed to read dispatch queue ({db_path}): {exc}")
        raise typer.Exit(1)

    if as_json:
        typer.echo(json.dumps([t.to_dict() for t in tasks], ensure_ascii=False))
        return

    if not tasks:
        console.print("[yellow]No dispatch queue tasks found.[/yellow]")
        return

    table = Table(title=f"Dispatch Queue Tasks ({len(tasks)})")
    table.add_column("Task ID", style="cyan", no_wrap=True)
    table.add_column("Status", style="green")
    table.add_column("PJob")
    table.add_column("Thread Key")
    table.add_column("Attempts", justify="right")
    table.add_column("PID", justify="right")
    table.add_column("Updated At", style="dim")

    for t in tasks:
        table.add_row(
            t.task_id,
            t.status,
            t.pjob_code,
            t.thread_key,
            f"{t.attempts}/{t.max_attempts}",
            str(t.pid) if t.pid is not None else "-",
            t.updated_at,
        )
    console.print(table)
