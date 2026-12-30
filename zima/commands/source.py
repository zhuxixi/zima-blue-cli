"""CLI commands for inspecting, validating, and testing Pull event sources (`zima source`, #350)."""

from __future__ import annotations

import json
from typing import List, Optional

import typer
from rich.console import Console
from rich.table import Table

from zima.config.manager import ConfigManager
from zima.events.ledger import get_events_db_path
from zima.models.source import SourceConfig
from zima.plugins.push_source import resolve_installed_pull_spec
from zima.plugins.store import PluginStore
from zima.projection.projector import redact_string, redact_value
from zima.router.engine import RouteEngine, load_routes_from_config
from zima.serve.poller import PollingManager, load_poll_sources_with_errors
from zima.sources.cursor_store import SourceCursorStore
from zima.sources.exceptions import SourceNotFoundError, SourceProtocolError
from zima.sources.registry import get_default_polling_registry, get_default_source_registry
from zima.utils import validate_code_with_error

app = typer.Typer(
    name="source",
    help="Inspect, validate, dry-run poll, and manage Pull event sources and cursors",
)
console = Console(legacy_windows=False)
err_console = Console(stderr=True, legacy_windows=False)


def _print_plain(msg: str, *, err: bool = False) -> None:
    target = err_console if err else console
    target.print(msg, markup=False, highlight=False, soft_wrap=True)


def _effective_source_limits(src: SourceConfig) -> tuple[float, int]:
    """Resolve effective timeout and output byte limits (falling back to installed plugin defaults)."""
    timeout = src.timeout_seconds
    max_bytes = src.max_output_bytes
    if (timeout is None or max_bytes is None) and src.driver.strip().lower() == "plugin":
        try:
            spec = resolve_installed_pull_spec(src.plugin.strip())
        except SourceProtocolError:
            spec = None
        if spec is not None:
            if timeout is None:
                timeout = spec.default_timeout_seconds
            if max_bytes is None:
                max_bytes = spec.default_max_output_bytes
    return (
        float(timeout) if timeout is not None else src.effective_timeout_seconds,
        int(max_bytes) if max_bytes is not None else src.effective_max_output_bytes,
    )


@app.command("list")
def list_cmd(
    as_json: bool = typer.Option(False, "--json", help="Print sources and plugins as JSON"),
) -> None:
    """List configured Pull sources, registered Push sources, and Pull plugins (read-only)."""
    push_sources = list(get_default_source_registry().list())
    pull_plugins = list(get_default_polling_registry().list())
    installed_records, plugin_err = PluginStore(read_only=True).list_records_with_error()
    if plugin_err:
        _print_plain(f"Warning: failed to read installed plugins: {plugin_err}", err=True)
    for rec in installed_records:
        if rec.kind == "push-source" and rec.name not in push_sources:
            push_sources.append(rec.name)
        elif rec.kind == "pull-source" and rec.name not in pull_plugins:
            pull_plugins.append(rec.name)
    push_sources.sort()
    pull_plugins.sort()
    loaded, load_errors = load_poll_sources_with_errors()
    for err in load_errors:
        _print_plain(f"Warning: skipping invalid source '{err.code}': {err.error}", err=True)

    cursor_store = SourceCursorStore(db_path=get_events_db_path(), read_only=True)
    cursors_by_name = {rec.source_name: rec for rec in cursor_store.list_all()}

    if as_json:
        payload = {
            "push_sources": push_sources,
            "pull_plugins": pull_plugins,
            "configured_pull_sources": [
                {
                    "code": src.source_name,
                    "name": src.metadata.name,
                    "enabled": src.enabled,
                    "driver": src.driver,
                    "plugin": src.plugin if src.driver == "plugin" else None,
                    "interval_seconds": src.interval_seconds,
                    "timeout_seconds": _effective_source_limits(src)[0],
                    "cursor": (
                        cursors_by_name[src.source_name].to_dict()
                        if src.source_name in cursors_by_name
                        else None
                    ),
                }
                for src in loaded
            ],
            "load_errors": [{"code": e.code, "error": e.error} for e in load_errors],
        }
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    _print_plain(f"Push EventSources: {', '.join(push_sources) or '(none)'}")
    _print_plain(f"Pull Plugins (zima.polling_sources): {', '.join(pull_plugins) or '(none)'}")

    if not loaded:
        _print_plain("Configured Pull Sources: (none)")
        return

    table = Table(title=f"Configured Pull Sources ({len(loaded)})")
    table.add_column("Code", style="cyan", no_wrap=True)
    table.add_column("Driver")
    table.add_column("Enabled")
    table.add_column("Interval", justify="right")
    table.add_column("Cursor")
    table.add_column("Errors", justify="right")
    table.add_column("Last Poll")

    for src in loaded:
        rec = cursors_by_name.get(src.source_name)
        driver_col = f"plugin:{src.plugin}" if src.driver == "plugin" else "cli"
        table.add_row(
            src.source_name,
            driver_col,
            "yes" if src.enabled else "no",
            f"{src.interval_seconds:g}s",
            (rec.cursor or "-") if rec is not None else "-",
            str(rec.consecutive_errors) if rec is not None else "0",
            (rec.last_poll_at or "-") if rec is not None else "-",
        )
    console.print(table)


@app.command("show")
def show_cmd(
    code: str = typer.Argument(..., help="Pull source configuration code"),
    as_json: bool = typer.Option(False, "--json", help="Print source details as JSON"),
) -> None:
    """Show a configured Pull source and its persisted cursor state (read-only)."""
    is_valid, err_msg = validate_code_with_error(code)
    if not is_valid:
        _print_plain(f"Error: invalid source code '{code}': {err_msg}", err=True)
        raise typer.Exit(1)

    loaded, load_errors = load_poll_sources_with_errors(codes=[code])
    if load_errors or not loaded:
        detail = load_errors[0].error if load_errors else f"Source '{code}' not found"
        _print_plain(f"Error: {detail}", err=True)
        raise typer.Exit(1)

    src = loaded[0]
    cursor_store = SourceCursorStore(db_path=get_events_db_path(), read_only=True)
    rec = cursor_store.get(src.source_name)
    redacted_dict = redact_value(src.to_dict())

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "source": redacted_dict,
                    "cursor": rec.to_dict() if rec is not None else None,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    _print_plain(f"Source: {src.source_name} ({src.metadata.name})")
    _print_plain(f"  Enabled: {src.enabled}")
    _print_plain(f"  Driver: {src.driver}")
    if src.driver == "plugin":
        _print_plain(f"  Plugin: {src.plugin}")
    else:
        _print_plain(f"  Command: {redact_string(' '.join(src.command))}")
        if src.cwd:
            _print_plain(f"  CWD: {src.cwd}")
    eff_timeout, eff_max_bytes = _effective_source_limits(src)
    _print_plain(
        f"  Limits: interval={src.interval_seconds:g}s, timeout={eff_timeout:g}s, "
        f"maxEvents={src.max_events_per_poll}, maxOutputBytes={eff_max_bytes}"
    )
    _print_plain(f"  Backoff: base={src.backoff_base_seconds:g}s, max={src.backoff_max_seconds:g}s")
    if rec is not None:
        _print_plain(f"  Cursor: {rec.cursor if rec.cursor is not None else '(none)'}")
        _print_plain(f"  Last Poll: {rec.last_poll_at or '-'}")
        _print_plain(f"  Last Success: {rec.last_success_at or '-'}")
        _print_plain(f"  Consecutive Errors: {rec.consecutive_errors}")
        if rec.next_poll_at:
            _print_plain(f"  Next Poll At: {rec.next_poll_at}")
        if rec.last_error:
            _print_plain(f"  Last Error: {redact_string(rec.last_error)}")
    else:
        _print_plain("  Cursor: (none persisted)")


@app.command("validate")
def validate_cmd(
    code: Optional[str] = typer.Argument(
        None, help="Optional Pull source code to validate (defaults to all)"
    ),
) -> None:
    """Validate one or all declarative Pull source configurations."""
    if code is not None:
        is_valid, err_msg = validate_code_with_error(code)
        if not is_valid:
            _print_plain(f"Error: invalid source code '{code}': {err_msg}", err=True)
            raise typer.Exit(1)

    loaded, load_errors = load_poll_sources_with_errors(codes=[code] if code is not None else None)
    polling_reg = get_default_polling_registry()

    all_errors: list[tuple[str, str]] = [(e.code, e.error) for e in load_errors]
    valid_count = 0

    for src in loaded:
        if src.driver.strip().lower() == "plugin":
            plugin_name = src.plugin.strip()
            try:
                polling_reg.get(plugin_name)
            except SourceNotFoundError as exc:
                try:
                    spec = resolve_installed_pull_spec(plugin_name)
                except SourceProtocolError as proto_exc:
                    all_errors.append((src.source_name, str(proto_exc)))
                    continue
                if spec is None:
                    all_errors.append((src.source_name, str(exc)))
                    continue
                if src.cwd:
                    all_errors.append(
                        (
                            src.source_name,
                            f"spec.cwd cannot be set when using installed plugin '{plugin_name}'",
                        )
                    )
                    continue
        valid_count += 1

    if not loaded and not all_errors:
        _print_plain("No Pull sources configured.")
        return

    for err_code, err_text in all_errors:
        _print_plain(f"INVALID {err_code}: {err_text}", err=True)

    if all_errors:
        _print_plain(
            f"Validation failed: {len(all_errors)} error(s), {valid_count} valid source(s).",
            err=True,
        )
        raise typer.Exit(1)

    _print_plain(f"Validation passed: {valid_count} Pull source(s) valid.")


@app.command("poll")
def poll_cmd(
    code: str = typer.Argument(..., help="Pull source configuration code"),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Fetch and validate events without writing events.db, advancing cursor, or dispatching",
    ),
    route: List[str] = typer.Option(
        [],
        "--route",
        help="Optional declarative Route code(s) to evaluate on live poll (repeatable)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Print poll result as JSON"),
) -> None:
    """Run a single poll cycle for a Pull source (supports zero-side-effect --dry-run)."""
    is_valid, err_msg = validate_code_with_error(code)
    if not is_valid:
        _print_plain(f"Error: invalid source code '{code}': {err_msg}", err=True)
        raise typer.Exit(1)

    store = ConfigManager()
    loaded, load_errors = load_poll_sources_with_errors(config_store=store, codes=[code])
    if load_errors or not loaded:
        detail = load_errors[0].error if load_errors else f"Source '{code}' not found"
        _print_plain(f"Error: {detail}", err=True)
        raise typer.Exit(1)
    src = loaded[0]

    route_engine: Optional[RouteEngine] = None
    if route and not dry_run:
        try:
            routes = load_routes_from_config(store, codes=route)
            route_engine = RouteEngine(routes)
        except Exception as exc:  # noqa: BLE001
            _print_plain(f"Error loading routes: {redact_string(str(exc))}", err=True)
            raise typer.Exit(1) from exc

    manager = PollingManager([src], route_engine=route_engine)
    result = manager.poll_once(src, dry_run=dry_run)

    if as_json:
        typer.echo(json.dumps(redact_value(result.to_dict()), indent=2, ensure_ascii=False))
    elif not result.ok:
        _print_plain(f"Poll failed for '{src.source_name}': {result.error}", err=True)
    else:
        mode_tag = "DRY-RUN" if dry_run else "LIVE"
        _print_plain(
            f"[{mode_tag}] Polled '{src.source_name}': fetched={result.events_fetched}, "
            f"recorded={result.events_recorded}, duplicate={result.events_duplicate}, "
            f"cursor={result.previous_cursor!r} -> {result.next_cursor!r}, "
            f"has_more={result.has_more}"
        )
        if result.triggered_pjobs:
            _print_plain(f"  Triggered PJobs: {', '.join(result.triggered_pjobs)}")

    if not result.ok:
        raise typer.Exit(1)


@app.command("reset-cursor")
def reset_cursor_cmd(
    code: str = typer.Argument(..., help="Pull source name / code"),
    cursor: Optional[str] = typer.Option(
        None,
        "--cursor",
        help="Optional new cursor value (omit to reset cursor to null)",
    ),
) -> None:
    """Reset or set a Pull source's persisted cursor and clear backoff error state."""
    is_valid, err_msg = validate_code_with_error(code)
    if not is_valid:
        _print_plain(f"Error: invalid source code '{code}': {err_msg}", err=True)
        raise typer.Exit(1)

    store = SourceCursorStore(db_path=get_events_db_path())
    try:
        rec = store.set_cursor(code, cursor)
    except Exception as exc:  # noqa: BLE001
        _print_plain(f"Error resetting cursor for '{code}': {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    _print_plain(
        f"Cursor updated for '{rec.source_name}': "
        f"cursor={rec.cursor!r}, consecutive_errors={rec.consecutive_errors}"
    )
