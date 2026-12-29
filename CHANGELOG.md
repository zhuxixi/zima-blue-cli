# Changelog

## [0.12.0] - 2026-12-29

### Features

- **release**: add deterministic release orchestrator, release-only CI fast track, and safe local upgrade (#364) (#365)
- **projection**: add universal EventEnvelope semantic contract and cross-channel Ticket correlation (#351) (#362)
- **sources**: add Pull polling source protocol, persistent cursors, and CLI plugin bridge (#350) (#361)
- **skill**: make PR CR auto-fix to LGTM default and decoupled from auth tiers (#356) (#358)
- **tui**: add read-only terminal observation console (zima ui) (#348) (#354)
- **skill**: add standalone cross-host session-relay skill (#347) (#352)
- **skill**: make session-finalize confidence-driven with post-hoc audit (#343) (#345)

### Fixes

- **observe**: detect legacy zima webhook-server /health in read-only TUI (#360)
- **pjob**: forward --work-dir override and log resolved absolute cwd (#293) (#355)

### Changes

- **skill**: rename session-finalize stage 1 heading to Session Travel (#357) (#359)
- **skill**: close session-finalize CR advisories and add 200-note window coverage check (#346) (#349)

[0.12.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.11.0...v0.12.0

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
