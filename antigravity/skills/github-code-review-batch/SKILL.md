---
name: github-code-review-batch
description: |
  对 GitHub Pull Request 进行批量/调度式代码审查（一次性短会话，非监听模式），
  Google Antigravity CLI（agy）端。按多视角独立检查 CLAUDE.md / AGENTS.md 合规性、
  bug 和逻辑安全问题，通过 issue 验证机制过滤误报，blocking/advisory 分级驱动修复与收敛判定。
  状态通过 PR 评论的 agy-cr-meta HTML metadata 持久化，
  供 PJob 调度器（zima daemon 或 webhook-server）触发 CR 审查流程。

  Use when: 用户或无头 PJob 要求对指定 PR 进行一次性批量审查或调度式审查，
  且不希望启动后台监听进程。

  触发词: "batch review pr", "review pr batch", "scheduled review pr"
---

# GitHub Code Review Batch (Antigravity / agy)

GitHub PR 批量/调度代码审查工具，**非监听模式**，面向 Google Antigravity CLI（`agy`）无头 PJob 与交互会话。

本 Skill 是 **Antigravity 单代理审查**：每次调用独立审查 PR，结论通过 `<!-- agy-cr-meta -->` HTML metadata 与 `🤖 Generated with Antigravity` 署名持久化，供增量审查、外部调度器及 `zima-pr-monitor` 读取。历史 Pi 版（`pi-cr-meta` / `Generated with pi-coding-agent`）、Claude Code 版（`cc-cr-meta` / `Generated with Claude Code`）与 Kimi 版（`kimi-cr-meta`）评论在增量解析与 trivial 预检时严格忽略——各 harness 的审查历史互不干扰。

**与监听模式的区别**：
- 每次调用都是独立短会话，执行完立即结束，不启动 background watcher
- 状态完全通过 PR 评论中的 HTML metadata 持久化，下次调用时恢复
- 适用于外部调度器交替调度 CR agent 和 fix agent 的场景
- 每次结束输出机器可读的【状态报告】与 `<zima-review>` XML 尾标，供 Zima 执行器驱动标签流转

## 触发与 PR 编号提取

> **⚠️ 触发短语是外部契约**：调度器（zima daemon 或 webhook-server）通过 skill 名 + 字面短语 `"batch review pr"` / `"review pr batch"` / `"scheduled review pr"` 调用本 skill。改动这些字面短语会破坏外部调度契约——优化 description 时务必保留这三个短语原文。

支持的调用方式：

```text
batch review pr
batch review pr #123
review pr batch 456
scheduled review pr owner/repo#101
```

PR 编号提取规则（依次尝试）：
- `#123` 格式
- 直接数字 `456`
- `owner/repo#123` 格式
- 都未提供 → 使用 `run_command` 执行 `gh pr view --json number` 获取当前分支关联的 PR
- 当前分支也无关联 PR → 直接向终端输出错误信息并结束（**禁止调用 `ask_question`**）

## 前置要求与脚本路径

1. **GitHub CLI (`gh`)** 已安装并认证：`gh --version` / `gh auth status`，需要对仓库的读取和评论权限
2. 当前工作目录在目标 Git 仓库中且有 GitHub remote（`git remote -v` 验证），且目录位于本机 `agy` 的 `trustedWorkspaces` 覆盖范围内
3. **Python 3.10+** 可用；所有确定性辅助脚本统一经本技能目录下的跨平台薄分发器调用（单一事实源位于仓库 `pi/github-code-review-batch/scripts/`，分发器自动注入 `--meta-prefix agy-cr-meta --bot-marker "Generated with Antigravity"`）：

```bash
python3 <skill-dir>/scripts/run_cr_script.py <script_name.py> [args...]
```

其中 `<skill-dir>` 为本 `SKILL.md` 所在目录的绝对路径（即 `<zima-blue-cli>/antigravity/skills/github-code-review-batch`）。若脱离仓库独立部署，可通过环境变量 `ZIMA_CR_SCRIPTS_DIR` 指定共享脚本目录。

4. **Antigravity 执行形态选择（默认单会话顺序多视角审查）**：
   - **单会话顺序形态（默认推荐）**：在同一会话内，按独立角色契约依次完成变更摘要、tool-layer 扫描、4 个审查视角（`claude-compliance-checker` 两阶段、`agents-compliance-checker`、`bug-scanner`、`logic-analyzer`）以及逐条 `issue-validator` 复核。上下文共享可避免多子代理重建上下文带来的成倍额度消耗（保护 Antigravity 5 小时/周滚动额度），同时不降低审查覆盖度。
   - **子代理派发形态（可选扩展）**：若调用方显式要求 fresh-context 视角隔离，可在 Step 4 / Step 5 / Step Δ2a 按需调用只读 `invoke_subagent`（`TypeName: "research"`），但需接受显著增加的额度消耗；不可用或失败时不得静默跳过对应视角，须在单会话内补齐检查。

## 主流程总览

执行流程是一个 11 步状态机。SKILL.md 仅给出骨架，遇到任何一步规则不清楚时，用 `read_file` 阅读对应 reference 小节。

| 步骤 | 目的 | 详细规则 |
|------|------|----------|
| Step 0 | 检测 previous `agy-cr-meta` metadata，判断首次/增量审查 | [flow.md#step-0](references/flow.md#step-0) |
| Step 0.2a | 解析 committer 对历史 issues 的回应（wontfix / resolved / clarified） | [flow.md#step-0-2a](references/flow.md#step-0-2a) |
| Step 1 | PR 资格审查（closed/draft/trivial 检查） | [flow.md#step-1](references/flow.md#step-1) |
| Step 2 | 收集 CLAUDE.md / AGENTS.md（含子目录） | [flow.md#step-2](references/flow.md#step-2) |
| Step 2.5 | 合并形态探测 | [flow.md#step-2-5](references/flow.md#step-2-5) |
| Step 3 | summarizer 生成变更摘要 | [flow.md#step-3](references/flow.md#step-3), [subagent-prompts.md#summarizer](references/subagent-prompts.md#summarizer) |
| Step 3.5 | diff 预处理（过滤测试文件 + 长度兜底） | `run_cr_script.py compress_diff.py` |
| Step 4 | 确定性 tool-layer + 4 视角审查 | [flow.md#step-4](references/flow.md#step-4), [subagent-prompts.md](references/subagent-prompts.md) |
| Step 5 | issue-validator 逐条验证去误报 | [flow.md#step-5](references/flow.md#step-5), [subagent-prompts.md#issue-validator](references/subagent-prompts.md#issue-validator) |
| Step 6 | 过滤 + 去重 + 优先级排序 + blocking 规范化 | [flow.md#step-6](references/flow.md#step-6) |
| Step 7 | 最终资格审查（防止给已关闭 PR 发评论） | [flow.md#step-7](references/flow.md#step-7) |
| Step 8 | 终端输出 Markdown 报告 | [flow.md#step-8](references/flow.md#step-8) |
| Step 9 | 构建并发布 PR Review 评论（含 `agy-cr-meta`） | `run_cr_script.py build_review_body.py` |
| Step 10 | 输出机器可读状态报告与 `<zima-review>` XML | `run_cr_script.py render_status_report.py` |

**增量审查分支**：[Step 0](references/flow.md#step-0) 检测到有新 commit 且存在上一轮 `agy-cr-meta` 时，跳过 Step 2.5 与 Step 3–5，执行增量审查流程，详见 [delta-review.md](references/delta-review.md)。

## 关键约束（why 优先）

- **只读与非交互硬约束（无头 `agy -p` 必守）**：即使 Zima 的 `agy` 模板默认带 `--mode plan`，`write_file`、`edit_file` 与 `ask_question` 仍出现在工具声明列表中。本 skill **严格禁止调用 `write_file`、`edit_file` 修改目标仓库内任何文件，也严格禁止调用 `ask_question`**；遇异常直接向终端输出错误并结束，不挂起等待人工输入
- **工具映射明确**：所有 `gh`、`git`、`rg`、`find`、`ls` 与 Python 脚本执行统一通过 `run_command`；读取规范文件（`CLAUDE.md`/`AGENTS.md`）与临时中间产物通过 `read_file`；**不依赖任何 MCP 工具**（如 `pull_request_read`、`add_issue_comment`），保持跨环境可移植
- **独占临时目录隔离并发**：中间 JSON/diff/评论正文写入单次执行独占临时目录（POSIX 下 `mktemp -d`，退出时清理），禁止写仓库目录，也禁止使用全局固定 `/tmp` 文件名
- **每轮发布新评论，不编辑旧评论**：metadata 是审查历史的事实记录，覆写会丢失中间状态——下游 fix agent 与人类 reviewer 都依赖完整的轮次链
- **Acknowledged issues 不计入 active open**：尊重 committer 决策，避免跨轮反复打扰；调度器只对未 acknowledged/wontfix、`status: open` 且 effective `blocking=true` 的 findings 调度 fix agent
- **Low 默认 advisory 与收敛阻尼（#183 / #326）**：下游 `issue_policy.py` 确定性规范化 `blocking`——显式 JSON boolean 优先；否则 `severity=low` 与规范文件元数据锚点均为 `blocking=false`；**Round 3+ 新发现的 `medium`**（全文件）以及 **Round 2+ 非运行时文件（`*.md`/`docs/`/`tests/`）新发现的 `medium`** 自动降为 `blocking=false`（仅 `critical`/`high` 默认阻塞），早期轮次未修复的 carried 阻塞项不受阻尼影响；旧 metadata 缺字段时按 severity 派生（缺失/非法 severity 按 medium）。Markdown 折叠区每组默认最多展示前 3 条 advisory（metadata 保留全量事实计数）
- **合并形态是父流程注入的变量（#253）**：`squash` / `rebase` / `merge` / `unknown` 由 [Step 2.5](references/flow.md#step-2-5) 的 `merge_strategy.py` 每完整轮探测一次并注入规范检查与验证环节；审查角色**不得自行**运行 `git log` / `gh pr view --json commits` 反推落地形态，元数据类 finding 一律 `severity: low`、不派生 blocking

## 输出契约

每次执行（除 [Step 7](references/flow.md#step-7) 提前终止外）必须产出三个产物；[Step 1](references/flow.md#step-1) 的 trivial 快速路径豁免终端 review 报告和 PR 评论，但必须原样输出终端状态报告（产物 3）：

1. **终端 Markdown review 报告**（[Step 8](references/flow.md#step-8)）
2. **PR 评论**（[Step 9](references/flow.md#step-9)）：由 `run_cr_script.py build_review_body.py` 生成，包含 `<!-- agy-cr-meta ... -->` 机器可读 header、人类可读 Round-N 部分以及 `🤖 Generated with Antigravity` 署名。metadata 保留所有 findings 与事实计数 `total_issues` / `new_count`，并含 `blocking_open_count` / `blocking_new_count` / `advisory_open_count` / `advisory_new_count`；每个 finding 都有规范化后的 boolean `blocking`。Part B 正常列出 blocking findings，并把 advisory findings 完整放在折叠的 `Advisory / non-blocking findings` 小节。完整样例见 [output-examples.md](references/output-examples.md)
3. **终端状态报告**（[Step 10](references/flow.md#step-10)）：由 `run_cr_script.py render_status_report.py` 生成，`Total/New` 保持全量事实计数，并含 blocking/advisory 计数；三态名称和 `Status:` 行契约不变：
   - `NEEDS_FIX` — 仍有 open blocking findings 需要修复
   - `PASS` — 无 open blocking findings（可能仍有 advisory 或 acknowledged findings）
   - `NO_NEW_COMMITS` — Step 0 检测到无新 commit，本轮跳过
   - 新 payload 的 Status、`Verdict:` 与 XML verdict 均由 blocking open count 驱动；完全缺少 blocking 字段的旧 caller 回退到原 `open_count` / `new_count` 语义
   - 状态报告含 blocking `Critical issues:` 计数与派生的 `Verdict:`（SKIP / BLOCK_MERGE / READY_TO_MERGE / MERGE_WITH_CAUTION），均追加在 `Status:` 行之后，不影响 grep
   - 分隔线之后追加 `<zima-review><verdict>...</verdict><summary>...</summary></zima-review>` XML trailer：zima executor 靠它驱动 postExec 标签流转，`agy` 型 agent 退出码不反映 verdict，CR PJob 必需

PJob 调度器（zima daemon 或 webhook-server）通过 grep `Status: <state>` 与解析 `<zima-review>` 决策下一步动作；fix agent 只消费 open blocking findings。

## 审查角色概览

| 角色 | 职责 | 执行方式（默认单会话） |
|------|------|----------------------|
| summarizer | 摘要 PR 变更意图（≤300 字） | Step 3 顺序执行 |
| claude-compliance-checker | 检查 CLAUDE.md 合规（单角色两阶段：显式规则 → 隐含约定/反模式） | Step 4 视角 1 |
| agents-compliance-checker | 检查 AGENTS.md 合规 | Step 4 视角 2 |
| bug-scanner | 扫描 bug（导入/引用由 tool-layer 覆盖） | Step 4 视角 3 |
| logic-analyzer | 逻辑/安全分析、资源泄漏、竞态 | Step 4 视角 4 |
| issue-validator | 逐条验证候选 issue 是否值得保留 | Step 5 逐条复核 |
| delta-reviewer | 增量审查（替代上述 Step 3–5） | 仅增量模式 |

> 此外，Step 4 先运行脚本 `run_cr_script.py run_tool_layer.py`（`ruff`/`mypy`/`tsc`/`eslint`，确定性、零误报、缺失降级），产出 `lint`/`typecheck` 类 issue 与上述结果合并。

每个角色的输入契约、输出 schema 与审查模板见 [subagent-prompts.md](references/subagent-prompts.md)。

## 边界情况与故障排除

完整边界情况表 + 故障排除 + 常见误报类型见 [edge-cases.md](references/edge-cases.md)。

几条最容易遇到的：
- 无新 commit 时：Step 0 直接输出状态报告 `NO_NEW_COMMITS` 退出
- Metadata 完全无法解析：**报错并停止**，不静默 fallback 到 Round-1（避免破坏调度器状态机）
- 审查中途 PR 被关闭：Step 7 拦截，不发布评论
- 所有 issues 都被 committer acknowledged：状态报告输出 `PASS`
- 共享脚本目录缺失：`run_cr_script.py` 打印 `run_cr_script:` 错误提示并 exit 2 快速失败

## 常用 gh 命令

```bash
gh pr view --json number                                        # 当前分支关联 PR
gh pr view <PR>                                                 # PR 详情
gh pr view <PR> --json comments                                 # 结构化评论（用于 Step 0.2a）
gh pr view <PR> --json reviews                                  # review 评论（喂给 parse_metadata.py）
gh pr view <PR> --json state                                    # PR 状态（Step 7 二次检查）
gh pr view <PR> --json headRefOid --jq '.headRefOid'            # head SHA（40 字符）
gh pr view <PR> --json headRepositoryOwner,headRepository       # 仓库信息（构建链接）
gh pr diff <PR>                                                 # 完整 diff
gh pr diff <PR> --name-only                                     # 变更文件列表（Step 2）
gh pr review <PR> --comment --body-file "$TMP_DIR/review-body.md"  # 发布 review 评论
```

## 限制说明

1. 仅支持 GitHub 仓库（不支持 GitLab、Bitbucket）
2. 依赖 `gh` CLI 与 Python 3.10+
3. 大 PR 审查可能不够全面：diff 经 `compress_diff.py` 按职责使用 20K（规范 checker）/12K（bug/logic scanner）预算，超长会截断尾部，并通过状态报告的 `Diff truncated` / `Coverage` 行显式提示（不再静默）
4. 不能替代完整的测试套件和人工代码审查
5. 非代码文件变更（图片、二进制）无法有效审查
6. 静态分析为主；tool-layer 会运行仓库自带的 linter/typecheck（确定性、零误报、缺失降级），但仍不运行完整测试套件/build
7. 非监听模式：多轮修复依赖外部调度器交替调度 CR agent 和 fix agent
