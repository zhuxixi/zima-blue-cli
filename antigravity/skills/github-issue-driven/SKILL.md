---
name: github-issue-driven
description: Use in Antigravity when starting work on a GitHub issue — scanning or claiming an open issue, designing a spec, implementing in an isolated git worktree, monitoring PR/CR to merge, and finalizing the session into JFox KB.
---

# GitHub Issue Driven (Antigravity 轻量闭环)

面向 Google Antigravity 的 GitHub issue 研发闭环：选题认领 → 调研留痕 → 设计与确认 → worktree 隔离实现 → 审查合并 → 会话收尾沉淀。

本流程充分利用 Antigravity 原生能力（Artifact 评审面板、`update_steps`、`ask_question`、`invoke_subagent`、`run_workflow`、后台命令自动唤醒），**不强依赖 `superpowers`、`plannotator`、`codemode` 或跨厂商多轮 `spec-cross-review`**；同时与 Pi / Claude Code 共用 `~/.github-issue-driven/` 留档目录、授权档位与 JFox 知识库。

## 何时使用

- 会话开始要找任务做（扫描仓库 open issues）
- 认领了一个 GitHub issue，需要按规范从调研走到 PR 合并与知识沉淀
- 需要把本次 issue 研发过程完整留痕（issue 评论 + 本地留档 + JFox 知识库）

## 6 步轻量闭环

### 步 1：选题与认领

- 扫描 open issue：`gh issue list --repo <owner>/<repo> --state open --json number,title,labels,body`
- 认领目标 issue：`gh issue edit <N> --repo <owner>/<repo> --add-assignee @me`（必要时评论说明开始处理）

### 步 2：调研留痕 → 调用 `issue-research`

- 从三个源挖依据：**JFox 知识库**（`jfox search "<关键词>" --type permanent --json`）、**项目 git 历史**（`git log`）、**过往 issue / PR 评论**（`gh issue view` / `gh pr view`）。
- 临时调研产物放跨宿主留档目录 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/research/<主题>.md`，**绝不放项目目录**。
- 每轮调研的关键结论评论回 GitHub issue，留存决策轨迹。

### 步 3：设计与确认（统一模板 + 原生 Artifact）

1. **需求对齐（按需）**：若需求歧义多或方案取舍大，先与用户当面澄清（可建议用户用 `/grill-me` 访谈对齐，或用 `/plan` 规划）。
2. **按统一模板起草 Spec**：
   - 必须读取并遵循 [references/spec-template.md](references/spec-template.md) 的 6 节骨架、写作风格约束（`clear-reports` 段落写作法）与反注水红线；
   - 必须包含「**验收方式分层矩阵**」（区分 `自动化验证` `A1..An` 与 `用户实测` `U1..Un`）以及自动化验证项的「**可测性拆分设计**」（纯函数优先、副作用隔离、明确测试边界）；
   - 将 Spec 草稿同步落盘到 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/spec.md`（跨宿主留档，**不进 `main`**）。
3. **可选单轮只读核查（默认跳过）**：
   - 清晰的中小 issue 直接跳过此项；
   - **仅当**涉及跨模块契约变更、核心状态机、高风险重构或用户显式要求复核时，派发 **1 次**只读 `research` subagent（全新上下文，不继承主会话记忆），对照磁盘真实代码核查：① 引用的文件/路径/命令是否真实存在；② 是否与现有测试或契约冲突；③ 验收矩阵是否遗漏失败分支；④ 是否符合 [references/spec-template.md](references/spec-template.md) 且无含糊跳步。单轮收口吸收意见，不做多轮自动循环。
4. **设计闸门（按授权档位决定是否停点）**：
   - `stepwise` / `design-only` 档：将最终 Spec 写成 Antigravity 原生 **Artifact**（`write_file` 设置 `ArtifactMetadata: {UserFacing: true, RequestFeedback: true, ...}`），在对话中只点出关键决策与待确认项，**暂停等待用户点击 Proceed 或给出修改意见**；
   - `auto` 档：不停顿，输出 `[auth] gate=auto · 依据 <授权文件绝对路径>` 后直接进入步 4。

### 步 4：worktree 隔离实现（禁碰 `main`）

- **建 worktree（强制）**：在写任何仓库代码之前，创建独立工作树与分支：
  ```bash
  WT="<repo>/.worktrees/issue-<N>-<shortslug>"
  git -C "<repo>" worktree add "$WT" -b "issue-<N>-<shortslug>" main
  ```
  - **命名规范**：`issue-<N>-<shortslug>`，小写 kebab-case（只留字母数字与 `-`），总长 ≤64 字符，无 `feat/`/`fix/` 前缀、无 `/`。
  - **禁止**在主 checkout 上直接 `git checkout -b` / `git switch -c` 切分支。
  - **ignore 自检**：确认 `.worktrees/` 已在目标仓库的 `.gitignore` 或 `.git/info/exclude` 中，避免主 checkout 误把 worktree 当子仓库暂存。
- **在 `$WT` 内作业**：所有 `read_file` / `edit_file` / `write_file` 均使用 `$WT` 绝对路径，所有 git 操作使用 `git -C "$WT"`，确保主仓库 `main` 始终干净。
- **推进方式**：
  - 使用 `update_steps` 清单稳步推进实现与单元测试，严格保持 Spec 定义的可测性拆分边界；
  - 仅在改动跨多个独立模块或需批量并行时，按需用 `invoke_subagent`（Prompt 内必须写死 `$WT` 绝对路径与 `git -C "$WT"` 约束）或 `run_workflow` 拆解。
- 按文件精准 `git -C "$WT" add <file>`，**禁止 `git add -A`**。

### 步 5：审查、PR 与合并

1. **验收逐项对账**：对照 Spec 验收矩阵逐项核验。自动化项记录实际执行的命令与结果；用户实测项如实执行或标为 `pending`，**不得用单测通过冒充未执行的用户实测**。
2. **本地快速 CR（按需）**：改动较大或涉及复杂逻辑时，可在 push 前派发 1 次只读 subagent 审阅 `git -C "$WT" diff main`，修复阻塞问题。
3. **Push 与开 PR（按授权档位判定）**：
   - `stepwise` 档：暂停汇报改动摘要与测试结果，等用户明确许可后再 push 与 `gh pr create`；
   - `design-only` / `auto` 档：直接 push 并开 PR，汇报首行标注 `[auth] gate=<档位> · 依据 <授权文件绝对路径>`。
4. **PR 审查、自动修复到 LGTM 与等待（默认行为，与授权档位解耦）**：
   - **默认自动修复到 LGTM**：PR 一旦创建并进入 CR / CI 阶段，**无论是否存在 `authorization.md` 或授权档位为 `stepwise` / `design-only` / `auto`**，遇到 `effective blocking=true` 的 open finding 或 CI 失败时，均默认自动循环执行「在 `$WT` 修复并验证 → 按文件精准 `git -C "$WT" add` / `commit` / 非强推 `push` 到当前 PR 分支 → 重打 `zima:needs-review` → 等待下轮审查」，直至达成 **LGTM**（所有活跃 CR 流 `blocking_new_count == 0` 且无 carried actionable open blocking finding，同时 `gh pr checks` 全绿），**不再每轮暂停请示 commit / push / 重打标签**。
   - **PR 分支默认闭环适用声明**：PR 处于 CR 修复阶段时，在当前 PR 隔离 worktree 分支上执行的修复提交、非强推推送与重打 `zima:needs-review` 标签属于该阶段默认已启用的自动闭环范围；仍严禁触碰 `main` 分支、严禁 `force push`，且最终 `gh pr merge` 合并前永远停下等待用户明确许可。
   - **执行循环与修复纪律**：若目标仓库启用了 Zima CR webhook，打标签 `gh pr edit <N> --add-label zima:needs-review`，调用 `zima-pr-monitor`（在 Antigravity 下用后台 `run_command` + `NotificationTimeoutSeconds` 等待系统异步唤醒，收敛且 CI 全绿后进入合并前确认）；进入修复循环时遵守**只修 `effective blocking=true`、默认不顺手批量修改 `advisory`** 的纪律（防打地鼠循环，#326）；若仓库未挂 Zima bot，则等待 CI 全绿（`gh pr checks`）与人工审阅，CI 失败同样默认自动修至绿灯。
   - **提前熔断条件（命中任一条立即暂停并向用户汇报）**：① 修复需推翻已批准 Spec 设计决策或超出当前 issue 范围；② 对 `blocking` finding 需回复存在设计争议的 `wontfix` 或连续多轮同一阻塞项无法收敛；③ 无法通过非强推更新 PR 分支（需 `force push` / rebase）、外部 CI 环境故障或触发 `zima-pr-monitor` 的 stuck 守卫（连续 3 轮 / 45–60min 无进展）；④ 用户明确喊停（如「停下等我」「每轮修复先问我」）。
5. **合并与清理（合并前永远需要用户明确许可）**：
   - 任何授权档位的上限均为「可合并判定」，执行 `gh pr merge <N> --squash --delete-branch` 前必须获得用户明确同意；
   - 合并完成后执行 post-merge 清理：
     ```bash
     git -C "<repo>" worktree remove "$WT"
     git -C "<repo>" worktree prune
     git -C "<repo>" branch -D "issue-<N>-<shortslug>"
     git -C "<repo>" push origin --delete "issue-<N>-<shortslug>" || true
     git -C "<repo>" checkout main && git -C "<repo>" pull
     ```
   - 留档目录 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/` 跨宿主保留，**不清理**。

### 步 6：Session Finalize → 调用 `session-finalize`

- 任务收尾或长会话结束前，调用 `session-finalize`：
  - 通过 `session_journey.py` 解析当前 Antigravity 会话的 `transcript.jsonl` 回放旅程；
  - 默认置信度驱动判定主线：用户显式触发收尾且客观证据干净时高置信度直通不弹窗；由上游流程自动衔接（非用户主动触发）、存在未完信号或显式全手动模式时，fail-closed 用 `ask_question` 确认主线是否结束；
  - 依次执行 `jfox-session-to-permanent`（沉淀当前现状、ADR 与踩坑）和 `jfox-session-summary`（记录行为历史，带 `--agent antigravity` 与 `--session-path` 保障幂等防重）。

---

## 授权与档位（步 3 / 步 5.3 的许可闸门）

与 Pi / Claude Code 共用同一份授权落盘契约，可跨会话与跨宿主查证：

| 档位 | 标识 | 步 3 设计 gate | 步 5.3 首次 push/开 PR gate | 上限 |
| :--- | :--- | :--- | :--- | :--- |
| 逐步确认（默认） | `stepwise` | ⏸ 停 | 🚪 停 | 设计与首次开 PR 需许可（PR 开启后 CR 修复到 LGTM 默认自动） |
| 设计后停一次 | `design-only` | ⏸ 停 | 自动 | 到「可合并判定」（合并前仍停） |
| 全自动 | `auto` | 不停 | 自动 | 到「可合并判定」（合并前仍停） |

- **与 PR CR 自动修复到 LGTM 解耦**：上述三档仅控制「步 3 设计 gate」与「步 5.3 首次 push/开 PR gate」；PR 开启进入步 5.4 CR 阶段后的阻塞项自动修复、提交、非强推推送与重打 `zima:needs-review` 直到 LGTM 为默认行为，不依赖 `authorization.md`，不受 `stepwise` 档阻断；最终合并（`gh pr merge`）仍永远需要用户明确许可。
- **落盘路径**：`~/.github-issue-driven/<owner>/<repo>/issue-<N>/authorization.md`（若设了 `GITHUB_ISSUE_DRIVEN_HOME` 则用其替代 `~/.github-issue-driven`）。
- **固定键名**：`Gate:` / `Granted-by-user-quote:` / `Granted-at:` / `Session: antigravity/<conversation-id>` / `Scope:` / `Merge: requires-explicit-user-approval`。
- **安全兜底（fail-closed）**：文件不存在、不可读、档位非法或 issue 号不匹配时，一律按 `stepwise` 处理。
- **单点许可不升档**：用户对单次动作的批准（例如点击 Artifact 的 Proceed）仅当次有效，不得把 `Gate:` 扩写为更宽的档位；需要留痕时只追加 `Scope:` 审计行。

---

## 关键纪律

- **留档目录解析**：优先 `$GITHUB_ISSUE_DRIVEN_HOME`，否则 `~/.github-issue-driven/`；同一 issue 产物禁止分写两处。
- **`main` 永远干净**：所有仓库代码与测试修改从步 4 起都在 `.worktrees/issue-<N>-<shortslug>` 中进行。
- **跨宿主协作不冲突**：调研笔记、Spec 草稿、授权记录与 JFox 知识库均为跨宿主共享资产，在 Antigravity、Pi 与 Claude Code 之间无缝互读。
- **验收诚实**：单测通过不能替代用户实测；未执行的实测项必须如实标为 `pending`。
