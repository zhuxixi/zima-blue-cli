"""CLI entry point for the read-only Textual observation TUI (`zima ui`, #348)."""

from __future__ import annotations

import importlib.util
from typing import Optional

import typer
from rich.console import Console
from rich.text import Text

from zima.observe.service import ReadOnlyObserver

VALID_UI_TABS: tuple[str, ...] = ("gateway", "events", "tickets", "queue")
MIN_REFRESH_SECONDS: float = 0.5
MAX_REFRESH_SECONDS: float = 60.0

err_console = Console(stderr=True, legacy_windows=False)


def _is_textual_available() -> bool:
    """Return True when the optional ``textual`` package can be located."""
    try:
        return importlib.util.find_spec("textual") is not None
    except (ImportError, ValueError):
        return False


def _print_error(message: str) -> None:
    """Print an error line without interpreting user input as Rich markup."""
    line = Text()
    line.append("✗ ", style="red")
    line.append(message)
    err_console.print(line)


def _print_missing_tui_hint() -> None:
    _print_error("Optional TUI dependency 'textual' is not installed.")
    err_console.print("  Install the TUI extra to run zima ui:", markup=False)
    err_console.print('    pip install "zima-blue-cli[tui]"', markup=False)
    err_console.print("  Or with uv:", markup=False)
    err_console.print('    uv tool install "zima-blue-cli[tui]"', markup=False)


def ui(
    port: Optional[int] = typer.Option(
        None,
        "--port",
        "-p",
        envvar="ZIMA_SERVE_PORT",
        help="Gateway HTTP port to probe (defaults to serve.pid or 8765)",
    ),
    refresh: float = typer.Option(
        2.0,
        "--refresh",
        help="Auto-refresh interval in seconds (0 to disable, or 0.5..60.0)",
    ),
    tab: str = typer.Option(
        "gateway",
        "--tab",
        help="Initial panel to focus (gateway, events, tickets, or queue)",
    ),
) -> None:
    """Launch the read-only terminal observation and debugging console (TUI)."""
    if port is not None and not (1 <= port <= 65535):
        _print_error(f"Invalid --port '{port}': expected 1..65535")
        raise typer.Exit(1)

    if refresh != 0 and not (MIN_REFRESH_SECONDS <= refresh <= MAX_REFRESH_SECONDS):
        _print_error(
            f"Invalid --refresh '{refresh}': expected 0 or "
            f"{MIN_REFRESH_SECONDS}..{MAX_REFRESH_SECONDS}"
        )
        raise typer.Exit(1)

    norm_tab = tab.strip().lower()
    if norm_tab not in VALID_UI_TABS:
        _print_error(f"Invalid --tab '{tab}': expected one of {', '.join(VALID_UI_TABS)}")
        raise typer.Exit(1)

    if not _is_textual_available():
        _print_missing_tui_hint()
        raise typer.Exit(1)

    try:
        from zima.tui.app import run_tui
    except ImportError:
        _print_missing_tui_hint()
        raise typer.Exit(1) from None

    observer = ReadOnlyObserver(port=port)
    run_tui(observer, refresh_interval=refresh, initial_tab=norm_tab)
