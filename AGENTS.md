# AGENTS.md

This file provides guidance to Kimi Code agents when working with code in this repository.

## Project Overview

**Zima Blue CLI** is a Python-based AI Agent orchestration platform. It manages execution of AI agents (Kimi, Claude) through composable YAML configurations and Jinja2 prompt templates. Named after the sci-fi story about returning to simplicity.

## Development Commands

```bash
# Install (editable mode) — uv sync installs all deps including dev
uv sync

# Run CLI (inside uv-managed venv)
uv run zima --help
uv run zima pjob run <pjob-code>

# Format
uv run black zima/ tests/ --line-length 100

# Lint
uv run ruff check zima/ tests/

# Run all tests
uv run pytest

# Run only unit tests
uv run pytest tests/unit/

# Run only integration tests
uv run pytest tests/integration/

# Run a single test file
uv run pytest tests/unit/test_models_agent.py

# Run a single test
uv run pytest tests/unit/test_models_agent.py::TestAgentConfig::test_from_dict -v

# Cleanup temp files
uv run python scripts/cleanup.py --auto
```

## Architecture

### Configuration Entity System (8 + 1 types)

The core design is composability through nine YAML-based configuration types:

| Entity | Model | Purpose |
|--------|-------|---------|
| Agent | `AgentConfig` | AI executor config (kimi/claude/pi/agy), builds CLI commands |
| Workflow | `WorkflowConfig` | Jinja2 prompt templates with typed variable definitions |
| Variable | `VariableConfig` | Key-value data for template rendering |
| Env | `EnvConfig` | Secrets and env vars (env/file/cmd/vault sources) |
| PMG | `PMGConfig` | Dynamic CLI parameter groups with conditions |
| **PJob** | `PJobConfig` | **Execution layer** — composes all above into a runnable job |
| **Schedule** | `ScheduleConfig` | **Daemon scheduling** — 32-cycle PJob scheduling with stages |
| **Route** | `RouteConfig` | **Event routing** — declarative match rules, fail-closed actor allow-list, and PJob variable mapping (#319) |
| **Source** | `SourceConfig` | **Pull event source** — declarative polling (plugin/CLI drivers, interval/backoff caps, persistent cursor) (#350) |

**Resolution precedence** (highest to lowest): PJob runtime overrides → PJob explicit refs → Agent defaults → System defaults.

### Key Layers

- **`zima/cli.py`** — Typer CLI entry point. Registers subcommand groups. Has Windows UTF-8 fix.
- **`zima/commands/`** — CLI subcommand implementations (`agent`, `workflow`, `variable`, `env`, `pmg`, `pjob`, `plugin`, `schedule`, `daemon`, `webhook-server`, `serve`, `service`, `events`, `queue`, `route`, `source`, `ticket`, `ui`).
- **`zima/config/manager.py`** — `ConfigManager`: unified CRUD for all config types. Single class handles create/read/update/delete/list for every entity kind via `KINDS` set.
- **`zima/models/`** — Dataclasses for each entity. `BaseConfig` provides common YAML load/save. `Metadata` has code/name/description.
- **`zima/execution/executor.py`** — `PJobExecutor`: resolves ConfigBundle (agent+workflow+variable+env+pmg), renders template, builds command, executes subprocess.
- **`zima/models/config_bundle.py`** — `ConfigBundle`: assembled config set ready for execution.
- **`zima/core/kimi_runner.py`** / **`zima/core/claude_runner.py`** — Agent-specific subprocess runners for Kimi and Claude. (`pi` and `agy` reuse the executor's generic subprocess + stdin-pipe path; `agy` bridges stdin to `agy -p <prompt>` via `zima/execution/agy_wrapper.py`.)
- **`zima/execution/background_runner.py`** — Background PJob execution in detached process.
- **`zima/execution/history.py`** — Execution history tracking with PID recording.
- **`zima/execution/target_resolver.py`** — `ExecutionTarget` (decoupled PR + generic non-PR target resolution and dedup revision keying via `revision` / `trigger_event_id` / `event_id` / `head_sha`, #318).
- **`zima/execution/actions_runner.py`** — `ActionsRunner`: executes preExec actions before agent starts and postExec actions after agent exit. Supports `SkipAction` to short-circuit execution when preExec finds no work.
- **`zima/actions/base.py`** — `ActionProvider` ABC — interface all providers implement (add_label, remove_label, post_comment, fetch_diff, scan_prs, verify_pr_label — fail-closed by default).
- **`zima/actions/registry.py`** — `ProviderRegistry`: discovers providers (built-in github + external) via the `zima.action_providers` entry-point group.
- **`zima/actions/exceptions.py`** — `ProviderNotFoundError`, `ProviderError`.
- **`zima/providers/__init__.py`** — provider adapters package (concrete `GitHubProvider` lives in `github.py`); built-ins register via the `zima.action_providers` entry-point in `pyproject.toml`.
- **`zima/models/defaults.py`** — Default action-provider name resolution (`ZIMA_GIT_REPO_PROVIDER`).
- **`zima/models/ports.py`** — `ConfigStore` Protocol (DIP port for `zima.models`).
- **`zima/execution/secret_resolver.py`** / **`zima/execution/template_renderer.py`** — secret resolution + template rendering (IO moved out of `zima.models`).
- **`zima/providers/github.py`** — `GitHubProvider`: wraps `gh` CLI for label/comment/diff/scan_prs operations.
- **`zima/models/actions.py`** — `PreExecAction` / `PostExecAction` / `ActionsConfig`: dataclasses for PJob pre-execution and post-execution automation.
- **`zima/review/parser.py`** — `ReviewParser`: parses `<zima-review>` XML blocks from agent stdout into structured review results.
- **`zima/plugins/`** — Private Git event-source plugin lifecycle & runtime (#368): `zima-plugin.yaml` manifest validation (`manifest.py`), atomic `installed.json` ledger locking `commit_sha` (`store.py`), staging/rollback installer with per-plugin isolated `.venv` (`installer.py`), `zima plugin init` scaffolding (`scaffold.py`), bounded short-lived subprocess runner (`runner.py`), and symmetric Push CLI/stdio JSON v1 protocol (`push_protocol.py`, `push_source.py` `CliPushEventSource`); managed via `zima plugin`.
- **`zima/sources/`** — Push: `EventSource` ABC (`base.py`), entry-point `SourceRegistry` (`registry.py`, group `zima.event_sources`), built-in GitHub Webhook / `scan_pr` adapters (`github.py`, #316), `GenericWebhookSource` (`generic_webhook.py`, HMAC-SHA256 + ±300s replay guard + `POST /webhook/<source_name>`, #322), and `SourceConfigError` (HTTP 503 for missing plugin `requiredEnv`, #368). Pull (#350): `PollingSource` ABC + CLI/stdio JSONL v1 codec (`polling.py`), `zima.polling_sources` registry (built-in `file-jsonl`), and `cursor_store.py` (`events.db` `source_cursors`).
- **`zima/events/`** — `EventEnvelope` (`envelope.py`) and SQLite WAL `EventLedger` (`ledger.py`, `ZIMA_HOME/events.db`), inspected via `zima events` (#315); `semantic.py` defines the source-agnostic `zima.semantic/v1` projection contract (`zima events validate-contract`, #351).
- **`zima/queue/`** — `DispatchQueueStore` (`store.py`) and `DispatchWorker` (`dispatcher.py`: global concurrency cap + per-`thread_key` serialization), inspected via `zima queue` (#317).
- **`zima/router/`** — `RouteEngine` (`engine.py`: priority matching + fail-closed actor allow-list) and `RouteAuditStore` (`audit.py`: `route_audits`), inspected via `zima route` (#319).
- **`zima/projection/`** — Read-only `ThreadProjector` (`projector.py`: secret redaction, strict UTF-8 byte caps, `thread-context.{md,json}` & cross-thread `ticket-context.{md,json}` injection), inspected via `zima events thread` / `zima ticket show --context` (#320, #321).
- **`zima/tickets/`** — `TicketStore` (`store.py`: `Ticket`, `ticket_threads` `observe`/`authorize`, Python frozen + SQLite trigger immutable `Mandate`, `mandate_executions` audit; cross-channel correlation via semantic `correlation_keys` with source-namespace anti-squatting, #351), managed via `zima ticket` (#321).
- **`zima/serve/`** — Unified cross-platform gateway (`runtime.py` `GatewayConfig`/`run_gateway`, `process.py` self-hosted background start/stop/status/logs + PID identity check, `healthcheck.py` container probe, `service.py` Linux `systemd --user` & macOS `launchd` thin wrappers; #312–#314; `poller.py` `PollingManager` runs Pull sources via `--poll-source` with 3-tier limit inheritance, #350/#368).
- **`zima/observe/`** — Reusable, UI-framework-free read-only query and ViewModel aggregation layer (`models.py`, `service.py` `ReadOnlyObserver`, `formatters.py`) shared by the TUI and future Web Console; detects legacy `zima webhook-server /health` (#360) and surfaces installed private Git plugins (#368) without creating `events.db` (#348).
- **`zima/tui/`** — Optional Textual read-only observation console (`app.py` `ZimaObserveApp`, `render.py` markup-safe Rich `Text` renderers) installed via `zima-blue-cli[tui]` and launched by `zima ui` (#348, #368).
- **`zima/scenes.py`** — `Scene` dataclass, `load_scenes()` merges built-in scenes with user-defined `~/.zima/scenes.yaml`.
- **`zima/daemon_runner.py`** — Entry point for detached daemon process (`python -m zima.daemon_runner`).
- **`zima/core/daemon_scheduler.py`** — `DaemonScheduler`: 32-cycle PJob scheduling with stage timers, PJob spawn/kill, JSONL history.
- **`zima/commands/webhook.py`** — `webhook-server` command: runs the HTTP receiver and optionally connects to smee.io.
- **`zima/webhook/server.py`** — `run_server`: local HTTP server that receives GitHub `pull_request` webhooks and triggers PJobs.
- **`zima/webhook/smee.py`** — `run_smee_client`: smee.io SSE client that forwards public webhook events to the local server.
- **`zima/webhook/payload.py`** — Webhook payload parsing and `X-Hub-Signature-256` verification.
- **`zima/utils.py`** — Shared utilities (`ensure_dir`, etc.).

### Execution Flow

```
zima pjob run <code>
  → PJobExecutor loads PJobConfig
  → Resolves referenced Agent/Workflow/Variable/Env/PMG
  → Renders Workflow template with Variables
  → Builds CLI command from Agent parameters
  → Runs preExec actions (e.g., scan_pr) before agent starts
     → If SkipAction raised, returns ExecutionResult(status=SKIPPED)
  → Executes subprocess (kimi/claude/pi/agy)
  → Runs postExec actions through configured provider (label/comment) in finally block
  → Captures output, stores execution history centrally
  → Returns ExecutionResult
```

**Post-exec actions** run unconditionally in the `finally` block:
- On success (returncode=0): `condition: success` actions fire
- On failure/timeout/cancel: `condition: failure` actions fire, `action_errors` recorded
- Reviewer PJobs: `<zima-review>` XML in stdout is parsed, verdict maps to effective returncode

### Webhook Server

`zima webhook-server` is a webhook-driven alternative to the 45-minute daemon schedule. Instead of polling, it receives GitHub `pull_request` events (e.g., `labeled`) and immediately triggers the configured PJobs.

- **`zima webhook-server --pjob <code> [--smee-url <url>] [--secret <secret>]`** runs a local HTTP server on `--port` (default `8765`).
- When `--smee-url` is provided, a background thread connects to smee.io via SSE and forwards events to `http://127.0.0.1:<port>/webhook`.
- **Trust model**: when smee drops `rawBody`, the forwarder re-signs events locally (PR #150) — HMAC then authenticates "the local forwarder", not "GitHub origin"; the smee channel is publicly readable, so injected events are possible (guards: zima:needs-review label only, repo allow-list, 60s dedup)
- The server verifies `X-Hub-Signature-256` when `--secret` is set, filters for `zima:needs-review` labels, and spawns `zima pjob run <code> --set-var=repo=... --set-var=pr_number=... --set-var=pr=... --set-var=head_sha=...` for each configured PJob (pr_number is the consumed name; bare pr is a temporary compatibility alias).
- **Multi-repo routing** (`--repo`, repeated): bind each `--pjob` to a repo in order — `--pjob A --repo owner1/repo1 --pjob B --repo owner2/repo2`. An event then fires only the PJob whose repo matches (case-insensitive); events for unbound repos are ignored (logged), not broadcast. Omit `--repo` entirely to keep legacy broadcast mode (one PJob set, any repo). One smee channel + one server + one unit can serve many repos this way.
- Example configs are in `examples/webhook/`, including sample agents, workflows, variables, envs, and PJobs for both Claude and Kimi code review.

### Data Layout

```
~/.zima/
├── configs/{agents,workflows,variables,envs,pmgs,pjobs,schedules,routes,sources}/   # YAML configs
├── plugins/                   # Installed private Git plugins (installed.json, .plugins.lock, <name>/ + isolated .venv) (#368)
├── serve/                     # Unified gateway runtime (serve.pid, serve.log, scheduler/) (#312)
├── daemon/                    # Legacy daemon runtime (PID, state, logs, history)
│   ├── daemon.pid
│   ├── daemon.log
│   ├── state.json
│   └── history/*.jsonl
├── temp/                      # Temporary execution artifacts
│   └── pjobs/                # PJob working dirs (prompt.md, thread-context.{md,json}, ticket-context.{md,json}, mandate-summary.md)
├── history/
│   ├── pjobs.json           # Execution history (per-PJob records, max 100 each)
│   └── pjobs/<code>/<id>.json # Per-execution runtime state files
├── events.db                 # SQLite WAL ledger, dispatch_queue, route_audits, tickets/mandates, webhook_dispatches, source_cursors (#315–#322, #350)
└── scenes.yaml                # User-defined quickstart scene overrides
```

**Execution artifacts** (ephemeral by default):
- Working directory: `~/.zima/temp/pjobs/<code>-<id>/` (under ZIMA_HOME, not system temp)
- Rendered prompt: `<temp_dir>/prompt.md`
- Temp dir is cleaned up after execution unless `keep_temp` or `save_to` is set
- Full stdout/stderr is returned in-memory; only a 500-char preview is persisted to history

Customizable via `ZIMA_HOME` env var.

### Legacy Components (Unused in v2)

`core/daemon.py`, `core/scheduler.py`, `core/state_manager.py` — retained for reference only. v2 replaced 15-min cycle architecture with single execution (see ADR 004). `core/daemon_scheduler.py` is the new v3 daemon scheduler.

## Code Conventions

- **Python 3.10+**, dataclasses (not pydantic models despite pydantic being a dependency)
- **Build system**: hatchling (configured in `pyproject.toml`)
- **Black** formatting at 100 chars, **ruff** for linting
- **Google-style docstrings**
- **YAML configs** follow Kubernetes-style `apiVersion: zima.io/v1` / `kind: X` / `metadata` / `spec` structure
- **Code identifiers** (`metadata.code`): lowercase letters, numbers, hyphens only, max 64 chars
- **Commit format**: `type(scope): description` (feat/fix/docs/test/refactor/chore)

## Testing

- **`tests/unit/`** — Pure unit tests for models and config manager
- **`tests/integration/`** — CLI command tests using Typer's `CliRunner`, subprocess integration tests
- **`tests/conftest.py`** — Fixtures: `isolated_zima_home` (temp ZIMA_HOME), `config_manager`, `cli_runner`, `unique_code`
- **`tests/base.py`** — `TestIsolator` base class with `setup_isolation` autouse fixture
- Integration tests are auto-marked with `@pytest.mark.integration` via `pytest_collection_modifyitems`
- Tests use `monkeypatch` to set `ZIMA_HOME` to temp directories for isolation
- **Coverage threshold**: 60% (`fail_under = 60` in `pyproject.toml`)
- **Test fixtures**: `tests/fixtures/configs/` — sample YAML configs for integration tests

## CI Pipeline

- **GitHub Actions** on push/PR to `main` (workflow accepts `master` too, see `.github/workflows/integration-test.yml`)
- Lint: `uv run ruff check zima/ tests/ scripts/` + `uv run black --check zima/ tests/ scripts/ --line-length 100` + `uv run lint-imports`
- Test: `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60` (Python 3.10/3.13 matrix)
- Release-only fast track (#364): PRs touching only `pyproject.toml`/`uv.lock`/`CHANGELOG.md` with a verified single version-line bump skip `test-fast` via `detect-release-only`
- Publish: `.github/workflows/publish.yml` triggers on GitHub Release published (created by `scripts/release.py run` pinned to the release PR's mergeCommit)

## Extension Points

To add a new **Agent type** (e.g., a new AI CLI):
1. Add to `VALID_AGENT_TYPES` and parameter template in `zima/models/agent.py`
2. Implement `_build_*_command` method in `AgentConfig`

Note: `pi` type is supported (pi-coding-agent print mode). It uses `--mode` for output format (not `--output-format`), `needs_stdin_pipe=True` (stdin-piped like claude), and relies on `Popen(cwd=)` (no `--work-dir` flag).

Note: `agy` type is supported (Antigravity CLI headless print mode via `python -m zima.execution.agy_wrapper` + `needs_stdin_pipe=True`). Defaults to `--mode plan` for read-only safety, omits `--agent`, and relies on `Popen(cwd=)` (no `--work-dir` flag).

To add a new **Configuration Entity**:
1. Create model in `zima/models/<entity>.py`
2. Add kind to `ConfigManager.KINDS`
3. Create commands in `zima/commands/<entity>.py`
4. Register Typer subcommand in `zima/cli.py`
5. Add example YAML to `zima/templates/examples.py` (`EXAMPLES` dict + `VALID_KINDS`)

## Gotchas

### GitHub PR Code Review Feedback

PR reviews use three independent APIs. Different CR tools submit via different endpoints. To get complete feedback you must check all three:
- Issue comments: `gh api repos/{owner}/{repo}/issues/{n}/comments`
- Reviews: `gh api repos/{owner}/{repo}/pulls/{n}/reviews`
- Inline comments: `gh api repos/{owner}/{repo}/pulls/{n}/comments`

### Daemon / Subprocess Patterns

- Detached subprocess: must set `stdin=subprocess.DEVNULL` to prevent stdin blocking
- Daemon threading lock: use `RLock` not `Lock` (nested call chains will deadlock)
- Windows taskkill: add `/T` to kill entire process tree (PJob child processes don't die with daemon)
- Runtime paths must use `get_zima_home()` not `Path.home() / ".zima"` (respects ZIMA_HOME env var)
- Agent subprocesses are started with `start_new_session=True` (own process group). Terminate them only through `zima.execution.process_control.terminate_process` (POSIX `killpg` / Windows `taskkill /T`); never hand-write terminate→wait→kill. Check liveness only via `history._is_pid_alive` (never `os.kill(pid, 0)` — on Windows it kills the target).
- Gateway-only secrets (`ZIMA_WEBHOOK_SECRET`) are scrubbed from child environments before spawning PJob / agent subprocesses; stale `ZIMA_THREAD_*` / `ZIMA_MANDATE_*` / `ZIMA_TICKET_*` vars are scrubbed at the top of executor injection helpers to prevent nested-PJob leakage.

## Documentation

- `CLAUDE.md` — Agent context file for Claude Code agents
- `docs/architecture/` — Current architecture (authoritative)
- `docs/history/` — Deprecated designs (reference only)
- `docs/decisions/` — ADRs; ADR-004 (single execution) is the current model
- `docs/design/` — Feature design documents (PJob design, API interface, etc.)