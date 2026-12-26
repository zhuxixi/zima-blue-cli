# Changelog

## [0.11.0] - 2026-12-26

### Features
- **sources**: add GenericWebhookSource plugin and multi-channel E2E loop (#322) (#340)
- **domain**: add Ticket, immutable Mandate authorization, and cross-thread projection (#321) (#339)
- **projection**: add read-only ThreadProjector and agent context injection (#320) (#337)
- **router**: declarative Route config, fail-closed actor allow-list engine, audit store, and zima route CLI (#319) (#336)
- **queue**: persistent dispatch queue, concurrency cap, per-thread locks, and zima queue CLI (#317) (#334)
- **sources**: add EventSource protocol and GitHub webhook/scan_pr adapters (#316) (#333)
- **events**: add EventEnvelope, SQLite WAL EventLedger, and zima events CLI (#315) (#332)
- **service**: add cross-platform host autostart wrappers (systemd & launchd) (#314) (#330)
- **docker**: add systemd-free Docker image, healthcheck, and non-blocking child reapers (#313) (#329)
- **serve**: add unified cross-platform gateway command (zima serve) (#328)
- **cr**: add round decay, non-runtime stratification, delta gate, and advisory cap (#326) (#327)
- **webhook**: add /health, /shutdown control plane and SIGTERM graceful shutdown (#311) (#324)

### Fixes
- **serve**: fix generic thread dedup revision, scrub webhook secret, and polish CLI status (#342)
- **test**: gate test_kimi_agent_real behind opt-in flag (#335) (#341)

### Changes
- **executor**: decouple PR validation and generalize target dedup/FailureGuard (#318) (#331)
- test(runtime): add CR pipeline regression suite and unify process helpers (#310) (#323) (#310)

[0.11.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.10.0...v0.11.0

## [0.10.0] - 2026-12-15

### Features
- **skill**: add Antigravity github-code-review-batch skill (#301) (#302)
- **agent**: support Antigravity CLI (agy) as a new agent type (#290) (#300)
- **workflow**: add Antigravity 6-step issue-driven loop and cross-host session-finalize (#296) (#298)
- **spec-cross-review**: 撞车时从允许集合内改选异构模型，而不是直接 fail-closed (#284) (#286)
- **skill**: 步 4 设计 gate 接入 Plannotator——浏览器批注评审替代纯文本 ⏸（issue #283） (#285)
- **skill**: 新增 session-finalize——会话收尾编排（issue #279） (#280)
- **agents**: spec-reviewer thinking high → max (#270) (#272)
- **skill**: wait-cr --pr mode for cross-host CR waits (#264) (#265)
- **skill**: github-issue-driven 启动时一次性授权——按档位自动放行 step 4 设计 gate 与 step 9 push/开 PR gate (#258) (#260)
- **skill**: spec-cross-review automation — dispatched reviewer + auto-converge loop (#254) (#255)
- **skill**: spec-cross-review — step-4 cross-review gate (#250) (#251)

### Fixes
- **session-finalize**: 旅程回放补全引用主题——脚本离线抽取 issue/PR 标题，模板禁止裸编号 (#295) (#297)
- **executor**: enforce timeout during stream reading, kill process tree, and mark partial usage ledger (#244) (#294)
- **skill**: session-finalize 时长统计与本地时区——脚本输出 duration/active/tz，模板不再让模型自行相减 (issue #282) (#291)
- **cr**: clear zima:needs-fix on the success branch (#267) (#277)
- **skill**: use machine-readable reviewer output schema (#274) (#275)
- **cr**: judge commit-metadata rules by merge form, clamp them to advisory (#253) (#268)
- **observability**: clamp parent/child split percentages in usage line (#247)

### Changes
- **skill**: 留档目录迁到 ~/.github-issue-driven（#259） (#261)
- **cr-batch**: document pi dispatch deployment prereqs + pi example agent (#248)

[0.10.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.9.0...v0.10.0

## [0.9.0] - 2026-09-20

### Features
- **observability**: execution usage ledger for tokens/cost (#213) (#243)
- **docs-gen**: CLI reference generator — Typer tree extraction, catalog, drift-proof rendering (2/4 of #228) (#234)
- **cr-batch**: deterministic trivial precheck for Step 1 (#223) (#232)
- **pr-automation**: sync cc cr-batch skill to pi version + bump 0.6.0 (#221) (#229)

### Changes
- **claude.md**: consolidate 5 stale auto/claude-md doc syncs (#230/#233/#237/#239/#241) (#242)
- **cr-batch**: merge dual CLAUDE checkers into single two-phase checker (#225) (#240)
- **cr-batch**: model tiering via PI_CR_FAST_MODEL/PI_CR_STRONG_MODEL env vars (#224) (#238)
- ci(docs): drift gate for generated cli-reference + path filters (A4) (#236) (#236)
- test(examples): validate example packs in CI — structure + strict template render (3/4 of #228) (#235) (#235)
- dual-path configuration baseline — guides, README rewrite, API-INTERFACE split (1/4 of #228) (#231)
- **claude.md**: auto-merge example — standalone script, history-layout consumer, unit tests (980bdca) (#208)
- **claude.md**: requireReview postExec gate + pr_* byte cap (#201) (#227)
- **claude.md**: failure_guard module entry in Key Layers + docs/superpowers/ pointer (#214)
- **skill**: release skill Step 11 — 本机服务升级与重启（发版闭环）(#222) (#226)
- **claude.md**: cr-batch skill docs are contract-locked (no hardcoded models) (#217)

[0.9.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.8.2...v0.9.0

## [Unreleased]

### Features

- **skill (session-relay)**: 新增独立跨宿主会话接力技能（`pi/session-relay/SKILL.md`），与 `session-finalize` 彻底解耦；默认纯只读输出含六要素（现状/锚点/已定决策/硬约束与已知坑/目标与基线核验/验收门禁）的 4 反引号一键复制接力 Prompt，支持显式要求时按需落盘 `handoff.md` 至跨宿主全局留档目录，并同步登记至 `pi/README.md` 与 `antigravity/README.md`（issue #347）
- **skill (session-finalize)**: 默认切换为置信度驱动自动收尾——第 2 段按客观完成度高置信度直通、低置信度或脏工作区 fail-closed 暂停，第 3.1 段唯一命中活跃 session 笔记默认 `jfox edit` 原地更新（已归档/达 200 条上限仍弹窗），第 3.2 段联动下游 `jfox-session-to-permanent` 默认自动放行并保留「手动收尾 / 逐条审阅」全手动逃生口，第 4 段升级为含 `jfox archive` 可逆撤回与 MOC 摘链删除指引的事后审计面板（issue #343）
- **skill**: 新增 Antigravity 版 `github-code-review-batch` 技能（`antigravity/skills/github-code-review-batch/`，使用 `<!-- agy-cr-meta -->` 独立前缀与单会话默认形态），通过薄分发器 `run_cr_script.py` 与参数化共享脚本零复制复用 `pi/` 全部 10 个确定性 CR 脚本，同步扩展 `zima-pr-monitor` / `wait-cr.py` 识别 `agy-cr-meta`，并补齐 `examples/webhook/` 的 `agy` CR 示例配置（issue #301）
- **skill**: 新增 Antigravity 6 步轻量 GitHub issue-driven 闭环（`antigravity/skills/github-issue-driven/`、
  统一可读性模板 `references/spec-template.md` 与 `include_only` 零复制挂载方案），升级
  `session_journey.py` 原生解析 Antigravity `transcript.jsonl`，并补强 `session-finalize` 与
  `zima-pr-monitor` 的跨宿主支持（issue #296）
- **skill**: 新增 `session-finalize`——会话收尾编排（旅程回放 → 主线判定 → jfox 沉淀 + 总结）
- **skill**: `github-issue-driven` 支持启动时一次性授权（`stepwise` / `design-only` /
  `auto` 三档）——授权落盘 `authorization.md`，step 4 设计 gate 与 step 9 push/开 PR
  gate 按档位放行；两档自动档（`auto` / `design-only`）合并前仍停一次（issue #258）
- **skill**: new `spec-cross-review` — step-4 design-doc cross-review (five lenses, three-tier
  findings, convergence gate before user confirmation) (#250; manual model switch superseded
  by #254 below)
- **skill**: 步 4 设计评审接入 Plannotator——`stepwise` / `design-only` 档收敛后用 `plannotator` 工具
  `annotate` + `gate: true` 在浏览器打开 spec 让用户批注 / 批准，`Feedback` 修订后自动重开、不补交叉复核，
  `Approve` 只追加 `Scope:` 不升档；`auto` 档不打开、不提示；非交互宿主降级为纯文本 ⏸ (issue #283)

### Changed

- **skill (spec-cross-review)**: reviewer `outputSchema` now has a machine-readable
  `references/output-schema.json` single source, explicit string enum types, recursive structural
  contract tests, and fail-closed handling for missing or invalid JSON; the Markdown schema copy
  and manual transcription path are removed (#274)
- **skill (spec-cross-review)**: `spec-reviewer` thinking raised from `high` to `max`,
  aligning with the CR decision in `2026-08-11-pi-agent-type-design.md`; deploy
  prerequisite now states the reviewer model must support the `max` level and puts the
  `modelScope.allow` step before the model override (#270)
- **skill (spec-cross-review)**: manual model-switching replaced by a dispatched
  `spec-reviewer` subagent — new `pi/agents/spec-reviewer.md` profile (fresh context,
  no write/edit tools, no model field), `pi.subagents.agents` package registration,
  one-shot preflight model gate (fail-closed), parent-orchestrated auto-converge loop,
  parent as sole writer of all traces; handoff literal replaced by a per-round
  progress line; contract tests rewritten (#254)
- **Behavior change (pi agents)**: pi runs no longer pass `--no-session`; the executor now passes
  `--session-dir <execution temp dir>/pi-sessions`, so the session file is written inside the
  execution's own temporary directory and deleted with it. The global pi session store
  (`~/.pi/agent/sessions`) is never touched. The `noSession` agent parameter is retired and
  ignored if still present in configs (#213).
- Execution history now records a `usage` ledger (tokens in/out, cache, estimated cost, per-model
  breakdown covering the parent agent and all subagents). `zima pjob history <code> --detail <id>`
  renders a summary line. Cost is a price-table estimate, not a cash figure (#213).

### Fixes

- **skill (session-finalize / github-issue-driven)**: 补齐 #343 三项边界文案并消除成熟库 200 条上限假阳性弹窗——同步 `antigravity/skills/github-issue-driven/SKILL.md` 步 6 为默认置信度驱动口径，明确 `session-finalize` 第 2 段「非用户主动触发（上游技能自动调用）」走 fail-closed 暂停确认、第 3.1 段无 `session_file` 仅凭标题唯一命中老笔记（及多条命中）仍弹窗三选一绝不静默覆写，并将第 3.1 段 200 条上限升级为「统一本地时区比较第 200 条 `created` 与本会话起始时间（`first_ts_display`）」的窗口覆盖判定（#346）
- **skill (session-finalize)**: `session_journey.py` now reports `duration_*` / `active_*` (idle gaps
  removed via `--idle-threshold`, default 600s) / `first_user_ts` / `last_user_ts` / `max_gap_*` and
  renders timestamps in local time by default (`--tz local|utc`); the SKILL.md journey template reads
  these fields instead of having the model subtract raw UTC timestamps (#282)
- **skill (session-finalize)**: `session_journey.py` now extracts per-stage issue/PR `refs` and
  offline titles from `gh` tool results (JSON, plain `title:`, TSV lists, and truncated JSON) while
  stripping injected `<skill>` blocks and rendering resolved titles in Markdown stage headings;
  `SKILL.md` requires readable topic headings instead of bare issue numbers (#295)

## [0.8.2] - 2026-09-04

### Fixes
- **cr**: failure-guard advisory follow-ups (#202) (#215)
- **executor**: byte-cap pr_diff env injection + requireReview postExec gate (#201) (#218)

### Changes
- **cr-batch**: fix model dispatch guidance for modelScope compatibility (#207) (#216)

[0.8.2]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.8.1...v0.8.2

## [0.8.1] - 2026-09-02

### Features
- **cr**: failure guard — cooldown after repeated invalid CR executions (#202) (#209)

[0.8.1]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.8.0...v0.8.1

## [0.8.0] - 2026-09-02

### Features
- **auto-merge**: auto approve + squash merge after CR convergence (#204) (#205)
- **skill**: zima-pr-monitor 监听机制升级——前台阻塞等待 CR job 完成（wait-cr helper） (#190)

### Fixes
- **cr**: 执行层同 PR 同 head 去重——防双执行流重复审查（#181） (#193)
- **cr**: make low severity findings non-blocking (#188)

### Changes
- **skill**: add acceptance layering to issue-driven workflow (#157) (#203)
- test: fix flaky uuid collision in stale-override assertions (#192 #177) (#200) (#200)
- **claude.md**: execution dedup guard, runtime state files, --dedup-off (497892b) (#194)
- **skill**: step 5 default execution model B — same-session absolute paths (#199)
- **skill**: issue-153 hardening — execution-model tradeoff, subagent cwd, push gate, cleanup list (#197)
- **claude.md**: pi skill script contract tests + wait-cr state-file dependency (#191)
- **skill**: pi skill 触发叙事从 daemon 45min 轮询改为 webhook 驱动（#186） (#187)
- **skill**: github-issue-driven 双 Bot 表述改为单 Bot（#184） (#185)
- **skill**: zima-pr-monitor 补多执行流判定纪律与合并前 in-flight 检查（#181） (#182)
- **claude.md**: pinned-PR fast path, gh pr diff gotcha, smee watchdog (#180)

[0.8.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.7.3...v0.8.0

## [0.7.3] - 2026-08-20

### Fixes
- **review**: CR batch skill hardening (#168 #169 #170 #173 #174 #175 #176 #154) (#178)

[0.7.3]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.7.2...v0.7.3

## [0.7.2] - 2026-08-20

### Features
- **skill**: adapt github-code-review-batch to pi-coding-agent (#162)

### Fixes
- **skills**: ignore pi/README.md in skill scan to silence description-required warning (#171)
- **webhook**: smee SSE 僵尸连接心跳看门狗 (#163) (#166)
- **webhook**: fetch_diff uses gh pr diff (pr view --patch is not a flag) (#165)

[0.7.2]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.7.1...v0.7.2

## [0.7.1] - 2026-08-19

### Fixes
- **executor**: trust pinned PR in preExec scan_pr (#158) (#159)

[0.7.1]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.7.0...v0.7.1

## [0.7.0] - 2026-08-16

### Features
- add pi skills package (github-issue-driven suite) (#152)
- **skill**: add pi release skill for #146 (#148)
- **webhook**: repo-routed PJobs so one server serves multiple repos (#145) (#147)
- **agent**: support pi-coding-agent as a new agent type for code review (#144)

### Fixes
- **webhook**: smee client forward 重签修复，webhook 触发链路首次可用 (#149) (#150)

### Changes
- **arch**: isolate zima.models behind ports; enforce with lint-imports gate (#141)
- **claude.md**: document webhook-triggered code review (#135) (#138)

[0.7.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.6.0...v0.7.0

## [0.6.0] - 2026-07-18

### Features
- **webhook**: webhook-triggered automatic code review (#135)

### Changes
- **claude.md**: note Kimi Code CLI migration (0.5.5) (#137)

[0.6.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.5.5...v0.6.0

## [Unreleased]

### Features

- **webhook**: add `webhook-server` command for GitHub webhook-driven code review triggers (#29)

### Breaking Changes

- **agent**: Kimi agent now uses the Kimi Code CLI (`kimi`) instead of the legacy `kimi-cli`. Existing Kimi agent configurations may generate different commands and should be recreated or updated.

## [0.5.3] - 2026-05-13

### Features
- **actions**: add git-pull preExec action type

### Changes
- **plan**: add implementation plan for issue #110 git-pull preExec action
- **spec**: add design for issue #110 git-pull preExec action

[0.5.3]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.5.2...v0.5.3

## [0.5.2] - 2026-05-10

### Fixes
- **agent**: update Claude template defaults for unattended daemon execution (#107)
- **workflow**: update code-review scene to use batch review skill trigger
- **providers**: configurable default provider via ZIMA_GIT_REPO_PROVIDER (#102)

### Changes
- **readme**: add AI coding pipeline coverage tracker (#103)
- **plan**: add implementation plan for issue #103 README pipeline tracker
- **spec**: add design for issue #103 README pipeline coverage tracker

[0.5.2]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.5.1...v0.5.2

## [0.5.1] - 2026-05-06

### Fixes
- **execution**: guard empty repo in preExec scan_pr (#96)
- **quickstart**: code-review scene preExec, variables, repo detection (#95)

### Changes
- add implementation plan for issue #83 quickstart scene fix
- add spec for issue #83 quickstart scene fix design
- add implementation plan for issue #80 multi-PR queue
- add spec for issue #80 multi-PR queue scan_pr design

[0.5.1]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.5.0...v0.5.1

## [0.5.0] - 2026-05-05

### Features
- multi-PR queue for scan_pr with skip logic (#80)

### Fixes
- **execution**: postExec action failures reflected in execution status (#92)

### Changes
- add implementation plan for issue #80 multi-PR queue
- add spec for issue #80 multi-PR queue scan_pr design

[0.5.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.4.2...v0.5.0

## [0.4.2] - 2026-05-03

### Fixes
- **executor**: preExec {{var}} substitution includes VariableConfig values (#88)

### Changes
- **plan**: add Issue #84 preExec render order implementation plan
- **spec**: add Issue #84 preExec render order fix design

[0.4.2]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.4.1...v0.4.2

## [0.4.1] - 2026-05-03

### Fixes
- **bundle**: inject_dynamic_vars priority when variable is None (#86)
- **executor**: run preExec before template rendering for dynamic vars (#85)

### Changes
- **plan**: add Issue #84 preExec render order implementation plan
- **spec**: add Issue #84 preExec render order fix design

[0.4.1]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.4.0...v0.4.1

## [0.4.0] - 2026-05-03

### Features
- **pjob**: CLI support for postExec actions configuration (#73)
- **scenes**: add default_actions to Scene for postExec label transitions
- **pjob**: add actions parameter to PJobConfig.create()
- PR code review automation with preExec actions and label management (#35)
- PJob 运行时状态追踪与生命周期管理 (#70) (#72)

### Fixes
- **pjob**: improve actions_remove empty list message and refactor tests (#81)
- **scenes**: deserialize default_actions dict from user scenes.yaml
- **quickstart**: pass scene default_actions to generated PJob (#74)
- **actions_runner**: inject pr_diff via fetch_diff in preExec scan_pr (#75 follow-up)
- **agent**: do not pass --work-dir or --cwd to Claude CLI (#64) (#71)
- **agent**: use --cwd for Claude agent instead of --work-dir (#69)

### Changes
- Merge pull request #78 from zhuxixi/fix/74-quickstart-actions
- add implementation plan for PJob actions CLI (#73)
- add design spec for PJob actions CLI (#73)

[0.4.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.3.1...v0.4.0

## [0.3.1] - 2026-04-27

### Features
- plugin-based Action Provider architecture (#63) (#65)

### Fixes
- **scenes**: change code-review template to use stable trigger keyword (#67)

### Changes
- add implementation plan for issue #60 (remove gemini agent type)
- add spec for issue #60 (remove gemini agent type)

[0.3.1]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.3.0...v0.3.1

## [0.3.0] - 2026-04-24

### Features
- add zima quickstart interactive wizard (#54) (#59)
- **serialization**: add core serialization module for snake_case/camelCase mapping (#14)
- PR CR automation with postExec actions (#56)
- **templates**: add reviewer PJob and variable configs
- **templates**: add reviewer-cr workflow template
- **executor**: integrate postExec actions after agent execution
- **execution**: add ActionsRunner for postExec automation
- **pjob**: add actions field to PJobSpec for post-exec automation
- **models**: add PostExecAction and ActionsConfig for PJob automation
- **github**: add GitHubOps wrapper for gh CLI
- **review**: add ReviewParser for structured review output
- **review**: add ReviewResult and ReviewIssue dataclasses
- **agent**: omit --model flag by default for all agent types (#55)

### Fixes
- allow list deserialization to handle non-dict items via from_dict()
- **serialization**: address round-1 CR feedback on PR #58
- address round-4 CR feedback + lint
- address round-3 CR feedback
- address round-2 CR feedback
- address CR feedback on PR CR automation
- **commands**: avoid list builtin shadowing in --example flag handlers

### Changes
- add implementation plan for issue #60 (remove gemini agent type)
- add spec for issue #60 (remove gemini agent type)
- type: ExtendDef.from_dict accepts dict | str
- convert serialization.py docstrings to Google style
- style: remove unused omit_empty import from pjob.py
- migrate package management from pip to uv (#51)
- test: add round-trip tests for all models with auto serialization (#14) (#14)
- migrate Schedule models to YamlSerializable with auto mapping (#14)
- migrate Actions models to YamlSerializable with auto mapping (#14)
- migrate PJob nested classes to YamlSerializable with auto mapping (#14)
- migrate Env/Variable/PMG/Workflow/Agent configs to auto spec mapping (#14)
- BaseConfig and Metadata use YamlSerializable with auto spec mapping (#14)
- implementation plan for issue #14 - unified camelCase/snake_case serialization
- design spec for issue #14 - unified camelCase/snake_case serialization
- style: black formatting
- test(integration): add end-to-end reviewer flow test

[0.3.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.2.0...v0.3.0

## [0.2.0] - 2026-04-22

### Features
- add release skill for version bump and GitHub Release automation
- **executor**: move PJob temp dir from system temp to ZIMA_HOME (#47)
- automated verification suite for issue #38 (#44)

### Fixes
- **release-skill**: use uv run and add uv.lock to bump workflow
- update AGENTS.md temp path, use temp_dir fixture in tests (#47)
- **pjob**: background log dir respects ZIMA_HOME (#48)
- add --version/-v flag to zima CLI (#46)
- **daemon**: error handling improvements in daemon commands (#41)

### Changes
- Merge pull request #50 from zhuxixi/fix/issue-47-pjob-temp-dir
- update CLAUDE.md Data Layout with temp/pjobs/ directory (#47)
- update session history
- fix data layout docs to match actual implementation (Issue #43)
- style: fix black formatting in mock_agent.py (#45) (#45)

[0.2.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.1.1...v0.2.0
