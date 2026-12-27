"""Exceptions for the EventSource and PollingSource ingestion layers (#316, #350)."""

from __future__ import annotations


class SourceError(Exception):
    """Base exception for event source failures."""


class SourceAuthError(SourceError):
    """Raised when inbound event signature or authentication verification fails."""


class SourcePayloadError(SourceError):
    """Raised when raw inbound payload bytes cannot be decoded or parsed."""


class SourceNotFoundError(SourceError):
    """Raised when a requested event source is not registered."""


class SourcePollError(SourceError):
    """Raised when an active Pull source poll fails (I/O, timeout, non-zero exit)."""


class SourceProtocolError(SourcePollError):
    """Raised when a Pull plugin violates the batch or CLI/stdio JSONL wire protocol."""
