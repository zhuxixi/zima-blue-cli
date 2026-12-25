"""Entry-point-driven registry for EventSource adapters (#316)."""

from __future__ import annotations

import importlib.metadata
import sys
import threading
from typing import Optional

from zima.sources.base import EventSource
from zima.sources.exceptions import SourceNotFoundError

ENTRY_POINT_GROUP = "zima.event_sources"


class SourceRegistry:
    """Manages event sources discovered via the ``zima.event_sources`` group.

    Built-in sources (e.g. ``github``) are declared as entry points in
    ``pyproject.toml`` and discovered the same way as external plugins, mirroring
    :class:`zima.actions.registry.ProviderRegistry`. A later entry point
    overrides an earlier one registering the same source name.
    """

    def __init__(self) -> None:
        self._sources: dict[str, EventSource] = {}
        self._discover_entry_points()

    def _discover_entry_points(self) -> None:
        """Discover and register sources via ``zima.event_sources`` entry points."""
        try:
            eps = importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)
        except (AttributeError, TypeError):
            try:
                all_eps = importlib.metadata.entry_points()
                eps = all_eps.get(ENTRY_POINT_GROUP, [])
            except Exception:
                eps = []

        for ep in eps:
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
        """Get a registered event source by name.

        Raises:
            SourceNotFoundError: If no source with ``name`` is registered.
        """
        if name not in self._sources:
            raise SourceNotFoundError(
                f"Event source '{name}' not found. Available: {sorted(self._sources.keys())}"
            )
        return self._sources[name]

    def list(self) -> list[str]:
        """List sorted names of all registered event sources."""
        return sorted(self._sources.keys())


_default_registry: Optional[SourceRegistry] = None
_registry_lock = threading.RLock()


def get_default_source_registry() -> SourceRegistry:
    """Return the thread-safe singleton :class:`SourceRegistry`."""
    global _default_registry
    with _registry_lock:
        if _default_registry is None:
            _default_registry = SourceRegistry()
        return _default_registry


def reset_source_registry() -> None:
    """Reset the singleton source registry (for testing only)."""
    global _default_registry
    with _registry_lock:
        _default_registry = None
