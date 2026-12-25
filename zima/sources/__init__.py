"""Inbound EventSource protocol, entry-point registry, and built-in sources (#316)."""

from zima.sources.base import EventSource, get_header
from zima.sources.exceptions import (
    SourceAuthError,
    SourceError,
    SourceNotFoundError,
    SourcePayloadError,
)
from zima.sources.github import (
    DEFAULT_TRIGGER_LABEL,
    GitHubScanPRSource,
    GitHubWebhookSource,
    build_github_pr_labeled_idempotency_key,
    build_github_pr_thread_key,
    is_valid_repo,
    is_valid_sha,
    normalize_scan_pr_event,
    verify_github_signature,
)
from zima.sources.registry import (
    ENTRY_POINT_GROUP,
    SourceRegistry,
    get_default_source_registry,
    reset_source_registry,
)

__all__ = [
    "DEFAULT_TRIGGER_LABEL",
    "ENTRY_POINT_GROUP",
    "EventSource",
    "GitHubScanPRSource",
    "GitHubWebhookSource",
    "SourceAuthError",
    "SourceError",
    "SourceNotFoundError",
    "SourcePayloadError",
    "SourceRegistry",
    "build_github_pr_labeled_idempotency_key",
    "build_github_pr_thread_key",
    "get_default_source_registry",
    "get_header",
    "is_valid_repo",
    "is_valid_sha",
    "normalize_scan_pr_event",
    "reset_source_registry",
    "verify_github_signature",
]
