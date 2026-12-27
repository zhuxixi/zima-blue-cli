"""Read-only CLI commands for inspecting the SQLite event ledger (`zima events`, #315)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.events.ledger import (
    DEFAULT_LIST_LIMIT,
    MAX_LIST_LIMIT,
    EventLedger,
    get_events_db_path,
)
from zima.events.semantic import (
    SEMANTIC_SCHEMA_VERSION,
    format_schema_json,
    validate_semantic_envelope,
)
from zima.projection.projector import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_EVENTS,
    MAX_EVENTS_LIMIT,
    MAX_MAX_BYTES,
    MIN_MAX_BYTES,
    ThreadProjector,
    redact_string,
)

app = typer.Typer(
    name="events",
    help="Inspect normalized inbound events stored in the local event ledger",
)
console = Console(legacy_windows=False)
err_console = Console(stderr=True, legacy_windows=False)
_MAX_CONTRACT_INPUT_BYTES: int = 10_485_760  # 10 MiB


def _print_plain(msg: str, *, err: bool = False) -> None:
    target = err_console if err else console
    target.print(msg, markup=False, highlight=False, soft_wrap=True)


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


def _parse_contract_samples(raw_text: str) -> tuple[list[tuple[int, Any]], list[str]]:
    """Parse JSON object, JSON array, or JSONL (including CLI Pull frames) into indexed samples."""
    stripped = raw_text.strip()
    if not stripped:
        return [], ["Input is empty; expected a JSON object, JSON array, or JSONL event stream"]

    # Try full-document JSON first (object or array).
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        parsed = None

    if parsed is not None:
        if isinstance(parsed, dict):
            if parsed.get("type") == "event" and isinstance(parsed.get("event"), dict):
                return [(1, parsed["event"])], []
            if parsed.get("type") == "cursor":
                return [], ["Input contains only a CLI cursor frame and no event objects"]
            return [(1, parsed)], []
        if isinstance(parsed, list):
            if not parsed:
                return [], ["JSON array is empty; expected at least one event object"]
            samples: list[tuple[int, Any]] = []
            for idx, item in enumerate(parsed, start=1):
                if isinstance(item, dict) and item.get("type") == "cursor":
                    continue
                if (
                    isinstance(item, dict)
                    and item.get("type") == "event"
                    and isinstance(item.get("event"), dict)
                ):
                    samples.append((idx, item["event"]))
                else:
                    samples.append((idx, item))
            if not samples:
                return [], ["Input contains no event objects"]
            return samples, []
        return [], [f"Expected a JSON object, array, or JSONL (got {type(parsed).__name__})"]

    # Fall back to JSONL line-by-line parsing (supports #350 CLI/stdio JSONL streams directly).
    samples = []
    parse_errors: list[str] = []
    for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            parse_errors.append(f"Line {line_no}: invalid JSON: {exc}")
            continue
        if isinstance(obj, dict) and obj.get("type") == "cursor":
            continue
        if (
            isinstance(obj, dict)
            and obj.get("type") == "event"
            and isinstance(obj.get("event"), dict)
        ):
            samples.append((line_no, obj["event"]))
        else:
            samples.append((line_no, obj))
    if not samples and not parse_errors:
        parse_errors.append("Input contains no event objects")
    return samples, parse_errors


@app.command("validate-contract")
def validate_contract_cmd(
    input_path: Optional[str] = typer.Argument(
        None,
        help="Path to JSON/JSONL event sample file, or '-' for stdin (omit with --schema)",
    ),
    schema: bool = typer.Option(
        False,
        "--schema",
        help="Print the authoritative zima.semantic/v1 JSON Schema (Draft 2020-12) and exit",
    ),
    project: bool = typer.Option(
        False,
        "--project",
        help="Render an offline redacted Markdown projection preview for validated events",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print validation report as JSON"),
) -> None:
    """Offline validator for plugin EventEnvelope & zima.semantic/v1 projection contract."""
    if schema:
        typer.echo(format_schema_json(), nl=False)
        return

    if not input_path:
        _print_plain(
            "Error: provide an input file path (or '-' for stdin), or pass --schema.",
            err=True,
        )
        raise typer.Exit(1)

    try:
        if input_path == "-":
            raw_bytes = sys.stdin.buffer.read(_MAX_CONTRACT_INPUT_BYTES + 1)
        else:
            path = Path(input_path).expanduser()
            if not path.is_file():
                _print_plain(f"Error: file not found: {path}", err=True)
                raise typer.Exit(1)
            if path.stat().st_size > _MAX_CONTRACT_INPUT_BYTES:
                _print_plain(
                    f"Error: input exceeds maximum size ({_MAX_CONTRACT_INPUT_BYTES} bytes)",
                    err=True,
                )
                raise typer.Exit(1)
            raw_bytes = path.read_bytes()
    except OSError as exc:
        _print_plain(f"Error reading input: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    if len(raw_bytes) > _MAX_CONTRACT_INPUT_BYTES:
        _print_plain(
            f"Error: input exceeds maximum size ({_MAX_CONTRACT_INPUT_BYTES} bytes)",
            err=True,
        )
        raise typer.Exit(1)

    try:
        raw_text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        _print_plain(f"Error: input is not valid UTF-8: {exc}", err=True)
        raise typer.Exit(1) from exc

    samples, parse_errors = _parse_contract_samples(raw_text)
    reports = []
    valid_envelopes = []
    all_ok = len(parse_errors) == 0

    for item_idx, sample in samples:
        rep = validate_semantic_envelope(sample)
        reports.append((item_idx, rep))
        if rep.valid and rep.envelope is not None:
            valid_envelopes.append(rep.envelope)
        else:
            all_ok = False

    projections_md: dict[str, str] = {}
    if project and valid_envelopes:
        projector = ThreadProjector()
        by_thread: dict[str, list[Any]] = {}
        for env in valid_envelopes:
            by_thread.setdefault(env.thread_key, []).append(env)
        for tkey, envs in by_thread.items():
            projections_md[tkey] = projector.project_events(tkey, envs).markdown

    if as_json:
        payload: dict[str, Any] = {
            "valid": all_ok,
            "schema_version": SEMANTIC_SCHEMA_VERSION,
            "checked": len(reports),
            "parse_errors": parse_errors,
            "results": [{"index": idx, **rep.to_dict()} for idx, rep in reports],
        }
        if project:
            payload["projections"] = projections_md
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        if not all_ok:
            raise typer.Exit(1)
        return

    for p_err in parse_errors:
        _print_plain(f"INVALID: {redact_string(p_err)}", err=True)

    for idx, rep in reports:
        if rep.valid:
            sem_tag = "semantic=yes" if rep.has_semantic_fields else "semantic=legacy-fallback"
            _print_plain(
                f"VALID [#{idx}] source={rep.envelope.source if rep.envelope else '?'} "
                f"thread={rep.envelope.thread_key if rep.envelope else '?'} ({sem_tag})"
            )
            for warn in rep.warnings:
                _print_plain(f"  WARN: {redact_string(warn)}")
        else:
            _print_plain(f"INVALID [#{idx}]:", err=True)
            for err_msg in rep.errors:
                _print_plain(f"  - {redact_string(err_msg)}", err=True)

    if project and projections_md:
        for tkey, md in projections_md.items():
            _print_plain(f"\n--- Offline Projection Preview ({tkey}) ---")
            typer.echo(md, nl=False)

    if not all_ok:
        raise typer.Exit(1)
    _print_plain(
        f"Contract validation passed: {len(reports)} event(s) valid ({SEMANTIC_SCHEMA_VERSION})."
    )
