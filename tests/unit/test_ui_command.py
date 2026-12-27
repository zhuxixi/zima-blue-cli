"""Unit tests for the `zima ui` CLI entry point and missing-dependency fallback (#348)."""

from __future__ import annotations

import builtins
import sys
from unittest.mock import MagicMock

from typer.testing import CliRunner

from zima.cli import app
from zima.commands import ui as ui_cmd

runner = CliRunner()


class TestUiCommandFallbackAndValidation:
    def test_missing_textual_prints_clear_install_hint_without_traceback(self, monkeypatch):
        monkeypatch.setattr(ui_cmd, "_is_textual_available", lambda: False)
        result = runner.invoke(app, ["ui"])

        assert result.exit_code == 1
        assert "textual" in result.output.lower()
        assert "zima-blue-cli[tui]" in result.output
        assert "Traceback" not in result.output
        assert "ModuleNotFoundError" not in result.output
        assert "ImportError" not in result.output

    def test_sys_modules_none_handled_without_value_error(self, monkeypatch):
        monkeypatch.setitem(sys.modules, "textual", None)
        assert ui_cmd._is_textual_available() is False

    def test_invalid_tab_with_rich_markup_brackets_does_not_crash_or_swallow(self):
        broken_tag = runner.invoke(app, ["ui", "--tab", "[/red]"])
        assert broken_tag.exit_code == 1
        assert "[/red]" in broken_tag.output
        assert "MarkupError" not in broken_tag.output

        bracket_tag = runner.invoke(app, ["ui", "--tab", "[observe]"])
        assert bracket_tag.exit_code == 1
        assert "[observe]" in bracket_tag.output

    def test_import_error_during_lazy_import_also_degrades_cleanly(self, monkeypatch):
        monkeypatch.setattr(ui_cmd, "_is_textual_available", lambda: True)
        real_import = builtins.__import__

        def fake_import(name, *args, **kwargs):
            if name == "zima.tui.app":
                raise ModuleNotFoundError("No module named 'textual'")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", fake_import)
        result = runner.invoke(app, ["ui"])

        assert result.exit_code == 1
        assert "zima-blue-cli[tui]" in result.output
        assert "Traceback" not in result.output

    def test_invalid_options_fail_fast_with_exit_code_1(self):
        bad_port = runner.invoke(app, ["ui", "--port", "70000"])
        assert bad_port.exit_code == 1
        assert "Invalid --port" in bad_port.output

        bad_refresh = runner.invoke(app, ["ui", "--refresh", "0.1"])
        assert bad_refresh.exit_code == 1
        assert "Invalid --refresh" in bad_refresh.output

        bad_tab = runner.invoke(app, ["ui", "--tab", "invalid"])
        assert bad_tab.exit_code == 1
        assert "Invalid --tab" in bad_tab.output

    def test_valid_options_forward_to_run_tui(self, monkeypatch):
        mock_run = MagicMock()
        monkeypatch.setattr(ui_cmd, "_is_textual_available", lambda: True)
        monkeypatch.setattr("zima.tui.app.run_tui", mock_run)

        result = runner.invoke(app, ["ui", "--port", "9999", "--refresh", "0", "--tab", "tickets"])
        assert result.exit_code == 0
        mock_run.assert_called_once()
        observer_arg = mock_run.call_args.args[0]
        assert observer_arg._port == 9999
        assert mock_run.call_args.kwargs == {"refresh_interval": 0.0, "initial_tab": "tickets"}
