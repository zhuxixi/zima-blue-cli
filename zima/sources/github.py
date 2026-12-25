"""GitHub Webhook and scan_pr EventSource adapters (#316)."""

from __future__ import annotations

import hmac
import json
import re
from hashlib import sha256
from typing import Any, Mapping, Optional

from zima.events.envelope import (
    MAX_ACTOR_LEN,
    MAX_RAW_PAYLOAD_BYTES,
    EventEnvelope,
    normalize_utc_timestamp,
    now_utc_iso,
)
from zima.sources.base import EventSource, get_header
from zima.sources.exceptions import SourcePayloadError

# Untrusted GitHub fields (repo, head_sha) flow into PJob template variables
# via `--set-var`. Reject anything outside these strict allow-lists so a
# malformed/forgeable payload cannot inject template or shell metacharacters.
# `\Z` (not `$`) so a trailing newline cannot sneak through.
# SHA-1 (40 hex) today; allow 7..64 hex for short SHAs and GitHub SHA-256 IDs.
_VALID_REPO = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+\Z")
_VALID_SHA = re.compile(r"^[0-9a-f]{7,64}\Z", re.IGNORECASE)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

DEFAULT_TRIGGER_LABEL = "zima:needs-review"


def is_valid_repo(value: Any) -> bool:
    """Return True if ``value`` is a well-formed ``owner/name`` repo identifier."""
    return isinstance(value, str) and _VALID_REPO.match(value) is not None


def is_valid_sha(value: Any) -> bool:
    """Return True if ``value`` is a well-formed 7..64 char hex commit SHA."""
    return isinstance(value, str) and _VALID_SHA.match(value) is not None


def verify_github_signature(payload: bytes, signature: str, secret: str) -> bool:
    """Verify GitHub webhook HMAC-SHA256 signature.

    Returns ``True`` when ``secret`` is empty — meaning "no verification
    requested". Fail-closed enforcement (requiring a secret unless
    ``--allow-no-secret`` is explicitly passed) lives at the server/command
    layer.
    """
    if not secret:
        return True
    if not isinstance(signature, str) or not signature:
        return False
    expected = "sha256=" + hmac.new(secret.encode("utf-8"), payload, sha256).hexdigest()
    return hmac.compare_digest(expected, signature)


def build_github_pr_thread_key(repo: str, pr_number: int) -> str:
    """Build deterministic thread_key ``github:pr:<repo>#<pr_number>``."""
    return f"github:pr:{repo.lower()}#{pr_number}"


def build_github_pr_labeled_idempotency_key(repo: str, pr_number: int, head_sha: str) -> str:
    """Build deterministic idempotency_key ``github:pr_labeled:<repo>#<pr_number>@<head_sha>``."""
    return f"github:pr_labeled:{repo.lower()}#{pr_number}@{head_sha.lower()}"


def _sanitize_actor(value: Any, *, default: str) -> str:
    if not isinstance(value, str):
        return default
    cleaned = value.strip()
    if not cleaned or len(cleaned) > MAX_ACTOR_LEN or _CONTROL_CHARS_RE.search(cleaned):
        return default
    return cleaned


def _extract_occurred_at(*candidates: Any) -> str:
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate.strip():
            continue
        try:
            return normalize_utc_timestamp(candidate, field_name="occurred_at")
        except ValueError:
            continue
    return now_utc_iso()


def _bound_raw_payload(raw: Any, fallback: dict[str, Any]) -> Any:
    """Keep ``raw`` if it JSON-encodes within ``MAX_RAW_PAYLOAD_BYTES``, else use ``fallback``."""
    try:
        encoded = json.dumps(raw, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return fallback
    if len(encoded.encode("utf-8")) > MAX_RAW_PAYLOAD_BYTES:
        return fallback
    return raw


def _parse_positive_pr_number(raw: Any, *, allow_hash_prefix: bool = False) -> Optional[int]:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, str):
        cleaned = raw.strip()
        if allow_hash_prefix and cleaned.startswith("#"):
            cleaned = cleaned.lstrip("#").strip()
        if not cleaned or not cleaned.isascii() or not cleaned.isdigit():
            return None
        value = int(cleaned)
    elif isinstance(raw, int):
        value = raw
    else:
        return None
    return value if value > 0 else None


class GitHubWebhookSource(EventSource):
    """GitHub webhook ``EventSource`` for ``pull_request.labeled`` deliveries.

    Preserves 100% boundary equivalence with legacy ``zima.webhook.payload``:
    - Rejects invalid HMAC-SHA256 signatures when a secret is provided.
    - Rejects malformed JSON/UTF-8 via :class:`SourcePayloadError`.
    - Ignores non-``labeled`` actions, non-matching labels, malformed nested
      fields, invalid ``repo`` / ``head_sha`` injection inputs, closed PRs, and
      draft PRs (when ``skip_draft=True``).
    - Emits canonical :class:`EventEnvelope` with:
      - ``thread_key = github:pr:<repo>#<pr_number>``
      - ``idempotency_key = github:pr_labeled:<repo>#<pr_number>@<head_sha>``
    """

    def __init__(
        self,
        *,
        trigger_label: str = DEFAULT_TRIGGER_LABEL,
        skip_draft: bool = True,
    ) -> None:
        self.trigger_label = trigger_label
        self.skip_draft = skip_draft

    @property
    def name(self) -> str:
        return "github"

    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        secret: Optional[str] = None,
    ) -> bool:
        """Verify GitHub ``X-Hub-Signature-256`` HMAC header."""
        signature = get_header(headers, "X-Hub-Signature-256")
        return verify_github_signature(raw_body, signature, secret or "")

    def parse(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Any:
        """Decode UTF-8 webhook body and parse JSON."""
        if not isinstance(raw_body, (bytes, bytearray)):
            raise SourcePayloadError("invalid json: payload must be bytes")
        try:
            return json.loads(bytes(raw_body).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise SourcePayloadError("invalid json") from exc

    def normalize_detailed(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
        *,
        skip_draft: Optional[bool] = None,
    ) -> tuple[Optional[EventEnvelope], Optional[str]]:
        """Normalize a parsed GitHub payload and also report filter-ignore reason.

        Returns ``(envelope, None)`` when accepted, ``(None, "filters not met")``
        when a valid ``pull_request.labeled`` event is filtered by state/draft,
        and ``(None, None)`` for non-matching or malformed payloads.
        """
        gh_event = get_header(headers, "X-GitHub-Event").strip().lower()
        if gh_event and gh_event != "pull_request":
            return None, None

        if not isinstance(parsed, dict):
            return None, None

        if parsed.get("action") != "labeled":
            return None, None

        label = parsed.get("label")
        if not isinstance(label, dict) or label.get("name") != self.trigger_label:
            return None, None

        pr = parsed.get("pull_request")
        if not isinstance(pr, dict):
            return None, None

        base = pr.get("base")
        if not isinstance(base, dict):
            return None, None
        repo_obj = base.get("repo")
        if not isinstance(repo_obj, dict):
            return None, None
        repo = repo_obj.get("full_name")
        if not is_valid_repo(repo):
            return None, None

        pr_number = _parse_positive_pr_number(pr.get("number"))
        if pr_number is None:
            return None, None

        head = pr.get("head")
        if not isinstance(head, dict):
            return None, None
        head_sha = head.get("sha")
        if not is_valid_sha(head_sha):
            return None, None

        draft = bool(pr.get("draft", False))
        state = str(pr.get("state", ""))
        effective_skip_draft = self.skip_draft if skip_draft is None else skip_draft
        if state != "open" or (effective_skip_draft and draft):
            return None, "filters not met"

        sender = parsed.get("sender")
        pr_user = pr.get("user")
        actor_candidate = (
            sender.get("login")
            if isinstance(sender, dict) and sender.get("login")
            else (pr_user.get("login") if isinstance(pr_user, dict) else None)
        )
        actor = _sanitize_actor(actor_candidate, default="unknown")
        occurred_at = _extract_occurred_at(pr.get("updated_at"), pr.get("created_at"))

        normalized_payload: dict[str, Any] = {
            "action": "labeled",
            "label": self.trigger_label,
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": head_sha,
            "draft": draft,
            "state": state,
            "transport": "webhook",
        }
        delivery_id = get_header(headers, "X-GitHub-Delivery").strip()
        if delivery_id and not _CONTROL_CHARS_RE.search(delivery_id):
            normalized_payload["delivery_id"] = delivery_id[:128]

        raw_fallback = {
            "_truncated": True,
            "repo": repo,
            "pr_number": pr_number,
            "head_sha": head_sha,
        }
        envelope = EventEnvelope.create(
            source=self.name,
            event_type="pull_request.labeled",
            thread_key=build_github_pr_thread_key(repo, pr_number),
            actor=actor,
            idempotency_key=build_github_pr_labeled_idempotency_key(repo, pr_number, head_sha),
            occurred_at=occurred_at,
            payload=normalized_payload,
            raw_payload=_bound_raw_payload(parsed, raw_fallback),
        )
        return envelope, None

    def normalize(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[EventEnvelope]:
        """Normalize a parsed GitHub webhook payload into an :class:`EventEnvelope`."""
        envelope, _ = self.normalize_detailed(parsed, headers)
        return envelope


def normalize_scan_pr_event(
    repo: str,
    pr: Mapping[str, Any],
    *,
    label: str = DEFAULT_TRIGGER_LABEL,
    received_at: Optional[str] = None,
) -> Optional[EventEnvelope]:
    """Normalize a single PR dict returned by ``scan_prs`` into an :class:`EventEnvelope`.

    Shares ``thread_key`` (``github:pr:<repo>#<pr_number>``) and, whenever a
    valid commit SHA (``headRefOid`` or ``head_sha``) is present, shares the
    exact ``idempotency_key`` (``github:pr_labeled:<repo>#<pr_number>@<head_sha>``)
    with :class:`GitHubWebhookSource` so push (webhook) and pull (``scan_pr``)
    deduplicate atomically in ``EventLedger``.
    """
    repo_clean = str(repo or "").strip()
    if not is_valid_repo(repo_clean):
        return None
    if not isinstance(pr, Mapping):
        return None

    pr_number = _parse_positive_pr_number(pr.get("number"), allow_hash_prefix=True)
    if pr_number is None:
        return None

    raw_sha = pr.get("headRefOid") or pr.get("head_sha") or ""
    head_sha = raw_sha.strip() if isinstance(raw_sha, str) else ""
    if not is_valid_sha(head_sha):
        head_sha = ""

    label_clean = (_CONTROL_CHARS_RE.sub("", str(label or "").strip()) or DEFAULT_TRIGGER_LABEL)[
        :64
    ]
    thread_key = build_github_pr_thread_key(repo_clean, pr_number)
    if head_sha:
        idempotency_key = build_github_pr_labeled_idempotency_key(repo_clean, pr_number, head_sha)
    else:
        idempotency_key = f"github:pr_scan:{repo_clean.lower()}#{pr_number}@{label_clean}"

    author = pr.get("author")
    actor_candidate = author.get("login") if isinstance(author, Mapping) else pr.get("author")
    actor = _sanitize_actor(actor_candidate, default="github:scan_pr")
    occurred_at = _extract_occurred_at(
        pr.get("updatedAt"),
        pr.get("updated_at"),
        pr.get("createdAt"),
        pr.get("created_at"),
    )

    normalized_payload: dict[str, Any] = {
        "action": "labeled",
        "label": label_clean,
        "repo": repo_clean,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "pr_title": str(pr.get("title") or ""),
        "pr_url": str(pr.get("url") or ""),
        "transport": "scan_pr",
    }
    raw_dict = dict(pr)
    raw_fallback = {
        "_truncated": True,
        "repo": repo_clean,
        "pr_number": pr_number,
        "head_sha": head_sha,
    }
    return EventEnvelope.create(
        source="github",
        event_type="pull_request.labeled",
        thread_key=thread_key,
        actor=actor,
        idempotency_key=idempotency_key,
        occurred_at=occurred_at,
        received_at=received_at,
        payload=normalized_payload,
        raw_payload=_bound_raw_payload(raw_dict, raw_fallback),
    )


class GitHubScanPRSource:
    """Adapter normalizing pull-mode ``scan_pr`` discoveries into ``EventEnvelope`` objects."""

    def __init__(self, *, default_label: str = DEFAULT_TRIGGER_LABEL) -> None:
        self.default_label = default_label

    @property
    def name(self) -> str:
        return "github"

    def normalize_pr(
        self,
        repo: str,
        pr: Mapping[str, Any],
        *,
        label: Optional[str] = None,
        received_at: Optional[str] = None,
    ) -> Optional[EventEnvelope]:
        """Normalize one ``scan_prs`` PR record into an :class:`EventEnvelope`."""
        return normalize_scan_pr_event(
            repo,
            pr,
            label=self.default_label if label is None else label,
            received_at=received_at,
        )

    def normalize_batch(
        self,
        repo: str,
        prs: list[Mapping[str, Any]],
        *,
        label: Optional[str] = None,
    ) -> list[EventEnvelope]:
        """Normalize a list of ``scan_prs`` records, dropping invalid entries."""
        envelopes: list[EventEnvelope] = []
        for pr in prs:
            env = self.normalize_pr(repo, pr, label=label)
            if env is not None:
                envelopes.append(env)
        return envelopes
