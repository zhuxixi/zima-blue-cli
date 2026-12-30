"""Integration tests for installed Push plugins via POST /webhook/<name> (A7)."""

from __future__ import annotations

import json
import subprocess
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from zima.events.ledger import EventLedger
from zima.models.route import RouteConfig
from zima.plugins.installer import install_plugin
from zima.plugins.scaffold import init_plugin_repo
from zima.queue.dispatcher import DispatchWorker
from zima.queue.store import DispatchQueueStore
from zima.router.audit import RouteAuditStore
from zima.router.engine import RouteEngine
from zima.webhook import server as webhook_server_mod
from zima.webhook.server import make_handler


def _commit_repo(repo: Path) -> None:
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Tester"], check=True)
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True
    )


def _post_json(url: str, body: bytes, headers: dict[str, str] | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestInstalledPushPluginsE2E:
    @pytest.mark.parametrize("plugin_type", ["push-python", "push-cli"])
    def test_push_plugin_full_http_loop_and_single_subprocess_guarantee(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        plugin_type: str,
    ) -> None:
        zima_home = tmp_path / "zima-home"
        monkeypatch.setenv("ZIMA_HOME", str(zima_home))
        monkeypatch.setattr(webhook_server_mod, "_recent_events", {})
        monkeypatch.setenv("ZIMA_WEBHOOK_SECRET", "gateway-only-secret-must-not-leak")
        monkeypatch.setenv("CORP_HOOK_TOKEN", "valid-corp-token")
        counter_file = tmp_path / f"invocations-{plugin_type}.log"
        monkeypatch.setenv("COUNTER_FILE", str(counter_file))

        repo = tmp_path / f"repo-{plugin_type}"
        init_plugin_repo("corp-hook", plugin_type=plugin_type, target_dir=repo, init_git=True)
        # Upgrade optionalEnv to requiredEnv + inject invocation counter & secret-leak check!
        manifest_path = repo / "zima-plugin.yaml"
        manifest_text = manifest_path.read_text(encoding="utf-8")
        manifest_text = manifest_text.replace(
            "  optionalEnv:\n    - CORP_HOOK_WEBHOOK_TOKEN\n",
            "  requiredEnv:\n    - CORP_HOOK_TOKEN\n  optionalEnv:\n    - COUNTER_FILE\n",
        )
        manifest_path.write_text(manifest_text, encoding="utf-8")

        (repo / "src" / "plugin.py").write_text(
            """#!/usr/bin/env python3
import base64, json, os, sys
from pathlib import Path

# Record exact invocation count to assert single subprocess per HTTP delivery
counter_path = os.environ.get("COUNTER_FILE")
if counter_path:
    with open(counter_path, "a", encoding="utf-8") as fh:
        fh.write("1\\n")

# Fail loudly if gateway-only secret ever leaked into the plugin!
if "ZIMA_WEBHOOK_SECRET" in os.environ:
    sys.stderr.write("LEAKED ZIMA_WEBHOOK_SECRET")
    sys.exit(99)

req = json.loads(sys.stdin.read())
headers = req.get("headers") or {}
token = headers.get("x-corp-token", "")
if token == "forbidden":
    print(json.dumps({"type": "rejected", "http_status": 403, "reason": "role forbidden"}))
    sys.exit(0)
if token != os.environ["CORP_HOOK_TOKEN"]:
    print(json.dumps({"type": "rejected", "http_status": 401, "reason": "bad token"}))
    sys.exit(0)

raw = base64.b64decode(req["raw_body_base64"].encode("ascii"))
mode = headers.get("x-test-mode", "")
if mode == "crash":
    sys.stderr.write("fatal crash token=ghp_1234567890123456789012345")
    sys.exit(2)
if mode == "empty":
    sys.exit(0)

try:
    body = json.loads(raw.decode("utf-8"))
except Exception:
    print(json.dumps({"type": "rejected", "http_status": 400, "reason": "malformed json"}))
    sys.exit(0)

if body.get("event_type") == "ping":
    print(json.dumps({"type": "ignored", "reason": "ping event"}))
    sys.exit(0)

print(json.dumps({
    "type": "event",
    "event": {
        "source": req["source"],
        "event_type": body.get("event_type", "alert.created"),
        "thread_key": f"{req['source']}:{body['id']}",
        "actor": body.get("actor", "alice"),
        "idempotency_key": f"{req['source']}:{body['id']}:1",
        "occurred_at": "2026-12-30T08:00:00Z",
        "payload": {"title": body.get("title", "Alert")},
    }
}))
""",
            encoding="utf-8",
        )
        _commit_repo(repo)
        install_plugin(str(repo))

        db_path = zima_home / "events.db"
        ledger = EventLedger(db_path=db_path)
        audit = RouteAuditStore(db_path=db_path)
        queue_store = DispatchQueueStore(db_path=db_path)
        route = RouteConfig.from_dict(
            {
                "apiVersion": "zima.io/v1",
                "kind": "Route",
                "metadata": {"code": "corp-route", "name": "Corp Hook"},
                "spec": {
                    "enabled": True,
                    "priority": 10,
                    "match": {"source": "corp-hook", "eventTypes": ["alert.created"]},
                    "auth": {
                        "mode": "authorize",
                        "allowAnyActor": False,
                        "allowedActors": ["alice"],
                    },
                    "target": {"pjob": "triage-job"},
                },
            }
        )
        engine = RouteEngine([route])
        dispatcher = DispatchWorker(store=queue_store, max_concurrency=1)

        handler_cls = make_handler(
            routes=[],
            secret="gateway-only-secret-must-not-leak",
            event_ledger=ledger,
            route_engine=engine,
            route_audit_store=audit,
            dispatcher=dispatcher,
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base_url = f"http://127.0.0.1:{port}/webhook/corp-hook"

        try:
            # 1. Authorized valid event -> 200, recorded in EventLedger & enqueued!
            item_id = f"INC-{plugin_type}"
            status, resp = _post_json(
                base_url,
                json.dumps(
                    {"id": item_id, "actor": "alice", "event_type": "alert.created"}
                ).encode(),
                headers={"X-Corp-Token": "valid-corp-token"},
            )
            assert status == 200, resp
            assert resp["triggered"] == ["triage-job"]
            assert len(ledger.list_events(source="corp-hook")) == 1
            assert queue_store.get_stats().pending == 1
            # Strictly 1 subprocess invocation for the entire HTTP delivery!
            assert len(counter_file.read_text(encoding="utf-8").splitlines()) == 1

            # 2. Ignored event -> 200 {"ignored": True, "reason": "ping event"}
            status, resp = _post_json(
                base_url,
                json.dumps({"event_type": "ping"}).encode(),
                headers={"X-Corp-Token": "valid-corp-token"},
            )
            assert status == 200
            assert resp == {"ignored": True, "reason": "ping event"}

            # 3. Invalid token -> 401; forbidden -> 403; malformed JSON -> 400
            status, resp = _post_json(base_url, b"{}", headers={"X-Corp-Token": "wrong"})
            assert status == 401
            assert "bad token" in resp["error"]

            status, resp = _post_json(base_url, b"{}", headers={"X-Corp-Token": "forbidden"})
            assert status == 403

            status, resp = _post_json(
                base_url, b"not-json", headers={"X-Corp-Token": "valid-corp-token"}
            )
            assert status == 400

            # 4. Plugin crash / empty stdout -> 502 with generic safe message (no leaked secrets)
            status, resp = _post_json(
                base_url,
                b"{}",
                headers={"X-Corp-Token": "valid-corp-token", "X-Test-Mode": "crash"},
            )
            assert status == 502
            assert resp == {"error": "event source plugin execution failed"}

            status, resp = _post_json(
                base_url,
                b"{}",
                headers={"X-Corp-Token": "valid-corp-token", "X-Test-Mode": "empty"},
            )
            assert status == 502

            # 5. Missing requiredEnv -> 503 BEFORE spawning subprocess!
            prev_invocations = len(counter_file.read_text(encoding="utf-8").splitlines())
            monkeypatch.delenv("CORP_HOOK_TOKEN")
            status, resp = _post_json(base_url, b"{}", headers={"X-Corp-Token": "valid-corp-token"})
            assert status == 503
            assert resp == {
                "error": "plugin configuration error",
                "missing_env": ["CORP_HOOK_TOKEN"],
            }
            assert len(counter_file.read_text(encoding="utf-8").splitlines()) == prev_invocations
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)
