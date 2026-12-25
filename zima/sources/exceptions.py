"""Exceptions for the EventSource ingestion layer (#316)."""

from __future__ import annotations


class SourceError(Exception):
    """Base exception for event source failures."""


class SourceAuthError(SourceError):
    """Raised when inbound event signature or authentication verification fails."""


class SourcePayloadError(SourceError):
    """Raised when raw inbound payload bytes cannot be decoded or parsed."""


class SourceNotFoundError(SourceError):
    """Raised when a requested event source is not registered."""
