"""Standard Zima plugin Git repository scaffold generator (`zima plugin init`, #368)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from zima.plugins.manifest import MANIFEST_FILENAME, validate_plugin_name

VALID_SCAFFOLD_TYPES: frozenset[str] = frozenset(
    {"pull-cli", "pull-python", "push-cli", "push-python"}
)


class PluginScaffoldError(Exception):
    """Raised when initializing a plugin scaffold directory fails."""


@dataclass(frozen=True)
class ScaffoldResult:
    """Result of initializing a standard plugin repository on disk."""

    code: str
    plugin_type: str
    target_dir: Path
    files_created: tuple[str, ...]
    git_initialized: bool


def _env_prefix(code: str) -> str:
    return code.upper().replace("-", "_")


def _render_pull_script(code: str) -> str:
    return f'''#!/usr/bin/env python3
"""Pull polling source plugin '{code}' speaking Zima CLI/stdio JSONL v1."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone


def main() -> int:
    raw_in = sys.stdin.read().strip()
    req = json.loads(raw_in) if raw_in else {{}}
    source = str(req.get("source") or "{code}").strip().lower()
    cursor = req.get("cursor")
    config = req.get("config") or {{}}
    max_events = int(req.get("max_events") or 200)

    # Replace this stub with calls to your internal API (Jira, alerting, ticketing, etc.).
    # When cursor is already set in this starter template, emit no duplicate events.
    if cursor is None and max_events > 0:
        item_id = str(config.get("sample_id") or "SAMPLE-1")
        occurred_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        event = {{
            "source": source,
            "event_type": "item.created",
            "thread_key": f"{{source}}:{{item_id}}",
            "actor": "system",
            "idempotency_key": f"{{source}}:{{item_id}}:v1",
            "occurred_at": occurred_at,
            "payload": {{
                "semantic": {{
                    "schema": "zima.semantic/v1",
                    "title": f"Sample item {{item_id}} from {{source}}",
                    "summary": "Replace src/plugin.py with real upstream polling logic.",
                    "status": "open",
                    "priority": "medium",
                    "labels": ["starter"],
                    "correlation_keys": [f"{{source}}:{{item_id}}"],
                }},
            }},
            "raw_payload": {{"id": item_id}},
        }}
        sys.stdout.write(json.dumps({{"type": "event", "event": event}}, ensure_ascii=False) + "\\n")
        next_cursor = item_id
    else:
        next_cursor = cursor

    sys.stdout.write(
        json.dumps(
            {{"type": "cursor", "cursor": next_cursor, "has_more": False}},
            ensure_ascii=False,
        )
        + "\\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _render_push_script(code: str) -> str:
    token_env = f"{_env_prefix(code)}_WEBHOOK_TOKEN"
    return f'''#!/usr/bin/env python3
"""Push webhook source plugin '{code}' speaking Zima Push CLI/stdio JSON v1."""

from __future__ import annotations

import base64
import hmac
import json
import os
import sys
from datetime import datetime, timezone


def _emit(frame: dict) -> int:
    sys.stdout.write(json.dumps(frame, ensure_ascii=False) + "\\n")
    return 0


def main() -> int:
    raw_in = sys.stdin.read().strip()
    req = json.loads(raw_in) if raw_in else {{}}
    source = str(req.get("source") or "{code}").strip().lower()
    headers = req.get("headers") or {{}}
    raw_b64 = req.get("raw_body_base64") or ""

    # Optional token check when {token_env} is configured in the host environment.
    # For production deployments, move {token_env} into spec.requiredEnv in zima-plugin.yaml.
    expected_token = os.environ.get("{token_env}", "")
    if expected_token:
        provided = str(headers.get("x-webhook-token") or "")
        if not hmac.compare_digest(provided, expected_token):
            return _emit(
                {{"type": "rejected", "http_status": 401, "reason": "invalid webhook token"}}
            )

    try:
        raw_bytes = base64.b64decode(raw_b64.encode("ascii"))
        body = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return _emit({{"type": "rejected", "http_status": 400, "reason": "invalid JSON body"}})

    if not isinstance(body, dict):
        return _emit(
            {{"type": "rejected", "http_status": 400, "reason": "JSON body must be an object"}}
        )

    event_type = str(body.get("event_type") or "").strip()
    if event_type == "ping":
        return _emit({{"type": "ignored", "reason": "ping event"}})

    item_id = str(body.get("id") or "item-1").strip()
    actor = str(body.get("actor") or "webhook-sender").strip()
    delivery_id = str(body.get("delivery_id") or headers.get("x-delivery-id") or item_id).strip()
    occurred_at = str(
        body.get("occurred_at") or datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    )

    event = {{
        "source": source,
        "event_type": event_type or "message.created",
        "thread_key": f"{{source}}:{{item_id}}",
        "actor": actor,
        "idempotency_key": f"{{source}}:{{delivery_id}}",
        "occurred_at": occurred_at,
        "payload": {{
            "semantic": {{
                "schema": "zima.semantic/v1",
                "title": str(body.get("title") or f"Inbound event {{item_id}}"),
                "summary": str(body.get("summary") or "Inbound webhook event."),
                "status": str(body.get("status") or "open"),
                "priority": str(body.get("priority") or "medium"),
                "correlation_keys": [f"{{source}}:{{item_id}}"],
            }},
        }},
        "raw_payload": body,
    }}
    return _emit({{"type": "event", "event": event}})


if __name__ == "__main__":
    raise SystemExit(main())
'''


def _render_manifest(code: str, *, plugin_type: str, description: str) -> str:
    kind = "pull-source" if plugin_type.startswith("pull-") else "push-source"
    runtime = "python" if plugin_type.endswith("-python") else "cli"
    env_var = (
        f"{_env_prefix(code)}_WEBHOOK_TOKEN"
        if kind == "push-source"
        else f"{_env_prefix(code)}_API_TOKEN"
    )
    desc = description.strip() or f"Zima {kind} plugin for {code}"

    desc_yaml = json.dumps(desc, ensure_ascii=False)

    lines = [
        "apiVersion: zima.io/v1",
        "kind: Plugin",
        "metadata:",
        f"  code: {code}",
        f'  name: "{code}"',
        '  version: "0.1.0"',
        f"  description: {desc_yaml}",
        "spec:",
        f"  kind: {kind}",
        f"  runtime: {runtime}",
    ]
    if runtime == "python":
        lines.append("  entrypoint: src/plugin.py")
        lines.append("  requirementsFile: requirements.txt")
    else:
        lines.append("  command:")
        lines.append("    - python3")
        lines.append("    - src/plugin.py")

    if kind == "push-source":
        lines.append("  timeoutSeconds: 10")
        lines.append("  maxOutputBytes: 1048576")
    else:
        lines.append("  timeoutSeconds: 30")
        lines.append("  maxOutputBytes: 4194304")

    lines.append("  optionalEnv:")
    lines.append(f"    - {env_var}")
    lines.append("  sampleConfigs:")
    if kind == "pull-source":
        lines.append("    source: templates/source.yaml")
    lines.append("    route: templates/route.yaml")
    return "\n".join(lines) + "\n"


def _render_source_template(code: str) -> str:
    return f"""apiVersion: zima.io/v1
kind: Source
metadata:
  code: {code}
  name: "{code} Pull Source"
  description: "Declarative Pull source backed by installed plugin '{code}'"
spec:
  enabled: true
  driver: plugin
  plugin: {code}
  intervalSeconds: 30
  timeoutSeconds: 30
  maxEventsPerPoll: 200
  config:
    sample_id: SAMPLE-1
"""


def _render_route_template(code: str, *, kind: str) -> str:
    event_type = "item.created" if kind == "pull-source" else "message.created"
    return f"""apiVersion: zima.io/v1
kind: Route
metadata:
  code: {code}-route
  name: "{code} Observe Route"
  description: "Observe-only starter route for '{code}' events (upgrade auth before automating)"
spec:
  enabled: true
  priority: 100
  match:
    source: {code}
    eventTypes:
      - {event_type}
  auth:
    mode: observe
    allowAnyActor: false
    allowedActors:
      - system
"""


def _render_contract_test(code: str, *, kind: str) -> str:
    if kind == "pull-source":
        return f'''"""Offline smoke & wire-protocol test for Pull plugin '{code}'."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_pull_protocol_smoke() -> None:
    req = {{
        "protocol_version": 1,
        "source": "{code}",
        "cursor": None,
        "config": {{"sample_id": "SMOKE-1"}},
        "max_events": 10,
    }}
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "src" / "plugin.py")],
        input=(json.dumps(req) + "\\n").encode("utf-8"),
        capture_output=True,
        check=True,
    )
    frames = [json.loads(line) for line in proc.stdout.decode("utf-8").splitlines() if line.strip()]
    assert any(f.get("type") == "event" for f in frames)
    assert any(f.get("type") == "cursor" for f in frames)
    event = next(f["event"] for f in frames if f.get("type") == "event")
    assert event["source"] == "{code}"
    assert event["payload"]["semantic"]["schema"] == "zima.semantic/v1"


if __name__ == "__main__":
    test_pull_protocol_smoke()
    print("OK: pull protocol smoke test passed")
'''
    return f'''"""Offline smoke & wire-protocol test for Push plugin '{code}'."""

from __future__ import annotations

import base64
import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent


def test_push_protocol_smoke() -> None:
    body = json.dumps({{"id": "SMOKE-1", "actor": "alice", "title": "Smoke test"}}).encode("utf-8")
    req = {{
        "protocol_version": 1,
        "source": "{code}",
        "headers": {{"content-type": "application/json"}},
        "raw_body_base64": base64.b64encode(body).decode("ascii"),
        "config": {{}},
    }}
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "src" / "plugin.py")],
        input=(json.dumps(req) + "\\n").encode("utf-8"),
        capture_output=True,
        check=True,
    )
    frame = json.loads(proc.stdout.decode("utf-8").strip())
    assert frame["type"] == "event"
    event = frame["event"]
    assert event["source"] == "{code}"
    assert event["payload"]["semantic"]["schema"] == "zima.semantic/v1"


if __name__ == "__main__":
    test_push_protocol_smoke()
    print("OK: push protocol smoke test passed")
'''


def _render_readme(code: str, *, plugin_type: str) -> str:
    kind = "pull-source" if plugin_type.startswith("pull-") else "push-source"
    env_var = (
        f"{_env_prefix(code)}_WEBHOOK_TOKEN"
        if kind == "push-source"
        else f"{_env_prefix(code)}_API_TOKEN"
    )
    if kind == "pull-source":
        usage = f"""## Local Contract Validation

```bash
zima plugin validate .
python3 tests/test_contract.py
echo '{{"protocol_version":1,"source":"{code}","cursor":null,"config":{{}},"max_events":10}}' \\
  | python3 src/plugin.py \\
  | zima events validate-contract - --project
```

## Install from Internal GitLab

```bash
zima plugin install git@gitlab.corp.internal:team/zima-plugin-{code}.git --ref v0.1.0
```

Then copy `templates/source.yaml` into `~/.zima/configs/sources/{code}.yaml` and dry-run:

```bash
zima source validate {code}
zima source poll {code} --dry-run
```
"""
    else:
        usage = f"""## Local Contract Validation

```bash
zima plugin validate .
python3 tests/test_contract.py
```

For production deployments, move `{env_var}` from `spec.optionalEnv` to `spec.requiredEnv`
in `zima-plugin.yaml` so unauthenticated webhook deliveries are rejected fail-closed.

## Install from Internal GitLab

```bash
zima plugin install git@gitlab.corp.internal:team/zima-plugin-{code}.git --ref v0.1.0
```

Once installed, `zima serve` exposes `POST /webhook/{code}` automatically.
"""
    return f"""# Zima Plugin: `{code}` (`{plugin_type}`)

Standard Zima Blue CLI plugin repository (`{kind}`).

{usage}
"""


def render_plugin_scaffold(
    code: str,
    *,
    plugin_type: str,
    description: str = "",
) -> dict[str, str]:
    """Return a pure ``relative_path -> content`` map for a standard Zima plugin repository."""
    ok, err = validate_plugin_name(code)
    if not ok:
        raise PluginScaffoldError(err)

    norm_type = str(plugin_type or "").strip().lower()
    if norm_type not in VALID_SCAFFOLD_TYPES:
        raise PluginScaffoldError(
            f"Unsupported plugin type '{plugin_type}'; expected one of "
            f"{sorted(VALID_SCAFFOLD_TYPES)}"
        )

    kind = "pull-source" if norm_type.startswith("pull-") else "push-source"
    runtime = "python" if norm_type.endswith("-python") else "cli"

    files: dict[str, str] = {
        MANIFEST_FILENAME: _render_manifest(code, plugin_type=norm_type, description=description),
        "README.md": _render_readme(code, plugin_type=norm_type),
        ".gitignore": ".venv/\n__pycache__/\n*.pyc\n.pytest_cache/\n",
        "src/plugin.py": (
            _render_pull_script(code) if kind == "pull-source" else _render_push_script(code)
        ),
        "templates/route.yaml": _render_route_template(code, kind=kind),
        "tests/test_contract.py": _render_contract_test(code, kind=kind),
    }
    if kind == "pull-source":
        files["templates/source.yaml"] = _render_source_template(code)
    if runtime == "python":
        files["requirements.txt"] = (
            "# Add external Python dependencies below (one requirement per line).\n"
            "# Leave empty for zero-dependency offline installation.\n"
        )
    return files


def init_plugin_repo(
    code: str,
    *,
    plugin_type: str,
    target_dir: Path,
    description: str = "",
    init_git: bool = True,
) -> ScaffoldResult:
    """Write a standard Zima plugin repository scaffold to an empty or new ``target_dir``."""
    files = render_plugin_scaffold(code, plugin_type=plugin_type, description=description)
    dest = Path(target_dir).resolve()

    if dest.exists():
        if not dest.is_dir():
            raise PluginScaffoldError(f"Target path exists and is not a directory: {dest}")
        if any(dest.iterdir()):
            raise PluginScaffoldError(
                f"Target directory is not empty: {dest} (refusing to overwrite existing files)"
            )
    else:
        dest.mkdir(parents=True, exist_ok=True)

    created: list[str] = []
    for rel_path, content in sorted(files.items()):
        out_path = dest / rel_path
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(content, encoding="utf-8")
        if rel_path == "src/plugin.py" and sys.platform != "win32":
            os.chmod(out_path, 0o755)
        created.append(rel_path)

    git_initialized = False
    if init_git:
        try:
            proc = subprocess.run(
                ["git", "init", str(dest)],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            git_initialized = proc.returncode == 0
        except (OSError, subprocess.SubprocessError):
            git_initialized = False

    return ScaffoldResult(
        code=code,
        plugin_type=plugin_type.strip().lower(),
        target_dir=dest,
        files_created=tuple(created),
        git_initialized=git_initialized,
    )
