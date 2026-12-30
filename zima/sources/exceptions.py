"""Exceptions for the EventSource and PollingSource ingestion layers (#316, #350, #368)."""

from __future__ import annotations

from typing import Sequence


class SourceError(Exception):
    """Base exception for event source failures."""


class SourceAuthError(SourceError):
    """Raised when inbound event signature or authentication verification fails."""

    def __init__(self, message: str, *, http_status: int = 401) -> None:
        super().__init__(message)
        self.http_status = int(http_status)


class SourceConfigError(SourceError):
    """Raised when a source plugin cannot run due to missing required runtime configuration."""

    def __init__(self, message: str, *, missing_env: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.missing_env: tuple[str, ...] = tuple(str(name) for name in missing_env)


class SourcePayloadError(SourceError):
    """Raised when raw inbound payload bytes cannot be decoded or parsed."""


class SourceNotFoundError(SourceError):
    """Raised when a requested event source is not registered."""


class SourcePollError(SourceError):
    """Raised when an active Pull source poll fails (I/O, timeout, non-zero exit)."""


class SourceProtocolError(SourcePollError):
    """Raised when a Push or Pull plugin violates the wire protocol or batch invariants."""
