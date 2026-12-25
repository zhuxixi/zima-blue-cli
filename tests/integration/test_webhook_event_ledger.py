"""Integration tests verifying POST /webhook and scan_pr persist to EventLedger (#316)."""

from __future__ import annotations

import hashlib
import hmac
import json
import sys
import threading
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

from zima.config.manager import ConfigManager
from zima.events.ledger import EventLedger, get_events_db_path
from zima.execution.actions_runner import ActionsRunner
from zima.execution.executor import ExecutionStatus, PJobExecutor
from zima.models.actions import ActionsConfig, PreExecAction
from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig
from zima.webhook import server as wh_server
from zima.webhook.server import PjobRoute, make_handler

pytestmark = pytest.mark.integration

_SECRET = "zima-316-secret"
_SHA = "abcdef1234567890abcdef1234567890abcdef12"


def _sign(body: bytes) -> str:
    return "sha256=" + hmac.new(_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()


class _FakeProc:
    def poll(self):
        return None


@pytest.fixture(autouse=True)
def _reset_webhook_state():
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()
    yield
    with wh_server._state_lock:
        wh_server._recent_events.clear()
        wh_server._spawned_processes.clear()


def test_webhook_persists_normalized_envelope_and_preserves_pjob_args(
    isolated_zima_home, monkeypatch
):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "zima.webhook.server.subprocess.Popen",
        lambda args, **kwargs: (calls.append(args), _FakeProc())[1],
    )

    handler = make_handler(
        routes=[PjobRoute(code="zima-cr", repo="zhuxixi/zima-blue-cli")],
        secret=_SECRET,
        skip_draft=True,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        payload = {
            "action": "labeled",
            "label": {"name": "zima:needs-review"},
            "sender": {"login": "elling"},
            "pull_request": {
                "number": 316,
                "state": "open",
                "draft": False,
                "updated_at": "2026-12-25T14:00:00Z",
                "head": {"sha": _SHA},
                "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
            },
        }
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _sign(body),
            "X-GitHub-Event": "pull_request",
            "X-GitHub-Delivery": "gh-deliv-316",
        }

        host, port = httpd.server_address
        for attempt in range(2):
            conn = HTTPConnection(host, port, timeout=5)
            try:
                conn.request("POST", "/webhook", body=body, headers=headers)
                resp = conn.getresponse()
                resp_body = json.loads(resp.read().decode("utf-8"))
                assert resp.status == 200
                if attempt == 0:
                    assert resp_body == {"triggered": ["zima-cr"], "statuses": {"zima-cr": "ok"}}
                else:
                    assert resp_body == {
                        "triggered": ["zima-cr"],
                        "statuses": {"zima-cr": "duplicate"},
                    }
            finally:
                conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    # Exact historical PJob invocation args preserved.
    assert len(calls) == 1
    assert calls[0][:6] == [sys.executable, "-m", "zima", "pjob", "run", "zima-cr"]
    assert "--set-var=repo=zhuxixi/zima-blue-cli" in calls[0]
    assert "--set-var=pr_number=316" in calls[0]
    assert "--set-var=pr=316" in calls[0]
    assert f"--set-var=head_sha={_SHA}" in calls[0]

    # Event persisted once (idempotently deduplicated across redelivery) in ZIMA_HOME/events.db.
    assert get_events_db_path().exists()
    ledger = EventLedger()
    events = ledger.list_events(source="github")
    assert len(events) == 1
    ev = events[0]
    assert ev.source == "github"
    assert ev.event_type == "pull_request.labeled"
    assert ev.thread_key == "github:pr:zhuxixi/zima-blue-cli#316"
    assert ev.idempotency_key == f"github:pr_labeled:zhuxixi/zima-blue-cli#316@{_SHA}"
    assert ev.actor == "elling"
    assert ev.occurred_at == "2026-12-25T14:00:00.000000Z"
    assert ev.payload["delivery_id"] == "gh-deliv-316"
    assert ev.raw_payload["pull_request"]["number"] == 316


def test_webhook_survives_event_ledger_error_without_blocking_dispatch(
    isolated_zima_home, monkeypatch, capsys
):
    calls: list[list[str]] = []
    monkeypatch.setattr(
        "zima.webhook.server.subprocess.Popen",
        lambda args, **kwargs: (calls.append(args), _FakeProc())[1],
    )

    broken_ledger = MagicMock()
    broken_ledger.record.side_effect = RuntimeError("disk full")

    handler = make_handler(
        routes=[PjobRoute(code="zima-cr", repo="zhuxixi/zima-blue-cli")],
        secret=None,
        skip_draft=True,
        event_ledger=broken_ledger,
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        body = json.dumps(
            {
                "action": "labeled",
                "label": {"name": "zima:needs-review"},
                "pull_request": {
                    "number": 9,
                    "state": "open",
                    "draft": False,
                    "head": {"sha": _SHA},
                    "base": {"repo": {"full_name": "zhuxixi/zima-blue-cli"}},
                },
            }
        ).encode("utf-8")
        conn = HTTPConnection(*httpd.server_address, timeout=5)
        try:
            conn.request(
                "POST", "/webhook", body=body, headers={"Content-Type": "application/json"}
            )
            resp = conn.getresponse()
            resp_body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert resp_body == {"triggered": ["zima-cr"], "statuses": {"zima-cr": "ok"}}
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert len(calls) == 1
    assert "failed to record event" in capsys.readouterr().err


def test_scan_pr_and_webhook_share_event_ledger_dedup_via_pjob_executor(
    isolated_zima_home, tmp_path
):
    # 1. Pull mode via PJobExecutor -> ActionsRunner scan_pr records PR + headRefOid.
    fake_agent = tmp_path / "agent.py"
    fake_agent.write_text(
        "import sys; sys.stdin.read(); print('Status: PASS')\n",
        encoding="utf-8",
    )

    manager = ConfigManager()
    agent = AgentConfig.create(code="scan-agent", name="Scan Agent", agent_type="pi")
    agent_data = agent.to_dict()
    agent_data["spec"]["parameters"]["mockCommand"] = [sys.executable, str(fake_agent)]
    manager.save_config("agent", "scan-agent", agent_data)

    wf = WorkflowConfig.create(
        code="scan-wf",
        name="Scan WF",
        template="PR {{ pr_number }} in {{ repo }}",
        variables=[
            {"name": "repo", "type": "string", "required": True},
            {"name": "pr_number", "type": "string", "required": True},
        ],
    )
    manager.save_config("workflow", "scan-wf", wf.to_dict())

    pjob = PJobConfig.create(
        code="scan-pjob",
        name="Scan PJob",
        agent="scan-agent",
        workflow="scan-wf",
    )
    pjob.spec.actions = ActionsConfig(
        provider="github",
        pre_exec=[
            PreExecAction(type="scan_pr", repo="zhuxixi/zima-blue-cli", label="zima:needs-review")
        ],
    )
    manager.save_config("pjob", "scan-pjob", pjob.to_dict())

    mock_provider = MagicMock()
    mock_provider.scan_prs.return_value = [
        {
            "number": 316,
            "title": "Abstract EventSource",
            "url": "https://github.com/zhuxixi/zima-blue-cli/pull/316",
            "headRefName": "issue-316",
            "headRefOid": _SHA,
        }
    ]
    mock_provider.fetch_diff.return_value = "diff --git a/a.py b/a.py\n+ok\n"

    executor = PJobExecutor()
    with patch.object(executor._actions_runner._registry, "get", return_value=mock_provider):
        result = executor.execute("scan-pjob")
    assert result.status == ExecutionStatus.SUCCESS

    ledger = EventLedger()
    events_after_scan = ledger.list_events(thread_key="github:pr:zhuxixi/zima-blue-cli#316")
    assert len(events_after_scan) == 1
    assert events_after_scan[0].idempotency_key == (
        f"github:pr_labeled:zhuxixi/zima-blue-cli#316@{_SHA}"
    )
    assert events_after_scan[0].payload["transport"] == "scan_pr"

    # 2. Direct ActionsRunner with explicit ledger deduplicates the exact same PR+SHA.
    runner = ActionsRunner(event_ledger=ledger)
    with patch.object(runner._registry, "get", return_value=mock_provider):
        discovered = runner.run_pre(pjob.spec.actions, {})
    assert discovered["head_sha"] == _SHA
    assert ledger.count() == 1


def test_webhook_supports_custom_non_github_event_source(isolated_zima_home):
    """A custom EventSource verifies, parses, normalizes, and persists via POST /webhook."""
    from zima.events.envelope import EventEnvelope, now_utc_iso
    from zima.sources.base import EventSource, get_header
    from zima.sources.exceptions import SourcePayloadError

    class _CustomSource(EventSource):
        @property
        def name(self) -> str:
            return "custom-hook"

        def verify(self, raw_body, headers, secret=None) -> bool:
            return get_header(headers, "X-Custom-Token") == (secret or "ok-token")

        def parse(self, raw_body, headers=None):
            try:
                return json.loads(raw_body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise SourcePayloadError("invalid json") from exc

        def normalize(self, parsed, headers=None):
            if not isinstance(parsed, dict) or not parsed.get("msg_id"):
                return None
            return EventEnvelope.create(
                source=self.name,
                event_type="chat.message",
                thread_key=f"custom:chat:{parsed['chat_id']}",
                actor=str(parsed.get("user", "bot")),
                idempotency_key=f"custom:{parsed['msg_id']}",
                occurred_at=now_utc_iso(),
                payload=parsed,
                raw_payload=parsed,
            )

    handler = make_handler(
        routes=[],
        secret="my-token",
        event_source=_CustomSource(),
    )
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    try:
        host, port = httpd.server_address
        body = json.dumps({"msg_id": "m-1", "chat_id": "c-7", "user": "alice"}).encode("utf-8")

        # Bad token -> 400
        conn = HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/webhook",
                body=body,
                headers={"Content-Type": "application/json", "X-Custom-Token": "wrong"},
            )
            assert conn.getresponse().status == 400
        finally:
            conn.close()

        # Valid token -> 200 and persisted in EventLedger
        conn = HTTPConnection(host, port, timeout=5)
        try:
            conn.request(
                "POST",
                "/webhook",
                body=body,
                headers={"Content-Type": "application/json", "X-Custom-Token": "my-token"},
            )
            resp = conn.getresponse()
            resp_body = json.loads(resp.read().decode("utf-8"))
            assert resp.status == 200
            assert resp_body["triggered"] == []
            assert resp_body["event_id"].startswith("evt_")
        finally:
            conn.close()
    finally:
        httpd.shutdown()
        httpd.server_close()

    ledger = EventLedger()
    events = ledger.list_events(source="custom-hook")
    assert len(events) == 1
    assert events[0].thread_key == "custom:chat:c-7"
    assert events[0].idempotency_key == "custom:m-1"
