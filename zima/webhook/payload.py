"""GitHub webhook payload parsing and validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from zima.events.envelope import EventEnvelope
from zima.sources.github import (
    _VALID_REPO,
    _VALID_SHA,
    is_valid_repo,
    is_valid_sha,
    verify_github_signature,
)


@dataclass
class PullRequestLabeledEvent:
    """Normalized pull_request.labeled event."""

    action: str
    label_name: str
    repo: str
    pr_number: int
    head_sha: str
    draft: bool
    state: str


def verify_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify GitHub webhook HMAC-SHA256 signature.

    Returns ``True`` when ``secret`` is empty — this intentionally means "no
    verification requested". Fail-closed enforcement (refusing to run without a
    secret) lives at the server/command layer, not here, so this function is
    only reached when a secret is configured. See ``zima.commands.webhook``.
    """
    return verify_github_signature(payload, signature, secret)


def parse_pull_request_labeled(payload: dict) -> Optional[PullRequestLabeledEvent]:
    """Parse a pull_request.labeled event for zima:needs-review.

    Defensive against malformed payloads: every nested lookup validates that the
    intermediate value is a dict/str before descending, so a non-dict ``base``
    or a non-string ``full_name`` resolves to ``None`` rather than raising.
    """
    if not isinstance(payload, dict):
        return None

    if payload.get("action") != "labeled":
        return None

    label = payload.get("label")
    if not isinstance(label, dict) or label.get("name") != "zima:needs-review":
        return None

    pr = payload.get("pull_request")
    if not isinstance(pr, dict):
        return None

    base = pr.get("base")
    if not isinstance(base, dict):
        return None
    repo_obj = base.get("repo")
    if not isinstance(repo_obj, dict):
        return None
    repo = repo_obj.get("full_name")
    if not is_valid_repo(repo):
        return None

    raw_num = pr.get("number", 0)
    if isinstance(raw_num, bool):
        return None
    try:
        pr_number = int(raw_num)
    except (ValueError, TypeError):
        return None
    if pr_number <= 0:
        return None

    head = pr.get("head")
    if not isinstance(head, dict):
        return None
    head_sha = head.get("sha")
    if not is_valid_sha(head_sha):
        return None

    return PullRequestLabeledEvent(
        action="labeled",
        label_name="zima:needs-review",
        repo=repo,
        pr_number=pr_number,
        head_sha=head_sha,
        draft=bool(pr.get("draft", False)),
        state=str(pr.get("state", "")),
    )


def envelope_to_pr_labeled_event(envelope: EventEnvelope) -> Optional[PullRequestLabeledEvent]:
    """Project a GitHub ``pull_request.labeled`` :class:`EventEnvelope` into a legacy event."""
    if envelope.source != "github" or envelope.event_type != "pull_request.labeled":
        return None
    data = envelope.payload
    repo = data.get("repo")
    head_sha = data.get("head_sha")
    raw_num = data.get("pr_number")
    if not is_valid_repo(repo) or not is_valid_sha(head_sha):
        return None
    if isinstance(raw_num, bool) or not isinstance(raw_num, int) or raw_num <= 0:
        return None
    return PullRequestLabeledEvent(
        action=str(data.get("action") or "labeled"),
        label_name=str(data.get("label") or "zima:needs-review"),
        repo=repo,
        pr_number=raw_num,
        head_sha=head_sha,
        draft=bool(data.get("draft", False)),
        state=str(data.get("state") or "open"),
    )


def should_trigger_review(event: PullRequestLabeledEvent, skip_draft: bool = True) -> bool:
    """Decide whether to trigger review for this event."""
    if event.state != "open":
        return False
    if skip_draft and event.draft:
        return False
    return True


__all__ = [
    "_VALID_REPO",
    "_VALID_SHA",
    "PullRequestLabeledEvent",
    "envelope_to_pr_labeled_event",
    "is_valid_repo",
    "parse_pull_request_labeled",
    "should_trigger_review",
    "verify_signature",
]
