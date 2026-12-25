"""Unit tests for entry-point-driven SourceRegistry (#316)."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from zima.sources.exceptions import SourceNotFoundError
from zima.sources.github import GitHubWebhookSource
from zima.sources.registry import (
    SourceRegistry,
    get_default_source_registry,
    reset_source_registry,
)


class TestSourceRegistry:
    def test_builtin_github_loaded_via_entry_points(self):
        registry = SourceRegistry()
        assert "github" in registry.list()
        source = registry.get("github")
        assert isinstance(source, GitHubWebhookSource)
        assert source.name == "github"

    def test_get_missing_raises(self):
        registry = SourceRegistry()
        with pytest.raises(SourceNotFoundError, match="Event source 'missing' not found"):
            registry.get("missing")

    def test_external_source_via_entry_points(self):
        mock_source = MagicMock()
        mock_source.name = "feishu"

        mock_ep = MagicMock()
        mock_ep.name = "feishu"
        mock_ep.load.return_value = lambda: mock_source

        with patch("importlib.metadata.entry_points", return_value=[mock_ep]):
            registry = SourceRegistry()
            assert registry.list() == ["feishu"]
            assert registry.get("feishu") is mock_source

    def test_external_override_builtin(self):
        custom_github = MagicMock()
        custom_github.name = "github"

        ep1 = MagicMock()
        ep1.name = "github-builtin"
        ep1.load.return_value = GitHubWebhookSource

        ep2 = MagicMock()
        ep2.name = "github-custom"
        ep2.load.return_value = lambda: custom_github

        with patch("importlib.metadata.entry_points", return_value=[ep1, ep2]):
            registry = SourceRegistry()
            assert registry.get("github") is custom_github

    def test_broken_entry_point_warns_without_crashing(self, capsys):
        broken_ep = MagicMock()
        broken_ep.name = "broken"
        broken_ep.load.side_effect = ImportError("missing dep")

        github_ep = MagicMock()
        github_ep.name = "github"
        github_ep.load.return_value = GitHubWebhookSource

        with patch("importlib.metadata.entry_points", return_value=[broken_ep, github_ep]):
            registry = SourceRegistry()
            assert "broken" not in registry.list()
            assert "github" in registry.list()
            assert "Failed to load event source from broken" in capsys.readouterr().err

    def test_empty_entry_points_warns(self, capsys):
        with patch("importlib.metadata.entry_points", return_value=[]):
            registry = SourceRegistry()
            assert registry.list() == []
            assert "no event sources discovered" in capsys.readouterr().err

    def test_register_programmatic_and_type_check(self):
        with patch("importlib.metadata.entry_points", return_value=[]):
            registry = SourceRegistry()
            src = GitHubWebhookSource(skip_draft=False)
            registry.register(src)
            assert registry.get("github") is src
            with pytest.raises(TypeError):
                registry.register("not-a-source")  # type: ignore[arg-type]


class TestSourceRegistrySingleton:
    def test_singleton_and_reset(self):
        reset_source_registry()
        r1 = get_default_source_registry()
        r2 = get_default_source_registry()
        assert r1 is r2
        reset_source_registry()
        r3 = get_default_source_registry()
        assert r3 is not r1
        reset_source_registry()
