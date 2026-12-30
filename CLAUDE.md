# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

**Zima Blue CLI** is a Python-based AI Agent orchestration platform. It manages execution of AI agents (Kimi, Claude) through composable YAML configurations and Jinja2 prompt templates. Named after the sci-fi story about returning to simplicity.

The repo also ships a pi-coding-agent skills package (GitHub issue-driven dev loop): root `package.json` is its pi package manifest (not npm), skills live under `pi/` (`github-issue-driven` / `issue-research` / `zima-pr-monitor` / `github-code-review-batch`), installed locally via `pi install <repo path>`; pi worktrees use `.pi/worktrees/` (gitignored). `pi/zima-pr-monitor/scripts/wait-cr.py` block-waits read-only in one of two modes: locally on `~/.zima/history/pjobs/<code>/<execution_id>.json` until every running execution reaches terminal state (written only after postExec), or — when the trigger host has no zima runtime — with `--pr owner/repo#N`, polling PR `reviews` via `gh` until a `pi-cr-meta` / `cc-cr-meta` review lands on the current head. Changing that history layout or the review-meta contract breaks the skill.

`pi/github-code-review-batch` Step 1.0 runs a deterministic trivial precheck (`scripts/trivial_check.py`, #232): first-round-only (no prior pi-cr metadata), docs-only PRs (open, non-draft, every changed file ends `.md`, no rename/copy) short-circuit with a script-emitted `Status: PASS` report — Steps 2-9 and the PR comment are skipped, and trivial judgment belongs to the script alone (the LLM must never self-declare a PR trivial).

`examples/auto-merge/auto-merge-guarded.py` is a standalone stdlib-only script (not part of the `zima` package; deployed to `~/.zima/scripts/` and cron-scheduled on the owner machine) that auto-approves + squash-merges whitelisted PRs after CI green and Zima CR convergence — it parses `pi-cr-meta` in PR review bodies and reads the same `~/.zima/history/pjobs/<code>/` runtime state files as wait-cr.py, so that history layout now has a second out-of-package consumer.

The cr-batch skill ships a second copy as a Claude Code plugin: `plugins/pr-automation/skills/github-code-review-batch/` (cc side), synced from the pi version (#229) — scripts are copied verbatim except `pi-cr-meta`→`cc-cr-meta` literal swaps in `build_review_body.py`/`parse_metadata.py`, while SKILL.md/references are hand-adapted per harness (pi dispatch prose removed, metadata-detection direction flipped). Changes to either side must be ported to the other; the two copies drift on purpose in docs, never in the `Status:` 3-state / trigger-phrase / `<zima-review>` contracts.

## Development Commands

```bash
# Install (editable mode) — uv sync installs all deps including dev
uv sync

# Run CLI (inside uv-managed venv)
uv run zima --help
uv run zima pjob run <pjob-code>

# Format
uv run black zima/ tests/ scripts/ --line-length 100

# Lint
uv run ruff check zima/ tests/ scripts/

# Architecture dependency-direction contracts (layers + framework-free models)
uv run lint-imports

# Regenerate docs/cli-reference.md (required after any CLI command/option change; CI drift-gates it)
uv run python scripts/generate_cli_docs.py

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
- **`zima/execution/executor.py`** — `PJobExecutor`: resolves ConfigBundle (agent+workflow+variable+env+pmg), renders template, builds command, executes subprocess, runs postExec actions.
- **`zima/models/config_bundle.py`** — `ConfigBundle`: assembled config set ready for execution.
- **`zima/core/kimi_runner.py`** / **`zima/core/claude_runner.py`** — Agent-specific subprocess runners for Kimi and Claude. (`pi` and `agy` reuse the executor's generic subprocess + stdin-pipe path; `agy` bridges stdin to `agy -p <prompt>` via `zima/execution/agy_wrapper.py`.)
- **`zima/execution/background_runner.py`** — Background PJob execution in detached process.
- **`zima/execution/history.py`** — Execution history tracking with PID recording.
- **`zima/execution/actions_runner.py`** — `ActionsRunner`: executes postExec actions (GitHub label/comment) after agent exit.
- **`zima/execution/target_resolver.py`** — `ExecutionTarget` (#318): decouples PR-specific validation and generalizes dedup / FailureGuard keying for both PR `(repo, pr_number, head_sha)` and generic non-PR `(target_key, revision)` targets (resolving revision from `revision` / `trigger_event_id` / `event_id` / `head_sha`).
- **`zima/execution/failure_guard.py`** — Failure guard (#202, generalized in #318): skips agent launch during a cooldown after N consecutive failed/invalid executions per target (details in Gotchas).
- **`zima/actions/base.py`** — `ActionProvider` ABC: interface providers implement (add_label, remove_label, post_comment, fetch_diff, scan_prs, verify_pr_label — fail-closed by default).
- **`zima/actions/registry.py`** — `ProviderRegistry`: discovers providers (built-in github + external) via the `zima.action_providers` entry-point group (`importlib.metadata.entry_points`).
- **`zima/models/defaults.py`** — Default action-provider name resolution (`ZIMA_GIT_REPO_PROVIDER` env var).
- **`zima/models/ports.py`** — `ConfigStore` Protocol: the port `zima.models` depends on instead of concrete `ConfigManager` (DIP).
- **`zima/execution/secret_resolver.py`** — `SecretResolver` + env export; subprocess/IO moved out of `zima.models`.
- **`zima/execution/template_renderer.py`** — `render_workflow_template` / `validate_template_syntax`; jinja2 moved out of `zima.models`.
- **`zima/review/parser.py`** — `ReviewParser`: parses `<zima-review>` XML blocks from agent stdout into structured review results.
- **`zima/plugins/`** — Private Git event-source plugin lifecycle & runtime (#368): `zima-plugin.yaml` manifest schema/validation (`manifest.py`), atomic `installed.json` ledger locking `commit_sha` (`store.py`), staging/rollback installer with per-plugin isolated `.venv` (`installer.py`), `zima plugin init` scaffolding (`scaffold.py`), bounded short-lived subprocess runner (`runner.py`), and symmetric Push CLI/stdio JSON v1 protocol (`push_protocol.py`, `push_source.py` `CliPushEventSource`); managed via `zima plugin`.
- **`zima/sources/`** — Push: `EventSource` ABC (`base.py`), entry-point `SourceRegistry` (`registry.py`, group `zima.event_sources`), built-in GitHub Webhook / `scan_pr` adapters (`github.py`, #316), `GenericWebhookSource` (`generic_webhook.py`, HMAC-SHA256 + ±300s replay guard + `POST /webhook/<source_name>`, #322), and `SourceConfigError` (HTTP 503 for missing plugin `requiredEnv`, #368). Pull (#350): `PollingSource` ABC + pure CLI/stdio JSONL v1 codec (`polling.py`), `zima.polling_sources` entry-point registry (built-in `file-jsonl`), and `cursor_store.py` (cursors + backoff health persisted in `events.db` `source_cursors`).
- **`zima/events/`** — `EventEnvelope` (`envelope.py`) and SQLite WAL `EventLedger` (`ledger.py`, `ZIMA_HOME/events.db`), inspected via `zima events` (#315); `semantic.py` is the source-agnostic `zima.semantic/v1` projection contract (fields under `payload["semantic"]`, shared by tickets/projection/webhook/observe/CLI, offline-validated via `zima events validate-contract`, #351).
- **`zima/queue/`** — `DispatchQueueStore` (`store.py`) and `DispatchWorker` (`dispatcher.py`: global concurrency cap + per-`thread_key` serialization), inspected via `zima queue` (#317).
- **`zima/router/`** — `RouteEngine` (`engine.py`: priority matching + fail-closed actor allow-list) and `RouteAuditStore` (`audit.py`: `route_audits`), inspected via `zima route` (#319).
- **`zima/projection/`** — Read-only `ThreadProjector` (`projector.py`: secret redaction, strict UTF-8 byte caps, `thread-context.{md,json}` & cross-thread `ticket-context.{md,json}` injection), inspected via `zima events thread` / `zima ticket show --context` (#320, #321).
- **`zima/tickets/`** — `TicketStore` (`store.py`: `Ticket`, `ticket_threads` `observe`/`authorize`, Python frozen + SQLite trigger immutable `Mandate`, `mandate_executions` audit; cross-channel correlation via semantic `correlation_keys` with source-namespace anti-squatting, #351), managed via `zima ticket` (#321).
- **`zima/serve/`** — Unified cross-platform gateway (`runtime.py` `GatewayConfig`/`run_gateway`, `process.py` self-hosted background start/stop/status/logs + PID identity check, `healthcheck.py` container probe, `service.py` Linux `systemd --user` & macOS `launchd` thin wrappers; #312–#314; `poller.py` `PollingManager` runs Pull sources via `--poll-source` with 3-tier limit inheritance: `Source` → installed plugin manifest → system defaults, #350/#368).
- **`zima/observe/`** — Reusable, UI-framework-free read-only query and ViewModel aggregation layer (`models.py`, `service.py` `ReadOnlyObserver`, `formatters.py`) shared by the TUI and future Web Console; includes legacy `zima webhook-server /health` detection (#360) and installed private Git plugins health snapshots (#368) without creating `events.db` (#348).
- **`zima/tui/`** — Optional Textual read-only observation console (`app.py` `ZimaObserveApp`, `render.py` markup-safe Rich `Text` renderers) installed via `zima-blue-cli[tui]` and launched by `zima ui` (#348, #368).
- **`zima/providers/github.py`** — `GitHubProvider`: wraps `gh` CLI for label add/remove, comment post, PR diff fetch.
- **`zima/models/actions.py`** — `PostExecAction` / `ActionsConfig`: dataclasses for PJob post-execution automation.
- **`zima/scenes.py`** — `Scene` dataclass + `load_scenes()`: merges built-in scenes with user-defined `~/.zima/scenes.yaml` for quickstart wizard.
- **`zima/daemon_runner.py`** — Entry point for detached daemon process (`python -m zima.daemon_runner`).
- **`zima/__main__.py`** — Enables `python -m zima`; the webhook server triggers PJobs via `[python, -m, zima, pjob run, ...]`, so without this file triggers silently no-op.
- **`zima/webhook/`** — GitHub webhook receiver (`server.py` HTTP+spawn, `payload.py` PR-labeled parser + HMAC verify, `smee.py` SSE forwarder) behind the `webhook-server` subcommand; auto-triggers CR PJobs on `pull_request labeled zima:needs-review`.
- **`zima/core/daemon_scheduler.py`** — `DaemonScheduler`: 32-cycle PJob scheduling with stage timers, PJob spawn/kill, JSONL history.
- **`zima/utils.py`** — Shared utilities (`ensure_dir`, etc.).

### Execution Flow

```
zima pjob run <code>
  → PJobExecutor loads PJobConfig
  → Resolves referenced Agent/Workflow/Variable/Env/PMG
  → Renders Workflow template with Variables
  → Builds CLI command from Agent parameters
  → Runs preExec actions (e.g., scan_prs); SkipAction → ExecutionResult(status=SKIPPED)
  → Scan-discovered pr_* free text (pr_title/pr_url/pr_diff) is capped at 100_000 UTF-8 BYTES before subprocess env injection — kernel MAX_ARG_STRLEN bounds envp strings in bytes, so a char cap can't bound CJK text (E2BIG); cap hit = loud truncation (#201)
  → Dedup guard: same-(repo, pr_number, head_sha) review already running/succeeded recently → SkipAction (SKIPPED, no postExec); `--dedup-off` bypasses
  → Executes subprocess (kimi/claude/pi/agy)
  → Runs postExec actions (e.g. GitHub label transition) in finally block
  → Captures output, stores execution history centrally
  → Returns ExecutionResult
```

**Post-exec actions** run unconditionally in the `finally` block:
- On success (returncode=0): `condition: success` actions fire
- On failure/timeout/cancel: `condition: failure` actions fire, `action_errors` recorded
- Reviewer PJobs: `<zima-review>` XML in stdout is parsed, verdict maps to effective returncode
- `requireReview: true` on an action skips it unless stdout carried a valid review signal (closed `<zima-review>` XML or full `Status: PASS|NEEDS_FIX|NO_NEW_COMMITS` line — `has_valid_review_signal`); prevents needs-fix mislabeling when no review ever ran, e.g. E2BIG startup failure (#201)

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
├── state/
│   └── failure-guard/       # Failure-guard streak/cooldown state per target (#202, #318)
├── events.db                 # SQLite WAL ledger, dispatch_queue, route_audits, tickets/mandates, webhook_dispatches, source_cursors (#315–#322, #350)
└── history/
    ├── pjobs.json           # Execution history (per-PJob records, max 100 each)
    └── pjobs/<code>/<execution_id>.json   # Runtime state files (per-execution, written at start + updated on completion)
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
- **pi skill scripts** have contract tests under `tests/unit/` (`test_wait_cr.py`, `test_cr_batch_*.py`) run by the main pytest suite/CI — run them when editing `pi/*/scripts/*.py`; the cr-batch skill's `*.md` docs are contract-locked too (`TestModelDispatchDocs` reads every `*.md` under `pi/github-code-review-batch/` and fails on hardcoded model names — dispatch is env-driven via `PI_CR_FAST_MODEL` (fast tier) / `PI_CR_STRONG_MODEL` (strong tier), `flow.md` Step 4 preflight is the single source of truth; `TestModelTieringDocs` (#224) slices the tiering sections of `flow.md`/`delta-review.md`/`edge-cases.md` on literal markers, so rewording those section titles breaks tests)
- **cr-batch skill docs ship in two synced copies** — `pi/github-code-review-batch/` and `plugins/pr-automation/skills/github-code-review-batch/` (cc plugin): edit both together; the #225 single two-phase checker shape is contract-locked in both (`TestCheckerMergeDocs` / `TestCcCheckerMergeDocs`, which also enforces byte-identical checker prompt sections — legacy dual-checker tokens like `claude-checker-1/2` fail)
- **cc plugin cr-batch copy** has its own contract gate `tests/unit/test_cr_batch_plugin_contracts.py` (subprocess black-box: trigger phrases / `Status:` 3-state enum / `<zima-review>` trailer / `cc-cr-meta` round-trip + `run_tool_layer.py --files` smoke) — run it when editing `plugins/pr-automation/skills/github-code-review-batch/scripts/*.py`; it locks cc contracts only, no byte parity with the pi version
- **`examples/auto-merge/auto-merge-guarded.py`** (standalone example, see Project Overview) has tests under `tests/unit/` (`test_auto_merge_guarded.py`, loads the hyphen-named script via importlib) run by the main pytest suite/CI — run them when editing the script
- **`tests/integration/test_examples_validate.py`** (#235) validates the `examples/webhook` and `examples/sdd` packs in CI: every YAML installed into an isolated ZIMA_HOME and parsed through the domain models, plus strict render (StrictUndefined + sentinel values) of every example PJob template; per-pack entity counts are pinned in the test's `SCENES` dict — changing a pack's composition means updating it
- **`scripts/generate_cli_docs.py`** (#234) has tests under `tests/unit/test_generate_cli_docs.py` + `tests/integration/test_generate_cli_docs_smoke.py` (real-app smoke) — run them when editing the generator
- **`scripts/release.py`** (#364) deterministic release orchestrator has tests under `tests/unit/test_release_orchestrator.py` — run them when editing the script; skill `CHANGELOG.md` contract tests must pin shipped release sections (not `## [Unreleased]`), because `scripts/release.py` replaces `## [Unreleased]` on every release (#370)
- **`tests/integration/`** — CLI command tests using Typer's `CliRunner`, subprocess integration tests
- **`tests/conftest.py`** — Fixtures: `isolated_zima_home` (temp ZIMA_HOME), `config_manager`, `cli_runner`, `unique_code`
- **`tests/base.py`** — `TestIsolator` base class with `setup_isolation` autouse fixture
- Integration tests are auto-marked with `@pytest.mark.integration` via `pytest_collection_modifyitems`
- Tests use `monkeypatch` to set `ZIMA_HOME` to temp directories for isolation
- **Coverage threshold**: 60% (`fail_under = 60` in `pyproject.toml`)
- **Test fixtures**: `tests/fixtures/configs/` — sample YAML configs for integration tests

## CI Pipeline

- **GitHub Actions** on push/PR to `main` (workflow accepts `master` too, see `.github/workflows/integration-test.yml`); path filters include `scripts/**`, `docs/cli-descriptions.yaml`, `**/*.md`, `examples/**` — docs- or scripts-only changes run CI too (#236)
- Lint: `uv run ruff check zima/ tests/ scripts/` + `uv run black --check zima/ tests/ scripts/ --line-length 100` + `uv run lint-imports` (architecture contracts; gate on `.importlinter` / `.arch-governance.yml`)
- Docs drift gate (#236): CI reruns `scripts/generate_cli_docs.py` and fails on any diff in `docs/cli-reference.md` — regenerate + commit after changing CLI commands/options
- Test: `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60` (Python 3.10/3.13 matrix)
- Release-only fast track (#364): a PR touching only `pyproject.toml`/`uv.lock`/`CHANGELOG.md` with a verified single version-line bump is flagged by the `detect-release-only` job and skips `test-fast` (lint still runs; quality-gate honors the skip)
- Publish: `.github/workflows/publish.yml` triggers on GitHub Release published (created by `scripts/release.py run` pinned to the release PR's mergeCommit)

## Extension Points

To add a new **Agent type** (e.g., a new AI CLI):
1. Add to `VALID_AGENT_TYPES` and parameter template in `zima/models/agent.py`
2. Implement `_build_*_command` method in `AgentConfig`

Note: `pi` type is supported (pi-coding-agent print mode). It uses `--mode` for output format (not `--output-format`), `needs_stdin_pipe=True` (stdin-piped like claude), and relies on `Popen(cwd=)` (pi has no `--work-dir`/`--add-dir` flag, so `addDirs` is unsupported and warned+ignored, unlike kimi/claude).

Note: `agy` type is supported (Google Antigravity CLI headless print mode). Because `agy -p` takes the prompt as a flag argument rather than reading stdin, `AgentConfig` launches `[sys.executable, "-m", "zima.execution.agy_wrapper"]` with `needs_stdin_pipe=True`; the wrapper validates UTF-8 size under OS single-argv limits and replaces itself via `os.execvp` on POSIX (or `subprocess.run` on Windows). Defaults to `--mode plan` (read-only safety; default and `--sandbox` still write files) and omits `--agent` (avoids custom-agent quota multipliers).

To add a new **Configuration Entity**:
1. Create model in `zima/models/<entity>.py`
2. Add kind to `ConfigManager.KINDS`
3. Create commands in `zima/commands/<entity>.py`
4. Register Typer subcommand in `zima/cli.py`
5. Add example YAML to `zima/templates/examples.py` (`EXAMPLES` dict + `VALID_KINDS`). `EXAMPLES` is nested: `EXAMPLES[kind][example_name]` → YAML string.

## Gotchas

### Architecture Governance (dependency direction)

- `.arch-governance.yml` 是依赖方向的单一事实源；改它而非 `.importlinter`（后者由前者生成，CI 的 `uv run lint-imports` 读它），详见 ADR-005
- 分层是细粒度线性序（外/IO 层 → 内/领域层：`__main__`→`cli`→`commands`→`tui`→`observe`→`serve`→`daemon_runner|webhook`→`queue`→`event_router`→`core`→`providers`→`scenes`→`templates`→`plugins`→`execution`→`review`→`projection`→`tickets`→`sources`→`events`→`config`→`actions`→`models`→`utils`）；外层可 import 内层，反向即违规
- `zima.models` 是框架无关的领域核（最内层）：禁止 import `subprocess`/`jinja2`/`requests`/`typer`/`rich`/`textual`（`yaml`/`platform` 刻意不禁）
- 框架 IO 走 `zima/execution` 适配层（`secret_resolver.py` 解密钥、`template_renderer.py` 渲染 jinja2）；`models` 经 `models/ports.py` 的 `ConfigStore` Protocol 依赖抽象，不直接依赖具体 `ConfigManager`
- 内置 github provider 走 entry-point（`pyproject.toml` 的 `zima.action_providers`）注册，`actions` 层不 import `providers`

### GitHub PR Code Review Feedback

PR 评论有三个独立 API，不同 CR 工具用不同 API 提交，获取完整反馈必须查所有端点：
- Issue comments: `gh api repos/{owner}/{repo}/issues/{n}/comments`
- Reviews: `gh api repos/{owner}/{repo}/pulls/{n}/reviews`
- Inline comments: `gh api repos/{owner}/{repo}/pulls/{n}/comments`
- Diff patch: `gh pr diff <n> --repo <owner/repo>`（`gh pr view --patch` 不是合法 flag）

### Daemon / Subprocess Patterns

- Detached subprocess: 必须设 `stdin=subprocess.DEVNULL` 防止 stdin 阻塞
- 守护进程内 threading lock: 用 `RLock` 而非 `Lock`（嵌套调用链会死锁）
- Windows taskkill: 加 `/T` 杀整个进程树（PJob 子进程不会随 daemon 一起死）
- 新增运行时路径必须用 `get_zima_home()` 而非 `Path.home() / ".zima"`（ZIMA_HOME env var）
- Agent subprocesses are started with `start_new_session=True` (own process group). Terminate them only through `zima.execution.process_control.terminate_process` (POSIX `killpg` / Windows `taskkill /T`); never hand-write terminate→wait→kill. Check liveness only via `history._is_pid_alive` (never `os.kill(pid, 0)` — on Windows it kills the target).
- Gateway-only secrets (`ZIMA_WEBHOOK_SECRET`) are scrubbed from child environments before spawning PJob / agent subprocesses (`webhook/server.py`, `queue/dispatcher.py`, and `PJobExecutor._resolve_env`); stale `ZIMA_THREAD_*` / `ZIMA_MANDATE_*` / `ZIMA_TICKET_*` vars are scrubbed at the top of executor injection helpers before early returns.

### Execution Dedup（同 PR 重复审查防护）

- preExec 后立即把 scan_pr_result（含 head_sha）与 pid 写进 running 状态文件，webhook/manual/daemon 并发流在 agent 运行期间即可互见（`update_runtime_state` 是 read-merge-write，文件不存在则 no-op）
- 同 PJob 同 (repo, pr_number, head_sha) 已有执行 running、或 30min 内 success → SkipAction（SKIPPED，无 postExec、无 label 变更）；`zima pjob run --dedup-off` 强制重跑
- 两侧 head_sha 都已知且不同 = 新 commit 新 review round，不去重；任一侧缺 head 保守视为同 head；failed/timeout/skipped 记录永不阻塞重跑；running 超 90min 视为崩溃死记录放行（PJob timeout 仅 30min）

### Failure guard (#202)

Repeated invalid CR executions on the same `(pjob, repo, pr_number, head_sha)` target trip a cooldown: after `ZIMA_FAILURE_GUARD_THRESHOLD` (default 2) consecutive executions with no valid `<zima-review>` verdict, the executor skips agent launch for `ZIMA_FAILURE_GUARD_COOLDOWN_MINUTES` (default 60). The skip happens before launch (status `skipped`, no postExec, no label churn). State lives in `<ZIMA_HOME>/state/failure-guard/*.json`; a corrupt state file fails closed (skip, not run). `NEEDS_FIX` is a valid review and clears the streak. `--dedup-off` does NOT bypass this guard — use `zima pjob run --failure-guard-off` for a deliberate operator retry (outcomes are still recorded).

Polling-path executions (daemon, no `head_sha` pin) collapse into a `--nohead` bucket — a new push does NOT reset that budget; `--failure-guard-off` is the operator escape. The override is runtime-only (`zima pjob run --failure-guard-off`); `spec.overrides.failureGuardOff` in PJob YAML has no effect.

### Agent CLIs

- Kimi agent 调用 `kimi`（Kimi Code CLI）二进制（旧名 `kimi-cli` 已废弃，0.5.5 迁移），运行 Kimi PJob 前需确保 `kimi` 在 PATH 中
- pi agent 调用 `pi`（pi-coding-agent）二进制，运行 pi PJob 前需确保 `pi` 在 PATH 中；pi 用 `--mode` 而非 `--output-format` 控制输出格式，`--thinking max` 默认深度思考，prompt 经 stdin pipe 传入（同 claude）
- agy agent 通过内置 `python -m zima.execution.agy_wrapper` 将 stdin prompt 转为 `agy -p <prompt>`（遵循单 argv 字节上限：POSIX 124 KiB / Windows 28 KiB），运行前需确保 `agy` 在 PATH 中（或设 `ZIMA_AGY_BIN`）；模板默认 `--mode plan` 防止 CR 改写仓库文件，默认不传 `--agent` 避免 custom-agent 倍率计费；`agy 1.5.25+` 在非 TTY 未信任工作区未复现拦截，如遇旧版或策略变更可先在终端信任工作区目录
- Kimi 旧参数 `maxStepsPerTurn`/`maxRalphIterations`/`maxRetriesPerStep`/`yolo`/`workDir` 已移除；四个 agent（kimi/claude/pi/agy）的工作目录统一由 subprocess `cwd` 控制（agent CLI 自身无 `--work-dir` flag）；`zima pjob run --work-dir <path>` 是运行时覆盖（优先于 `spec.execution.workDir`，路径指向文件则启动即报错），解析后的绝对 cwd 会记入执行 history（#293）

### Webhook Server

- `webhook-server` 默认 fail-closed：必须设 `--secret` 或 `ZIMA_WEBHOOK_SECRET`；`--allow-no-secret` 仅限本地 loopback 调试
- `--secret` 是 hidden option（避免出现在 `ps` / `/proc/<pid>/cmdline`），优先用 `ZIMA_WEBHOOK_SECRET` env var；`--smee-url` 做 SSRF 防护（仅允许 https smee.io），且**强制**要求 secret（smee channel 公开可读、可伪造）
- smee 事件无 rawBody 时转发器会用 secret 对 `json.dumps(body)` 重签再转发（#150）：此时 HMAC 只认证「经本地转发器」而非「GitHub 来源」；smee channel 公开可读，任何知道 channel URL 的人都能注入伪造事件触发 CR PJob（护栏：仅 zima:needs-review 标签事件、repo 白名单、60s 去重、触发自己的 PJob）。要端到端认证 GitHub 来源需用公网直投（GitHub → server，不经 smee）
- 触发的 PJob 经 `zima pjob run`（background_runner）后台执行，fire-and-forget，用 `zima pjob ps` 查看；agent 并发由 daemon 管，webhook 不做并发上限
- repo / head_sha 经严格 allow-list 校验后才传入 PJob `--set-var`（防模板注入）；同一 (event, pjob_code) 在 60s 窗口内去重，部分失败时仅该 code 不标记、可被 GitHub 重投重跑
- 触发时额外注入 `pr_number`（兼容别名 `pr`）pin 具体 PR：preExec `scan_pr` 命中 pin 走快路径，跳过 `gh pr list` 重扫/新鲜度过滤（GitHub 搜索索引滞后数秒，会漏掉刚触发本 run 的标签 → 误 SkipAction），但信任 pin 前必须经 `verify_pr_label`（`gh pr view --json labels` 直查 API）复验标签，伪造 pin → SkipAction；无 pin 的 daemon 轮询路径不变
- smee SSE 僵尸连接看门狗：smee.io keep-alive ping 帧（空 `data: {}`）直接跳过不转发；每 300s 向 channel 自 POST `_zima_probe` 探针事件，120s 内无回声（EventBus 脱落）则关闭重连，探针回声由读循环消费、绝不转发进 webhook
- 多仓库路由：`--repo`（repeatable）与 `--pjob` 按序 1:1 配对（`--pjob A --repo X --pjob B --repo Y`），事件只触发 `repo` 匹配的 PJob（大小写不敏感），未匹配 repo 的事件忽略且记日志、不广播 → 单实例可服务多仓库（共用一个 smee channel）。完全不传 `--repo` 保留广播模式（向后兼容）；一旦传任何 `--repo`，计数必须等于 `--pjob` 否则报错。路由逻辑在 `server.py::trigger_pjobs` 经 `PjobRoute(code, repo|None)` 实现，`payload.py` 的 `should_trigger_review` 只管事件合法性（不感知 repo 绑定）

### Release Orchestration (#364)

- `scripts/release.py` is the authoritative release orchestrator (`check`/`bump`/`verify`/`run`/`upgrade-local`, full usage in `scripts/README.md`); the `/release` skill and `.claude/skills/release/release_helper.py` are thin compatibility wrappers — don't hand-roll the flow
- Layer A `run` bumps files only inside a temp isolated `/tmp` worktree (main checkout untouched) and never touches local services; Layer B `upgrade-local` is manual-terminal-only (anti-suicide guards abort inside zima-runtime processes) and is never invoked by `run`
- stdout carries a single JSON result line, progress logs go to stderr — parse stdout, don't scrape stderr

## Documentation

- `AGENTS.md` — Agent context file for Kimi Code agents
- `docs/cli-reference.md` — **generated** by `scripts/generate_cli_docs.py` (#234), never hand-edit; command descriptions live in `docs/cli-descriptions.yaml` with exact bidirectional coverage — every CLI command needs a catalog entry and every entry must match a real command, so adding/renaming a command means updating the catalog then regenerating (else the generator or CI drift gate fails)
- `docs/architecture/` — **Current architecture** (authoritative); `data-and-runtime-reference.md` holds the data-model/runtime reference migrated out of the removed `docs/API-INTERFACE.md` (#231)
- `docs/guides/` — Hand-written English user guides (`configuration.md` absorbed API-INTERFACE's config spec); user-facing docs (README, `guides/**`, examples READMEs) are English-only per ADR-006
- `docs/history/` — Deprecated designs (reference only)
- `docs/decisions/` — ADRs; ADR-004 (single execution) is the current model, ADR-005 (architecture governance) defines the dependency-direction contract, ADR-006 (docs architecture)
- `docs/design/` — Feature design documents (PJob design, etc.; CLI-INTERFACE is marked historical, not a live interface reference)
- `docs/superpowers/` — Feature-dev working artifacts (plans/specs, e.g. failure-guard design) referenced from code docstrings; not architecture docs
