"""Entry-point-driven registries for Push EventSource and Pull PollingSource adapters (#316, #350)."""

from __future__ import annotations

import importlib.metadata
import sys
import threading
from typing import Optional

from zima.sources.base import EventSource
from zima.sources.exceptions import SourceNotFoundError
from zima.sources.polling import PollingSource

ENTRY_POINT_GROUP = "zima.event_sources"
POLLING_ENTRY_POINT_GROUP = "zima.polling_sources"


def _iter_entry_points(group: str):
    try:
        return importlib.metadata.entry_points(group=group)
    except (AttributeError, TypeError):
        try:
            all_eps = importlib.metadata.entry_points()
            return all_eps.get(group, [])
        except Exception:
            return []


class SourceRegistry:
    """Manages Push event sources discovered via the ``zima.event_sources`` group.

    Built-in sources (e.g. ``github``) are declared as entry points in
    ``pyproject.toml`` and discovered the same way as external plugins, mirroring
    :class:`zima.actions.registry.ProviderRegistry`. A later entry point
    overrides an earlier one registering the same source name.
    """

    def __init__(self) -> None:
        self._sources: dict[str, EventSource] = {}
        self._discover_entry_points()

    def _discover_entry_points(self) -> None:
        """Discover and register Push sources via ``zima.event_sources`` entry points."""
        for ep in _iter_entry_points(ENTRY_POINT_GROUP):
            try:
                cls = ep.load()
                instance = cls()
                self._sources[instance.name] = instance  # external overrides builtin
            except Exception as exc:  # noqa: BLE001 - isolate broken plugins
                print(
                    f"Warning: Failed to load event source from {ep.name}: {exc}",
                    file=sys.stderr,
                )

        if not self._sources:
            print(
                f"Warning: no event sources discovered via the '{ENTRY_POINT_GROUP}' "
                "entry-points; built-in 'github' is missing. Reinstall or run `uv sync`.",
                file=sys.stderr,
            )

    def register(self, source: EventSource) -> None:
        """Register or replace an :class:`EventSource` instance programmatically."""
        if not isinstance(source, EventSource):
            raise TypeError(f"Expected EventSource instance, got {type(source).__name__}")
        self._sources[source.name] = source

    def get(self, name: str) -> EventSource:
        """Get a registered Push event source by name.

        Raises:
            SourceNotFoundError: If no source with ``name`` is registered.
        """
        if name not in self._sources:
            raise SourceNotFoundError(
                f"Event source '{name}' not found. Available: {sorted(self._sources.keys())}"
            )
        return self._sources[name]

    def list(self) -> list[str]:
        """List sorted names of all registered Push event sources."""
        return sorted(self._sources.keys())


class PollingSourceRegistry:
    """Manages Python Pull polling sources discovered via ``zima.polling_sources`` (#350)."""

    def __init__(self) -> None:
        self._sources: dict[str, PollingSource] = {}
        self._discover_entry_points()

    def _discover_entry_points(self) -> None:
        """Discover and register Pull plugins via ``zima.polling_sources`` entry points."""
        for ep in _iter_entry_points(POLLING_ENTRY_POINT_GROUP):
            try:
                cls = ep.load()
                instance = cls()
                if not isinstance(instance, PollingSource):
                    raise TypeError(
                        f"Expected PollingSource instance, got {type(instance).__name__}"
                    )
                self._sources[instance.name] = instance
            except Exception as exc:  # noqa: BLE001 - isolate broken plugins
                print(
                    f"Warning: Failed to load polling source from {ep.name}: {exc}",
                    file=sys.stderr,
                )

        # Fallback: ensure built-in file-jsonl is always available even before editable metadata refresh
        if "file-jsonl" not in self._sources:
            try:
                from zima.sources.file_jsonl import FileJsonlPollingSource

                builtin = FileJsonlPollingSource()
                self._sources[builtin.name] = builtin
            except Exception:  # noqa: BLE001
                pass

    def register(self, source: PollingSource) -> None:
        """Register or replace a :class:`PollingSource` instance programmatically."""
        if not isinstance(source, PollingSource):
            raise TypeError(f"Expected PollingSource instance, got {type(source).__name__}")
        self._sources[source.name] = source

    def get(self, name: str) -> PollingSource:
        """Get a registered Pull polling source by plugin name.

        Raises:
            SourceNotFoundError: If no polling plugin with ``name`` is registered.
        """
        if name not in self._sources:
            raise SourceNotFoundError(
                f"Polling source plugin '{name}' not found. "
                f"Available: {sorted(self._sources.keys())}"
            )
        return self._sources[name]

    def list(self) -> list[str]:
        """List sorted names of all registered Pull polling source plugins."""
        return sorted(self._sources.keys())


_default_registry: Optional[SourceRegistry] = None
_default_polling_registry: Optional[PollingSourceRegistry] = None
_registry_lock = threading.RLock()


def get_default_source_registry() -> SourceRegistry:
    """Return the thread-safe singleton :class:`SourceRegistry`."""
    global _default_registry
    with _registry_lock:
        if _default_registry is None:
            _default_registry = SourceRegistry()
        return _default_registry


def reset_source_registry() -> None:
    """Reset the singleton Push source registry (for testing only)."""
    global _default_registry
    with _registry_lock:
        _default_registry = None


def get_default_polling_registry() -> PollingSourceRegistry:
    """Return the thread-safe singleton :class:`PollingSourceRegistry`."""
    global _default_polling_registry
    with _registry_lock:
        if _default_polling_registry is None:
            _default_polling_registry = PollingSourceRegistry()
        return _default_polling_registry


def reset_polling_registry() -> None:
    """Reset the singleton Pull polling source registry (for testing only)."""
    global _default_polling_registry
    with _registry_lock:
        _default_polling_registry = None
