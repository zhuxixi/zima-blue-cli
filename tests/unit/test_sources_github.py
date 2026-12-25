"""Unit tests for GitHubWebhookSource and GitHubScanPRSource (#316).

Verifies 100% boundary equivalence with legacy ``zima.webhook.payload`` and
deterministic push/pull ``thread_key`` & ``idempotency_key`` sharing.
"""

from __future__ import annotations

import hashlib
import hmac
import json

import pytest

from zima.events.ledger import EventLedger
from zima.sources.exceptions import SourceAuthError, SourcePayloadError
from zima.sources.github import (
    GitHubScanPRSource,
    GitHubWebhookSource,
    build_github_pr_labeled_idempotency_key,
    build_github_pr_thread_key,
    normalize_scan_pr_event,
)
from zima.webhook.payload import parse_pull_request_labeled, should_trigger_review

_VALID_SHA = "5fd94cc2a5c187d2854fd11b82fe6eac601e2e5a"


def _sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def _make_payload(
    *,
    action: str = "labeled",
    label: str = "zima:needs-review",
    repo: str = "Owner/Repo",
    pr_number: object = 42,
    head_sha: str = _VALID_SHA,
    draft: bool = False,
    state: str = "open",
    sender: str | None = "octocat",
    updated_at: str | None = "2026-12-25T10:00:00Z",
) -> dict:
    payload: dict = {
        "action": action,
        "label": {"name": label},
        "pull_request": {
            "number": pr_number,
            "state": state,
            "draft": draft,
            "head": {"sha": head_sha},
            "base": {"repo": {"full_name": repo}},
        },
    }
    if sender is not None:
        payload["sender"] = {"login": sender}
    if updated_at is not None:
        payload["pull_request"]["updated_at"] = updated_at
    return payload


class TestGitHubWebhookSourceVerifyAndParse:
    def test_verify_signature_case_insensitive_header(self):
        source = GitHubWebhookSource()
        body = b'{"action":"labeled"}'
        sig = _sign(body, "top-secret")
        assert source.verify(body, {"X-Hub-Signature-256": sig}, secret="top-secret") is True
        assert source.verify(body, {"x-hub-signature-256": sig}, secret="top-secret") is True
        assert (
            source.verify(body, {"x-hub-signature-256": "sha256=bad"}, secret="top-secret") is False
        )
        assert source.verify(body, {}, secret="top-secret") is False
        assert source.verify(body, {}, secret=None) is True
        assert source.verify(body, {}, secret="") is True

    def test_parse_valid_and_invalid_json(self):
        source = GitHubWebhookSource()
        assert source.parse(b'{"a": 1}') == {"a": 1}
        assert source.parse(b"[1, 2]") == [1, 2]

        with pytest.raises(SourcePayloadError):
            source.parse(b"{broken")
        with pytest.raises(SourcePayloadError):
            source.parse(b"\xff\xfe")

    def test_ingest_full_pipeline_and_auth_error(self):
        source = GitHubWebhookSource()
        raw = json.dumps(_make_payload()).encode("utf-8")
        sig = _sign(raw, "sec")

        with pytest.raises(SourceAuthError):
            source.ingest(raw, headers={"X-Hub-Signature-256": "sha256=bad"}, secret="sec")

        env = source.ingest(
            raw,
            headers={
                "X-Hub-Signature-256": sig,
                "X-GitHub-Event": "pull_request",
                "X-GitHub-Delivery": "deliv-123",
            },
            secret="sec",
        )
        assert env is not None
        assert env.source == "github"
        assert env.event_type == "pull_request.labeled"
        assert env.thread_key == "github:pr:owner/repo#42"
        assert env.idempotency_key == f"github:pr_labeled:owner/repo#42@{_VALID_SHA}"
        assert env.actor == "octocat"
        assert env.occurred_at == "2026-12-25T10:00:00.000000Z"
        assert env.payload["repo"] == "Owner/Repo"
        assert env.payload["pr_number"] == 42
        assert env.payload["head_sha"] == _VALID_SHA
        assert env.payload["delivery_id"] == "deliv-123"
        assert env.payload["transport"] == "webhook"


class TestGitHubWebhookSourceBoundaryEquivalence:
    """100% equivalence matrix against legacy zima.webhook.payload."""

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-dict",
            [],
            None,
            {},
            {"action": "opened", "label": {"name": "zima:needs-review"}},
            _make_payload(action="opened"),
            _make_payload(action="unlabeled"),
            _make_payload(label="bug"),
            _make_payload(label="zima:needs-fix"),
            {"action": "labeled", "label": "not-a-dict", "pull_request": {}},
            {"action": "labeled", "label": {"name": "zima:needs-review"}, "pull_request": "bad"},
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "pull_request": {"base": "bad", "head": {"sha": _VALID_SHA}, "number": 1},
            },
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "pull_request": {"base": {"repo": "bad"}, "head": {"sha": _VALID_SHA}, "number": 1},
            },
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "pull_request": {
                    "base": {"repo": {"full_name": "owner/repo"}},
                    "head": "bad",
                    "number": 1,
                },
            },
            _make_payload(repo="owner/repo; rm -rf /"),
            _make_payload(repo="owner/repo\n"),
            _make_payload(repo="no-slash"),
            _make_payload(repo="../etc/passwd"),
            _make_payload(head_sha="abc; --evil"),
            _make_payload(head_sha="123456"),  # < 7 hex chars
            _make_payload(head_sha="a" * 65),  # > 64 hex chars
            _make_payload(head_sha=_VALID_SHA + "\n"),
            _make_payload(pr_number=0),
            _make_payload(pr_number=-5),
            _make_payload(pr_number="not-a-number"),
            _make_payload(pr_number=True),
            _make_payload(pr_number="④②"),
        ],
    )
    def test_malformed_and_injection_payloads_rejected_equivalently(self, payload):
        source = GitHubWebhookSource()
        legacy = parse_pull_request_labeled(payload)  # type: ignore[arg-type]
        assert legacy is None
        env, reason = source.normalize_detailed(payload)
        assert env is None
        assert reason is None

    def test_draft_and_closed_equivalence(self):
        source_skip = GitHubWebhookSource(skip_draft=True)
        source_allow = GitHubWebhookSource(skip_draft=False)

        draft_payload = _make_payload(draft=True, state="open")
        legacy_draft = parse_pull_request_labeled(draft_payload)
        assert legacy_draft is not None
        assert should_trigger_review(legacy_draft, skip_draft=True) is False
        assert should_trigger_review(legacy_draft, skip_draft=False) is True

        env_skip, reason_skip = source_skip.normalize_detailed(draft_payload)
        assert env_skip is None
        assert reason_skip == "filters not met"

        env_allow, reason_allow = source_allow.normalize_detailed(draft_payload)
        assert env_allow is not None
        assert reason_allow is None
        assert env_allow.payload["draft"] is True

        closed_payload = _make_payload(draft=False, state="closed")
        legacy_closed = parse_pull_request_labeled(closed_payload)
        assert legacy_closed is not None
        assert should_trigger_review(legacy_closed, skip_draft=False) is False

        env_closed, reason_closed = source_allow.normalize_detailed(closed_payload)
        assert env_closed is None
        assert reason_closed == "filters not met"

    def test_github_event_header_optional_and_filters_other_events(self):
        source = GitHubWebhookSource()
        payload = _make_payload()

        # Absent header works (back-compat with legacy callers/tests)
        assert source.normalize(payload, headers=None) is not None
        assert source.normalize(payload, headers={}) is not None
        # Matching header works
        assert source.normalize(payload, headers={"X-GitHub-Event": "pull_request"}) is not None
        # Non-PR event is ignored
        assert source.normalize(payload, headers={"X-GitHub-Event": "ping"}) is None
        assert source.normalize(payload, headers={"x-github-event": "issue_comment"}) is None

    def test_missing_sender_and_timestamp_fall_back_safely(self):
        source = GitHubWebhookSource()
        payload = _make_payload(sender=None, updated_at=None)
        env = source.normalize(payload)
        assert env is not None
        assert env.actor == "unknown"
        assert env.occurred_at.endswith("Z")

    def test_control_chars_in_sender_fall_back_to_unknown(self):
        source = GitHubWebhookSource()
        payload = _make_payload(sender="evil\nuser")
        env = source.normalize(payload)
        assert env is not None
        assert env.actor == "unknown"

    def test_oversized_raw_payload_is_safely_truncated(self):
        source = GitHubWebhookSource()
        payload = _make_payload()
        payload["pull_request"]["body"] = "x" * 1_100_000
        env = source.normalize(payload)
        assert env is not None
        assert env.raw_payload["_truncated"] is True
        assert env.raw_payload["pr_number"] == 42


class TestGitHubScanPRSourceAndSharedDedup:
    def test_scan_pr_with_head_sha_matches_webhook_keys(self, tmp_path):
        webhook_source = GitHubWebhookSource()
        scan_source = GitHubScanPRSource()

        webhook_env = webhook_source.normalize(
            _make_payload(repo="Zhuxixi/Zima-Blue-CLI", pr_number=316, head_sha=_VALID_SHA.upper())
        )
        scan_env = scan_source.normalize_pr(
            "zhuxixi/zima-blue-cli",
            {
                "number": 316,
                "title": "Add EventSource",
                "url": "https://github.com/zhuxixi/zima-blue-cli/pull/316",
                "headRefOid": _VALID_SHA.lower(),
                "author": {"login": "dev"},
            },
        )
        assert webhook_env is not None
        assert scan_env is not None

        assert webhook_env.thread_key == build_github_pr_thread_key("zhuxixi/zima-blue-cli", 316)
        assert scan_env.thread_key == webhook_env.thread_key
        assert webhook_env.idempotency_key == build_github_pr_labeled_idempotency_key(
            "zhuxixi/zima-blue-cli", 316, _VALID_SHA
        )
        assert scan_env.idempotency_key == webhook_env.idempotency_key
        assert scan_env.actor == "dev"
        assert scan_env.payload["transport"] == "scan_pr"

        # Shared EventLedger deduplicates pull after push (and push after pull).
        ledger = EventLedger(db_path=tmp_path / "events.db")
        r1 = ledger.record(webhook_env)
        r2 = ledger.record(scan_env)
        assert r1.status == "recorded"
        assert r2.status == "duplicate"
        assert r2.existing_event_id == webhook_env.event_id
        assert ledger.count() == 1

    def test_scan_pr_without_head_sha_falls_back_deterministically(self):
        env = normalize_scan_pr_event(
            "owner/repo",
            {"number": "#42", "title": "Fix", "url": "https://github.com/owner/repo/pull/42"},
            label="zima:needs-review",
        )
        assert env is not None
        assert env.thread_key == "github:pr:owner/repo#42"
        assert env.idempotency_key == "github:pr_scan:owner/repo#42@zima:needs-review"
        assert env.actor == "github:scan_pr"
        assert env.payload["head_sha"] == ""

    def test_scan_pr_rejects_invalid_inputs_and_batch_filters(self):
        assert normalize_scan_pr_event("bad repo", {"number": 1}) is None
        assert normalize_scan_pr_event("owner/repo", {"number": 0}) is None
        assert normalize_scan_pr_event("owner/repo", {"number": "abc"}) is None
        assert normalize_scan_pr_event("owner/repo", {"number": True}) is None

        batch = GitHubScanPRSource().normalize_batch(
            "owner/repo",
            [
                {"number": 1, "headRefOid": _VALID_SHA},
                {"number": "invalid"},
                {"number": 2},
            ],
        )
        assert [e.payload["pr_number"] for e in batch] == [1, 2]
