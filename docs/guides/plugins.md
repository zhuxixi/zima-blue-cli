# Private Git Plugin Guide (`zima plugin`)

Zima Blue CLI supports hosting internal business event sources (Jira, alerting platforms, custom ticketing, Feishu/IM bots, internal GitLab webhooks) in **private internal Git repositories** (such as self-hosted GitLab) without uploading code to GitHub or public PyPI.

Installed plugins live under `<ZIMA_HOME>/plugins/<name>/` with an atomic registry (`installed.json`) pinning each plugin's exact `commit_sha`. Upgrading or reinstalling `zima-blue-cli` never touches or removes `<ZIMA_HOME>/plugins/`.

---

## 1. Standard Plugin Repository Layout (`zima-plugin.yaml`)

Any Git repository containing a valid `zima-plugin.yaml` in its root directory is a standard Zima plugin repository:

```text
zima-plugin-jira-ops/
├── zima-plugin.yaml        # Required plugin manifest (apiVersion: zima.io/v1, kind: Plugin)
├── README.md               # Setup instructions and required environment variables
├── .gitignore              # Ignores .venv/, __pycache__/
├── requirements.txt        # Optional Python dependencies (empty = zero-network offline install)
├── src/
│   └── plugin.py           # Short-lived subprocess entrypoint (or Go/Node/Rust/Shell binary)
├── templates/              # Optional starter source.yaml / route.yaml examples
└── tests/
    └── test_contract.py    # Offline protocol & zima.semantic/v1 smoke test
```

### Bootstrap a New Plugin Repo (`zima plugin init`)

```bash
# Pull polling plugin (Python isolated .venv or cross-language CLI)
zima plugin init jira-ops --type pull-python
zima plugin init jira-ops --type pull-cli

# Push webhook plugin (Python isolated .venv or cross-language CLI)
zima plugin init feishu-bot --type push-python
zima plugin init feishu-bot --type push-cli
```

Validate the generated repository completely offline before pushing to internal GitLab:

```bash
zima plugin validate ./zima-plugin-jira-ops
python3 ./zima-plugin-jira-ops/tests/test_contract.py
```

---

## 2. Manifest Specification (`zima-plugin.yaml`)

```yaml
apiVersion: zima.io/v1
kind: Plugin
metadata:
  code: jira-ops            # lowercase letters, digits, hyphens (built-in names reserved)
  name: "Internal Jira Ops"
  version: "0.1.0"
  description: "Poll internal Jira OPS tickets into Zima"
spec:
  kind: pull-source         # pull-source | push-source (action-provider is reserved for future use)
  runtime: python           # python (isolated .venv) | cli (cross-language subprocess)
  entrypoint: src/plugin.py # required when runtime=python (relative path inside repo)
  requirementsFile: requirements.txt  # optional for runtime=python
  # command:                # required when runtime=cli (bare binary or repo-relative path)
  #   - ./bin/jira-poller
  timeoutSeconds: 30        # Pull: 0.1..3600 (default 30) | Push: 0.1..30 (default 10)
  maxOutputBytes: 4194304   # Pull: 1024..33554432 (default 4 MiB) | Push: 1024..4194304 (default 1 MiB)
  requiredEnv:              # Fail-closed at runtime if unset/empty
    - JIRA_API_TOKEN
  optionalEnv:
    - JIRA_BASE_URL
  defaultConfig: {}         # Optional static defaults passed to Push plugins
  sampleConfigs:
    source: templates/source.yaml
    route: templates/route.yaml
```

### Reserved Names & Security Rules
- **Built-in names cannot be shadowed**: `github`, `generic-webhook`, `file-jsonl`, and `webhook` are reserved.
- **No arbitrary install hooks**: `postInstall`, `preInstall`, `installScript`, and `hooks` are rejected fail-closed.
- **No path escapes**: `entrypoint`, `requirementsFile`, `sampleConfigs`, and relative `command[0]` must stay strictly inside the plugin repository root; escaping symlinks and repo-shipped `.venv/` directories are rejected during install.
- **Environment isolation**: Installed plugins receive only minimal OS baseline variables plus variables explicitly listed in `requiredEnv` / `optionalEnv`. Gateway secrets (`ZIMA_WEBHOOK_SECRET`) and nested context variables (`ZIMA_THREAD_*`, `ZIMA_MANDATE_*`, `ZIMA_TICKET_*`) are unconditionally stripped and forbidden from plugin manifests.

---

## 3. Installing from Private GitLab (`zima plugin install`)

Zima invokes the host `git` binary with `GIT_TERMINAL_PROMPT=0` and reuses your host SSH keys or git credential helper. Embedded credentials in HTTP(S) URLs (`https://user:token@...`) are rejected fail-closed.

```bash
# Install via SSH from internal GitLab pinned to a release tag
zima plugin install git@gitlab.corp.internal:team/zima-plugin-jira-ops.git --ref v0.1.0

# Install via HTTPS (uses host git credential helper) or local repo path
zima plugin install https://gitlab.corp.internal/team/zima-plugin-feishu-bot.git --ref main

# Install with a local alias (e.g. multiple teams using the same base repo)
zima plugin install git@gitlab.corp.internal:team/zima-plugin-jira-ops.git --name jira-payments
```

For `runtime: python`, Zima creates an isolated virtual environment at `<ZIMA_HOME>/plugins/<name>/.venv`.
- If no external dependencies are declared (empty `requirements.txt` and no `[project].dependencies`), installation completes **100% offline with zero PyPI network calls**.
- If external dependencies are declared, Zima installs them into the plugin's `.venv` via `uv pip install` (falling back to `python -m pip`), automatically respecting corporate `UV_INDEX_URL`, `PIP_INDEX_URL`, `SSL_CERT_FILE`, and `HTTP(S)_PROXY`.

### Lifecycle Management

```bash
zima plugin list                  # List installed plugins and pinned short SHAs
zima plugin show jira-ops         # Inspect full commit SHA, ref, manifest, and env vars
zima plugin validate jira-ops     # Re-validate installed plugin (add --check-env to verify requiredEnv)
zima plugin update jira-ops --ref v0.2.0  # Explicit update with automatic rollback on failure
zima plugin remove jira-ops       # Remove plugin (never edits <ZIMA_HOME>/configs/)
```

`zima ui` (`Gateway & Sources` panel) also displays installed plugins, their pinned commit SHAs, and runtime readiness (`ready` / `missing_env` / `broken`) in strict read-only mode.

---

## 4. Wiring Installed Plugins into `zima serve`

### Pull Plugins (`kind: pull-source`)

Reference the installed plugin name in `<ZIMA_HOME>/configs/sources/<source-code>.yaml` (no hardcoded server paths required). Multiple `Source` configs with distinct `metadata.code` values can share the same installed plugin:

```yaml
apiVersion: zima.io/v1
kind: Source
metadata:
  code: jira-team-a
  name: "Jira Team A"
spec:
  enabled: true
  driver: plugin
  plugin: jira-ops
  intervalSeconds: 30
  config:
    project: TEAMA
```

Validate and dry-run before enabling in `zima serve --poll-source jira-team-a`:

```bash
zima source validate jira-team-a
zima source poll jira-team-a --dry-run
```

### Push Plugins (`kind: push-source`) & Push CLI/stdio JSON v1 Protocol

Once a `push-source` plugin (e.g. `feishu-bot`) is installed, `zima serve` automatically exposes `POST /webhook/feishu-bot`. On each delivery, Zima spawns the plugin **once** as a short-lived isolated subprocess:

- **Input (`stdin`, single-line UTF-8 JSON + EOF)**:
  ```json
  {
    "protocol_version": 1,
    "source": "feishu-bot",
    "headers": {"x-webhook-token": "...", "content-type": "application/json"},
    "raw_body_base64": "eyJpZCI6IjEifQ==",
    "config": {}
  }
  ```
  Convenience env vars: `ZIMA_PUSH_PROTOCOL_VERSION=1`, `ZIMA_PUSH_SOURCE=feishu-bot`.
- **Output (`stdout`, single UTF-8 JSON object)**:
  - Accepted event: `{"type": "event", "event": { ... EventEnvelope ... }}` (HTTP `200`, routed through `EventLedger` -> `RouteEngine` -> `Ticket` -> `DispatchQueue`; `event.source` must match the installed plugin name).
  - Ignored event: `{"type": "ignored", "reason": "ping event"}` (HTTP `200`).
  - Rejected delivery: `{"type": "rejected", "http_status": 401, "reason": "invalid signature"}` (`http_status` must be `400`, `401`, or `403`).
- **Fail-closed error mapping**:
  - Missing `requiredEnv` -> HTTP `503` (`{"error": "plugin configuration error", "missing_env": [...]}`) without spawning the plugin.
  - Non-zero exit, timeout, output cap overflow, empty stdout, or invalid JSON -> HTTP `502` (`{"error": "event source plugin execution failed"}`) with redacted stderr logged.
