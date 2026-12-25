"""Abstract EventSource protocol for inbound event adapters (#316)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope
from zima.sources.exceptions import SourceAuthError


def get_header(
    headers: Optional[Mapping[str, str]],
    name: str,
    default: str = "",
) -> str:
    """Look up an HTTP header case-insensitively across dicts and HTTPMessage."""
    if headers is None:
        return default
    direct = headers.get(name)
    if direct is not None:
        return str(direct)
    target = name.lower()
    for key, value in headers.items():
        if isinstance(key, str) and key.lower() == target:
            return default if value is None else str(value)
    return default


class EventSource(ABC):
    """Abstract base class for inbound event sources.

    Every event source encapsulates three explicit ingestion responsibilities:
    1. ``verify`` — authenticate/verify signatures on raw request bytes + headers.
    2. ``parse`` — decode raw bytes into a source-native structured payload.
    3. ``normalize`` — map a parsed payload into a canonical :class:`EventEnvelope`
       with deterministic ``thread_key`` and ``idempotency_key`` (or return ``None``
       when the event is ignored/filtered).
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """Unique source identifier (e.g. ``'github'``, ``'feishu'``)."""

    @abstractmethod
    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        secret: Optional[str] = None,
    ) -> bool:
        """Verify authenticity/signature of an inbound delivery."""

    @abstractmethod
    def parse(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """Decode and structurally parse raw delivery bytes.

        Implementations should raise :class:`SourcePayloadError` when the wire
        representation itself is syntactically invalid (e.g. bad UTF-8 or JSON).
        """

    @abstractmethod
    def normalize(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[EventEnvelope]:
        """Normalize a parsed source payload into an :class:`EventEnvelope`.

        Returns ``None`` when the event does not match the source's accepted
        domain filters or fails semantic validation.
        """

    def ingest(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
        *,
        secret: Optional[str] = None,
    ) -> Optional[EventEnvelope]:
        """Run the full ``verify -> parse -> normalize`` ingestion pipeline.

        Raises:
            SourceAuthError: If :meth:`verify` returns ``False``.
            SourcePayloadError: If :meth:`parse` rejects the wire payload.
        """
        hdrs: Mapping[str, str] = headers if headers is not None else {}
        if not self.verify(raw_body, hdrs, secret=secret):
            raise SourceAuthError(f"Authentication failed for event source '{self.name}'")
        parsed = self.parse(raw_body, hdrs)
        return self.normalize(parsed, hdrs)
