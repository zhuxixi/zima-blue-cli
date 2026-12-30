"""CLI commands for Zima private Git plugin lifecycle management (`zima plugin`, #368)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.markup import escape as escape_markup
from rich.table import Table

from zima.plugins.installer import (
    PluginInstallError,
    install_plugin,
    remove_plugin,
    update_plugin,
    validate_plugin_target,
)
from zima.plugins.manifest import redact_git_url
from zima.plugins.scaffold import VALID_SCAFFOLD_TYPES, PluginScaffoldError, init_plugin_repo
from zima.plugins.store import PluginStore, PluginStoreError
from zima.projection.projector import redact_string

app = typer.Typer(
    name="plugin",
    help="Initialize, install, validate, update, and remove private Git plugins",
)
console = Console(legacy_windows=False)
err_console = Console(stderr=True, legacy_windows=False)


def _print_plain(msg: str, *, err: bool = False) -> None:
    target = err_console if err else console
    target.print(msg, markup=False, highlight=False, soft_wrap=True)


@app.command("init")
def init_cmd(
    name: str = typer.Argument(..., help="Plugin code (lowercase letters, digits, hyphens)"),
    plugin_type: str = typer.Option(
        "pull-python",
        "--type",
        "-t",
        help=f"Plugin template type ({', '.join(sorted(VALID_SCAFFOLD_TYPES))})",
    ),
    directory: Optional[Path] = typer.Option(
        None,
        "--dir",
        "-d",
        help="Target directory (defaults to ./zima-plugin-<name>)",
    ),
    description: str = typer.Option(
        "",
        "--description",
        help="Short plugin description written into zima-plugin.yaml",
    ),
    no_git: bool = typer.Option(
        False,
        "--no-git",
        help="Skip running `git init` in the generated plugin directory",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output scaffold result as JSON"),
) -> None:
    """Initialize a standard Zima plugin Git repository skeleton."""
    target_dir = directory if directory is not None else Path.cwd() / f"zima-plugin-{name}"
    try:
        result = init_plugin_repo(
            name,
            plugin_type=plugin_type,
            target_dir=target_dir,
            description=description,
            init_git=not no_git,
        )
    except PluginScaffoldError as exc:
        _print_plain(f"Error: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "code": result.code,
                    "type": result.plugin_type,
                    "target_dir": str(result.target_dir),
                    "files_created": list(result.files_created),
                    "git_initialized": result.git_initialized,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    _print_plain(
        f"Initialized plugin repository '{result.code}' ({result.plugin_type}) at {result.target_dir}"
    )
    for rel in result.files_created:
        _print_plain(f"  + {rel}")
    if result.git_initialized:
        _print_plain(
            "  Git repository initialized. Push to your internal GitLab/Git server when ready."
        )
    _print_plain(f"Next: zima plugin validate {result.target_dir}")


@app.command("install")
def install_cmd(
    source: str = typer.Argument(
        ..., help="Git URL (SSH/HTTPS) or local Git repository path containing zima-plugin.yaml"
    ),
    ref: Optional[str] = typer.Option(
        None,
        "--ref",
        help="Optional Git tag, branch, or commit SHA to pin",
    ),
    name: Optional[str] = typer.Option(
        None,
        "--name",
        help="Optional local plugin alias overriding metadata.code",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output installation record as JSON"),
) -> None:
    """Install a plugin from a private Git repository into <ZIMA_HOME>/plugins/."""
    try:
        outcome = install_plugin(source, ref=ref, name_override=name)
    except (PluginInstallError, PluginStoreError) as exc:
        _print_plain(f"Error: {redact_string(redact_git_url(str(exc)))}", err=True)
        raise typer.Exit(1) from exc

    rec = outcome.record
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "plugin": rec.to_dict(),
                    "plugin_dir": str(outcome.plugin_dir),
                    "venv_created": outcome.venv_created,
                    "deps_installed": outcome.deps_installed,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    _print_plain(
        f"Installed plugin '{rec.name}' ({rec.kind}, runtime={rec.runtime}, "
        f"version={rec.version}, commit={rec.short_sha})"
    )
    _print_plain(f"  Location: {outcome.plugin_dir}")
    if outcome.venv_created:
        deps_note = "dependencies installed" if outcome.deps_installed else "zero external deps"
        _print_plain(f"  Isolated .venv: ready ({deps_note})")
    if rec.kind == "pull-source":
        _print_plain(
            f"  Next: reference `driver: plugin` + `plugin: {rec.name}` in "
            f"<ZIMA_HOME>/configs/sources/<source>.yaml"
        )
    elif rec.kind == "push-source":
        _print_plain(
            f"  Next: webhook endpoint available at POST /webhook/{rec.name} in `zima serve`"
        )


@app.command("list")
def list_cmd(
    as_json: bool = typer.Option(False, "--json", help="Output installed plugins as JSON"),
) -> None:
    """List installed plugins in <ZIMA_HOME>/plugins/ (read-only)."""
    store = PluginStore(read_only=True)
    try:
        records = store.list_records()
    except PluginStoreError as exc:
        _print_plain(f"Error: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    if as_json:
        safe_records = []
        for rec in records:
            item = rec.to_dict()
            item["source_url"] = redact_git_url(rec.source_url)
            safe_records.append(item)
        typer.echo(json.dumps(safe_records, indent=2, ensure_ascii=False))
        return

    if not records:
        _print_plain("No plugins installed.")
        return

    table = Table(title=f"Installed Plugins ({len(records)})")
    table.add_column("Name", style="cyan", no_wrap=True)
    table.add_column("Kind")
    table.add_column("Runtime")
    table.add_column("Version")
    table.add_column("Commit", no_wrap=True)
    table.add_column("Source")

    for rec in records:
        table.add_row(
            escape_markup(rec.name),
            escape_markup(rec.kind),
            escape_markup(rec.runtime),
            escape_markup(rec.version),
            escape_markup(rec.short_sha),
            escape_markup(redact_git_url(rec.source_url)),
        )
    console.print(table)


@app.command("show")
def show_cmd(
    name: str = typer.Argument(..., help="Installed plugin name"),
    as_json: bool = typer.Option(False, "--json", help="Output plugin details as JSON"),
) -> None:
    """Show metadata, pinned commit, and manifest for an installed plugin (read-only)."""
    store = PluginStore(read_only=True)
    try:
        rec = store.get_record(name)
    except PluginStoreError as exc:
        _print_plain(f"Error: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    if rec is None:
        _print_plain(f"Error: Plugin '{name}' is not installed", err=True)
        raise typer.Exit(1)

    try:
        plugin_dir = store.resolve_plugin_dir(rec.name)
    except PluginStoreError as exc:
        _print_plain(f"Error: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc
    manifest = rec.parsed_manifest()

    if as_json:
        payload = rec.to_dict()
        payload["source_url"] = redact_git_url(rec.source_url)
        payload["plugin_dir"] = str(plugin_dir)
        payload["exists_on_disk"] = plugin_dir.is_dir()
        typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))
        return

    _print_plain(f"Plugin: {rec.name} (manifest code: {rec.manifest_code})")
    _print_plain(f"  Kind: {rec.kind}")
    _print_plain(f"  Runtime: {rec.runtime}")
    _print_plain(f"  Version: {rec.version}")
    _print_plain(f"  Commit: {rec.commit_sha}")
    if rec.requested_ref:
        _print_plain(f"  Ref: {rec.requested_ref}")
    _print_plain(f"  Source: {redact_git_url(rec.source_url)}")
    _print_plain(f"  Location: {plugin_dir} ({'present' if plugin_dir.is_dir() else 'MISSING'})")
    _print_plain(f"  Installed At: {rec.installed_at}")
    _print_plain(f"  Updated At: {rec.updated_at}")
    if manifest.required_env:
        _print_plain(f"  Required Env: {', '.join(manifest.required_env)}")
    if manifest.optional_env:
        _print_plain(f"  Optional Env: {', '.join(manifest.optional_env)}")


@app.command("validate")
def validate_cmd(
    target: str = typer.Argument(..., help="Local plugin repository path or installed plugin name"),
    check_env: bool = typer.Option(
        False,
        "--check-env",
        help="Also verify that all declared spec.requiredEnv variables are set in the environment",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output validation report as JSON"),
) -> None:
    """Validate a plugin repository or installed plugin offline (read-only)."""
    report = validate_plugin_target(target, check_env=check_env)
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "target": report.target,
                    "valid": report.valid,
                    "manifest": report.manifest.to_dict() if report.manifest else None,
                    "errors": list(report.errors),
                    "warnings": list(report.warnings),
                    "missing_env": list(report.missing_env),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
    else:
        for warn in report.warnings:
            _print_plain(f"Warning: {warn}", err=True)
        if report.valid:
            assert report.manifest is not None
            _print_plain(
                f"Validation passed: '{report.manifest.code}' "
                f"({report.manifest.kind}, runtime={report.manifest.runtime}, "
                f"version={report.manifest.version})"
            )
        else:
            for err in report.errors:
                _print_plain(f"INVALID: {err}", err=True)
            _print_plain(f"Validation failed with {len(report.errors)} error(s).", err=True)

    if not report.valid:
        raise typer.Exit(1)


@app.command("update")
def update_cmd(
    name: str = typer.Argument(..., help="Installed plugin name to update"),
    ref: Optional[str] = typer.Option(
        None,
        "--ref",
        help="Optional new Git tag, branch, or commit SHA (defaults to original ref)",
    ),
    as_json: bool = typer.Option(False, "--json", help="Output updated plugin record as JSON"),
) -> None:
    """Explicitly update an installed plugin from its Git repository with rollback protection."""
    try:
        outcome = update_plugin(name, ref=ref)
    except (PluginInstallError, PluginStoreError) as exc:
        _print_plain(f"Error: {redact_string(redact_git_url(str(exc)))}", err=True)
        raise typer.Exit(1) from exc

    rec = outcome.record
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "plugin": rec.to_dict(),
                    "previous_commit_sha": outcome.previous_commit_sha,
                    "venv_created": outcome.venv_created,
                    "deps_installed": outcome.deps_installed,
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    prev_short = outcome.previous_commit_sha[:7] if outcome.previous_commit_sha else "-"
    _print_plain(
        f"Updated plugin '{rec.name}': {prev_short} -> {rec.short_sha} (version={rec.version})"
    )


@app.command("remove")
def remove_cmd(
    name: str = typer.Argument(..., help="Installed plugin name to remove"),
    as_json: bool = typer.Option(False, "--json", help="Output removal result as JSON"),
) -> None:
    """Remove an installed plugin without modifying <ZIMA_HOME>/configs/."""
    try:
        outcome = remove_plugin(name)
    except (PluginInstallError, PluginStoreError) as exc:
        _print_plain(f"Error: {redact_string(str(exc))}", err=True)
        raise typer.Exit(1) from exc

    if as_json:
        typer.echo(
            json.dumps(
                {
                    "removed": outcome.name,
                    "previous_commit_sha": outcome.record.commit_sha,
                    "referencing_sources": list(outcome.referencing_sources),
                },
                indent=2,
                ensure_ascii=False,
            )
        )
        return

    _print_plain(f"Removed plugin '{outcome.name}' (was commit {outcome.record.short_sha}).")
    if outcome.referencing_sources:
        _print_plain(
            "Warning: the following Pull source config(s) still reference this plugin "
            "(not modified automatically): " + ", ".join(outcome.referencing_sources),
            err=True,
        )
