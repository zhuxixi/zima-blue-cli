---
name: github-issue-driven
description: Use when starting work on a GitHub issue — scanning or claiming an open issue, or when the path from issue to merged PR isn't clear. Use BEFORE diving into implementation of an issue.
---

# GitHub Issue Driven

处理 GitHub issue 的标准研发闭环：issue → 调研 → 设计 → 实现 → CR → 合并。JFox 知识库是调研中枢，superpowers 处理设计与实现，Zima 单 Bot CR 把关合并（cc/pi 版共存，按 review meta 前缀区分；kimi 已移除，见 [[Zima CR 体系单 bot 化]]）。

## When to use
- 会话开始要找事做（扫 open issue）
- 认领了一个 issue，要从头走到合并
- 不确定某个 issue 该走什么流程

## 10 步流程（每步指向对应 skill / 命令）

1. **扫 issue**：`gh issue list --repo <owner>/<repo> --state open --json number,title,labels,body`
2. **认领**：`gh issue edit <N> --add-assignee @me`（评论说明开始处理）
3. **纯调研** → **REQUIRED SUB-SKILL: Use issue-research**（JFox KB + git + 过往 issue/PR；多轮，每轮一主题，结论评论到 issue；调研文件放 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/research/`）
4. **路由**：bug → `systematic-debugging`；新需求/功能 → `brainstorming`（均为 superpowers 包技能）。产 **spec / 根因报告**，draft 在 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/spec.md`（和 research 一样**不进 main**）。
   **REQUIRED SUB-SKILL: Use spec-cross-review**——spec / 根因报告草稿完成后先执行交叉复核，
   **收敛后按授权档位决定是否 ⏸——未授权时与现行一致：收敛后才 ⏸ 暂停等待用户确认设计；已授权 `auto` 则直接进入步 5（见「授权与档位」节，含优先级条款）。** 交接方式：
   - 草稿头部必须写 `Drafted: <provider>/<model> (selected) · <provider>/<model> (physical) @ <ISO8601>`；
     每次修订追加同格式的 `Revised:` 行。
   - 草稿落盘后**自动进入**交叉复核循环：preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed，
     然后派发 fresh-context 的 spec-reviewer subagent 逐轮复核，起草者（主 session）逐条修订，
     **收敛（无真缺口）或到达轮次上限（默认 4）**为止；全程无需手动切换模型、无需手动触发。
   - 复核留痕在 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/research/`（父统一写入），
     轮次结论评论回 issue；收敛后按档位进入本步的 ⏸（`auto` 档直接进入步 5）。
   - **设计评审（收敛后 · `stepwise` / `design-only` 档）**：收敛行之后、进入 ⏸ 之前，调用 `plannotator` 工具
     `action: "annotate"`（`gate: true`，target 为 spec 绝对路径）打开 spec 草稿，让用户在浏览器逐段批注 / 直接改 / 批准；
     `auto` 档不打开、不提示。先打印进度行再调用——工具 `terminate: true`，调用后 turn 即结束。反馈 / 批准 / 降级的处置见
     「设计评审（Plannotator）」节。
   - **验收方式分层（必答）**：对本次改动的每个功能点建立验收矩阵，标记为 `自动化验证` 或 `用户实测`，并为每项分配稳定 ID（如 `A1`、`U1`）。自动化验证必须注明具体层级（`unit`、`integration`、`static`、`build`、`automated E2E` 等）、验证命令和通过标准；用户实测必须注明操作步骤、观察结果和通过标准。
   - **可测性拆分设计（必答，自动化验证类功能点）**：spec 对每个可自动化验证的功能点必须给出可测性拆分设计——拆成哪些独立的方法/函数（纯函数优先、副作用隔离）、每个怎么测，并写明由此形成的测试边界。这是设计约束，不是可选建议。
   - 自动化验证优先选择足以证明行为的最低成本层级：能用 `unit` 验证的不要升级为 `integration`；必须跨组件时使用 `integration`；类型、格式或依赖约束使用 `static`/`build`；能稳定脚本化的完整流程使用 `automated E2E`。`用户实测` 不是自动化验证暂时没写出来时的兜底分类。
   - 若某项无法或不适合自动化，spec 必须说明原因，并写出实测步骤、观察结果、通过标准和可执行时机。

   spec 中可使用以下矩阵结构（不要求每个 issue 同时包含两类条目）：

   | ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
   |----|--------|----------|----------|----------|
   | A1 | 配置解析行为 | 自动化验证（unit） | `uv run pytest ...` | 相关测试通过 |
   | A2 | CLI 跨组件行为 | 自动化验证（integration） | `uv run pytest ...` | 命令返回码和输出符合预期 |
   | U1 | 真实外部服务交互 | 用户实测 | 按步骤执行并观察结果 | 外部服务产生预期效果 |
5. **进 worktree（spec 批准后 · 强制）**：写代码前的隔离关卡——两种执行模型，**默认 B，需要机制强制隔离时选 A**：
   - **模型 B（默认 · 同 session 绝对路径作业）**：`git_worktree` `action: "add"`（或 `git worktree add <repo>/.pi/worktrees/issue-<N>-<shortslug> -b issue-<N>-<shortslug>`）建 worktree，**当前 session 不切目录**，后续所有 read/edit/bash 用 worktree 绝对路径作业。**取舍**：流程状态全程可控、无上下文损失；但"在 worktree 里作业"靠纪律，无机制强制。**安全约定**：worktree 根路径记作 `WT=<repo>/.pi/worktrees/issue-<N>-<shortslug>`，所有编辑路径以 `$WT` 开头，git 操作用 `git -C $WT`——把"靠纪律"变成"一个变量可查"。
   - **模型 A（开新 session）**：调原生 `git_worktree` 工具 `action: "open"`，`path: "./.pi/worktrees/issue-<N>-<shortslug>"`，`branch: "issue-<N>-<shortslug>"` → 工具在 `<repo>/.pi/worktrees/` 创建 worktree，并**开一个新 Pi session**（cwd 落在 worktree 内）继续后续步骤。**取舍**：机制强制（session cwd 就在 worktree），但流程状态（spec gate、ledger、SDD 进度）跨 session 传递靠文档，新 session 需先读 spec/plan 再继续。**需要机制强制隔离时选 A。**
   - pi 的 session cwd 固定，不能用切目录的方式进 worktree——模型 B 下**禁止** `cd` 进 worktree 后误以为 session 已切换。
   - **把 spec 落进 worktree 的 `docs/superpowers/specs/<YYYY-MM-DD>-<slug>-design.md`，作为首个 commit。**（spec draft 在 `~/.github-issue-driven/`，main 从无该文件 → 零搬运。）
   - **命名**：`issue-<N>-<shortslug>`，shortslug 取 issue 标题转小写 kebab-case（只留字母数字与 `-`）；**总长 ≤64 字符**；**无 `feat/`/`fix/` 前缀、无 `/`**。例：issue #309「gem-synth dedup incremental merge」→ `issue-309-gem-synth-dedup-incremental-merge`。
   - **🚫 禁止** `git checkout -b` / `git switch -c` / `git branch <name>`（只是在当前 checkout 切分支，不是 worktree）。
   - **自检**：模型 A 下 `pwd` 在 `<repo>/.pi/worktrees/` 下（或 `git rev-parse --git-dir` 指向 linked worktree）；模型 B 下确认所有编辑路径以 `$WT` 开头。**ignore 自检**：确认目标仓已 ignore worktree 容器目录（`.gitignore` 含 `.pi/worktrees/`，或写入 `.git/info/exclude`）——否则主 checkout 手滑 `git add -A` 会把 worktree 当 embedded repo 吸入暂存区。
6. **写计划** → **REQUIRED SUB-SKILL: Use writing-plans**（**在 worktree 内**）→ `docs/superpowers/plans/<YYYY-MM-DD>-<slug>.md`。
   - plan 的每个实现 task 必须引用一个或多个 spec 验收 ID；自动化验收项必须落到具体测试、检查或构建命令，用户实测项必须落到实测步骤，或单独建立 post-implementation manual verification task。
   - 不允许出现没有验收归属的实现 task，也不允许出现 spec 验收矩阵中没有对应 plan task 的验收项；不强制使用某一种表格格式，但必须能按验收 ID 双向追溯。
7. **实现** → **REQUIRED SUB-SKILL: Use subagent-driven-development**（worktree 内，**禁碰 main**）。**🚪 Gate：Step 6 的 plan 文档必须存在才能开始实现——spec 不算 plan。** 派 implementer/reviewer 时**显式传 `cwd: <worktree 绝对路径>`**（subagent 工具原生参数，机制强制），并在 task 里保留 `Work from: <worktree 绝对路径>` 作双保险——别让 subagent 回主仓库作业。
   - **硬约束**：spec 里定义的可测性拆分设计（独立方法/函数、纯函数优先、副作用隔离、测试边界）是实现阶段的硬约束；plan 的每个 task 必须保留这些测试边界，实现不得把已拆分的纯函数/副作用隔离逻辑重新耦合回去。
8. **本地快速 CR** → `requesting-code-review`（superpowers）或 pi 原生 `workflow` 工具的 `code-review` 模式（agent 按问题复杂度自选深度；**必做**，深度自定）
9. **PR + Zima 单 Bot CR + 前台阻塞等待** → **REQUIRED SUB-SKILL: Use zima-pr-monitor**（**🚪 首次 push/开 PR 前按授权档位判定（见「授权与档位」节；未授权 = 暂停等许可，用户 AGENTS.md 硬规则不变）**；开 PR、打 `zima:needs-review`、**同 turn 立即前台阻塞等待 CR job 完成（禁止结束 turn，helper 见 zima-pr-monitor）**、解析 review meta（`cc-cr-meta` / `pi-cr-meta` 前缀区分；`kimi-cr-meta` 忽略）、worktree 修、重打标签、收敛判定、合并）。**PR 开启后默认自动修复到 LGTM（与授权档位解耦）**：一旦 PR 已创建并进入 CR 阶段，无论是否存在 `authorization.md` 或当前档位为 `stepwise` / `design-only` / `auto`，遇到 `effective blocking=true` 的 open finding 或 CI 失败均默认在隔离 worktree 分支自动循环执行「修复并验证 → 精准 `add`/`commit` → 非强推 `push` → 重打 `zima:needs-review` → 前台等待下轮」直到 LGTM（CR 收敛 + CI 全绿），不再每轮暂停请示 commit/push；仍严禁触碰 `main`、严禁 `force push`，若遇推翻 Spec / 争议 `wontfix` / 需强推或 stuck 守卫 / 用户喊停则立即熔断暂停。**修复纪律（#326）**：进入修复循环默认**只修 `effective blocking=true` 的 open finding，不顺手批量修改 `advisory`**，避免 diff 膨胀触发多轮打地鼠（详见 `zima-pr-monitor`）。**zima 缺席降级**：个人 fork / 无 bot 仓库（无 zima CR 环境）时，降级为人工 CR 或 pi 原生 `workflow` 工具 `code-review` 模式，并在 issue 评论说明降级原因。

   **验收逐项对账**：本地 CR 和合并前检查必须按 spec 验收矩阵逐项核对。自动化项记录实际执行的命令及结果；用户实测项按清单实际执行并记录观察结果。单测或其他自动化命令通过，不能替代尚未执行的用户实测；用户实测暂时无法执行时标记为 `pending`，不能宣称全部验收完成。自动化验证失败必须修复或明确记录阻塞原因，用户实测失败或 `pending` 状态必须在最终报告中如实呈现。

10. **post-merge**：结束 worktree session（回主仓库 session）→ `git_worktree` `action: "remove"`（或 `git worktree remove <repo>/.pi/worktrees/issue-<N>-<shortslug>`）→ `git worktree prune` → 删本地分支 `git branch -D issue-<N>-<shortslug>`（`git worktree remove` 只删目录不删分支，需单独删）→ 删远端分支 `git push origin --delete issue-<N>-<shortslug> || true`（PR merge 时 GitHub 可能已自动删远端分支，`|| true` 容错）→ `git checkout main && git pull`。调研目录 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/` 设计为跨 harness 留档，**不清理**（release / 部署 / 配置 = 人工，不在自动化环内）

## 为什么高度可自动化
调研（步 3）做细 + JFox KB permanent 笔记够厚 → 步 4 brainstorming/system-debugging 基本已有答案（少澄清）→ 步 6-10 近乎自动。**瓶颈是调研质量 + KB 厚度，不是流程本身**——平时往 JFox 沉淀 permanent note = 给未来自动化攒燃料。

## 授权与档位（步 4 / 步 9 的许可闸门）

用户在会话里给出**一次**明确授权，流程就按档位放行；授权落盘后可跨 session / 跨 harness 查证。

| 档位 | 标识 | step 4 设计 gate | step 9 push/开 PR gate | 覆盖动作 | 上限 |
|---|---|---|---|---|---|
| 逐步确认（默认） | `stepwise` | ⏸ 停 | 🚪 停 | 无（设计与首次开 PR 需许可；PR 开启后的 CR 修复到 LGTM 默认自动） | 与现状一致（含合并步骤不变） |
| 设计后停一次 | `design-only` | ⏸ 停 | 自动 | 首次 push、开 PR、首轮打 `zima:needs-review` | 到「可合并判定」（合并前停） |
| 全自动 | `auto` | 不停 | 自动 | 同上 | 到「可合并判定」（合并前停） |

- `stepwise` 是默认值，也是**任何异常情况的兜底值**：授权文件缺失、档位值非法、文件不可读 → 一律按 `stepwise`（fail-closed）。
- 两档自动档的差别只在步 4 是否暂停；步 9 之后的行为完全一致。
- **PR 开启后的 CR 自动修复到 LGTM 与授权档位解耦（默认行为）**：上述三档仅控制步 4 设计 gate 与步 9 **首次** push/开 PR gate；PR 一旦创建并进入 CR 阶段，当前 PR 隔离 worktree 分支上的阻塞项修复、精准 `add`/`commit`、非强推 `push` 与重打 `zima:needs-review` 直到 LGTM 属于默认已启用闭环，不受 `authorization.md` 缺失或 `stepwise` 档阻断（仍禁碰 `main`、禁 `force push`，且命中推翻 Spec / 争议 `wontfix` / stuck / 用户喊停时立即熔断暂停）。

### 授权记录

路径（与 research/spec 同目录纪律，跨 harness 共读，不清理）：

```
~/.github-issue-driven/<owner>/<repo>/issue-<N>/authorization.md
```

字段（固定键名，便于 grep 与契约测试）：

```
# Authorization — issue <N>
Gate: auto
Granted-by-user-quote: "全自动跑完，不用问我"
Granted-at: 2026-10-16T08:40:00+08:00
Session: pi/<session-id>
Scope: spec-gate, push, pr-create, label-trigger, fix-loop-push
Merge: requires-explicit-user-approval
```

生命周期规则：

1. **文件不存在 = 未授权** = `stepwise`。
2. 用户中途改口径（例：「停下等我」）→ 覆写 `Gate:` 行并追加 `Amended-at:` + 原话，不删除文件。
3. 档位值不在 `{stepwise, design-only, auto}` 内 → 视为 `stepwise`，并在报告中提示档位非法。
4. 读取时校验路径中的 `<owner>/<repo>/issue-<N>`；**issue 号与当前 issue 不一致**时视为未授权（不跨 issue 复用）。
5. `Scope:` 是**审计字段**：只记录已发生的动作，**判定逻辑不消费它**——放行与否只看 `Gate:`。
6. 该文件随 issue 目录留档，流程结束后不清理。

### gate 判定（步 4 / 步 9 共用）

1. 读本 issue 的 `authorization.md`（按上节规则 1/3/4 归一化档位）。
2. 本步骤被该档位覆盖 → **不停**，直接执行；报告（含每条 issue 评论）首行标注依据：`[auth] gate=<档位> · 依据 <授权文件绝对路径>`。
3. 未被覆盖 → 按现行方式**暂停等许可**。
4. **单点许可不升档**：用户对**单次动作**的许可（如步 4 的「设计可以，继续」或 Plannotator 的 Approve）只在当次 turn 生效——**不写、不改 `Gate:` 档位**（文件不存在时可创建，但 `Gate:` 只写 `stepwise`），需要留痕时只追加一行 `Scope: <动作> @ <ISO8601>`，且**判定逻辑不消费该行**：下一个 gate 照常发问。禁止把单点许可记成更宽的档位（那会把用户从未许可的动作变成常设授权）。
5. **整档授权才写档位**：只有用户明确选定档位（如「全自动跑完 #N」「设计后停一次」）时才新建或覆写 `Gate:`；此后各 gate 按该档自动放行，不再逐次发问。

### 授权从哪来

- 起手已说明（如「全自动跑完 #N」）→ 直接落盘对应档位，不再发问。
- 否则在第一次 gate 触发时按**散文**风格问一次：「本次流程的授权档位？逐步确认（默认）/ 设计后停一次 / 全自动（合并前仍停）」。用户选定后落盘对应档位（含 `stepwise` 这一档），后续不再问。
- **不默认弹结构化 `question`** 工具（项目确认风格为散文；非交互 session 下 `question` 返回 error）。

### 失败处理

| 情形 | 行为 |
|---|---|
| 授权目录不存在 / 不可写 | 尝试 `mkdir -p`；仍失败则**停下报告**，不得以「我记得被授权了」继续 |
| 档位值非法 / 文件不可读 | 视为 `stepwise`（fail-closed） |
| **非交互宿主**（PJob 等） | 无用户在场时必须预先落盘授权文件，否则按 `stepwise` 暂停——非交互下不做隐式授权 |

### 与 spec-cross-review 收敛提示的关系（判定优先级）

**档位判定以本节为唯一权威**；`pi/spec-cross-review/SKILL.md` 内的 ⏸ / 「待用户确认设计」表述一律视为**进度提示**，不构成独立暂停指令。覆盖范围：spec-cross-review/SKILL.md 的**导语段**（自述停点）、`## 每轮编排`（进度行与 pinned 收敛行，后者不改写）、`## 收敛与轮次上限`、新增的 `## 撞车改选` 小节，外加 `references/edge-cases.md` 的「**显式触发落在**已收敛 / 已批准状态」行。`auto` 档照常输出收敛行，随后不停顿、直接进入步 5，并输出 `[auth] gate=auto · 依据 <路径>`。

## 设计评审（Plannotator）

步 4 收敛后 ⏸ 处的评审方式：`stepwise` / `design-only` 档用 Plannotator（本地浏览器评审面板，
`npm:@plannotator/pi-extension`）打开 spec 草稿，用户逐段批注、直接改 markdown 或点 Approve，决定以消息
回到会话；`auto` 档不打开、不提示（该档没有人审设计文档的环节）。评审对象是
`~/.github-issue-driven/<owner>/<repo>/issue-<N>/spec.md`——批准后步 5 复制进 worktree 的就是这一版。

### 前置（任一不满足 → 降级）
- 扩展已装且 `plannotator` 工具在本 session 的工具列表里——Pi 宿主默认关闭该工具，需
  `~/.plannotator/config.json` 的 `"agentTool": true` 或环境变量 `PLANNOTATOR_AGENT_TOOL=1`；
- 交互式 session（print / JSON 模式下工具在 session 启动时即被移出工具列表，不可调用）。

### 序列
1. 先看档位：`auto` → 本节不执行，`[auth] gate=auto · 依据 <路径>` 直接入步 5；`stepwise` / `design-only` → 继续；
   档位未知（`authorization.md` 不存在）→ 先按「授权从哪来」用散文问一次档位并**结束 turn 等答案**（纯文本，
   本 turn 不调用工具），答案落盘后按前两条分支。
2. 调用之前先打印进度行（调用后 turn 立即结束，之后再输出会被截断）：

   [spec-review] 打开 Plannotator：<spec 绝对路径>

3. 调用 `plannotator`：`action: "annotate"`、`target: <spec 绝对路径>`、`gate: true`。返回文本含 review URL 与
   `Session: pn-xxxxxx`；随后结束 turn，等消息。
4. 决定以用户消息回来，首行固定为 `Plannotator: <subject> (pn-xxxxxx) — <outcome>.`；outcome 为 `Feedback` /
   `Approved with notes` / `Approved` 之一，可带 ` · N comments` 后缀——按前缀匹配，不做全等：
   - `Feedback`：按锚点逐条修订 spec（头部追加 `Revised:` 行），在 `research/` 落
     `plannotator-review-<id>.md`（review id、时间、批注摘要、逐条处置），然后**自动重新打开**（回到第 2 步，
     新 id；仅限工具驱动的 review——手动 slash 路径改为再次打印命令，见「降级」）。不补 `spec-cross-review`——
     批注是用户与起草 agent 的直接对话，用户即终审。
   - `Approved with notes`：notes 是非阻塞指引，写进 spec 末尾「## 实现备注」（不重开），按批准处理。
   - `Approved`：进入第 5 步。
   - 没有消息：用户关掉页面不发任何消息。保持 ⏸，等用户在会话里说下一步；需要时 `action: "list"` 查仍开着的
     review、`action: "close"` 收掉。
5. 批准后：`authorization.md` 追加一行 `Scope: spec-approved @ <ISO8601>`（**不动 `Gate:`**——Approve 是单点
   许可，不升档）；issue 评论一条（review id、URL、批准时间）；进入步 5。

### 降级
| 情形 | 判定依据 | 行为 |
|---|---|---|
| 非交互宿主 | session 由 PJob / daemon 以 print / JSON 模式拉起（无 UI：工具列表无 `plannotator`，且 `question` 类交互工具不可用） | 一律纯文本 ⏸，不提示 slash 命令；按 `stepwise` 暂停（见「失败处理」表） |
| 工具缺席（交互 session） | 工具列表无 `plannotator` 但 session 有 UI | 扩展已装 → 提示用户手动 `/plannotator-annotate <spec 绝对路径> --gate`，决定消息同上；但本路径**不能自动重新打开**——修订与留痕照旧，重开时再次打印该 slash 命令并等用户执行；未装 → 纯文本 ⏸ |
| 打开失败 | 调用报错（含 `no interactive UI` 防御串、固定端口被占） | 打印错误原文，纯文本 ⏸ |
| 用户拿不到页面 | 用户在会话里说打不开 | 纯文本 ⏸ |

判定顺序：先判交互性，再判工具是否在列。纯文本 ⏸ = 现行行为：给出 spec 路径 + 决策摘要，等用户文字确认。
降级时进度行写 `[spec-review] 降级：<原因>`。spec-cross-review 侧的对应说明见其 SKILL.md 末节「收敛后的交接（Plannotator）」。

## 关键纪律
```text
留档目录解析（研究 / spec / 复核留痕统一规则）：
1. `$GITHUB_ISSUE_DRIVEN_HOME` 非空 → 用它；
2. 否则用 `~/.github-issue-driven/`；
3. 若默认目录不存在、而本机仍留有迁移前的旧路径，先做一次性迁移——在本技能包仓库
   （zima-blue-cli）的主 checkout 内执行 `python scripts/migrate_issue_driven_home.py`；
   同一 issue 的产物禁止写到两处。
```

- **main 永远干净**：所有仓库产物（spec/plan/code）**从 Step 5 起在 worktree 内产生并提交**。Step 4 的 spec draft 在 `~/.github-issue-driven/<owner>/<repo>/issue-<N>/`（同 research 纪律），不落 main。该目录是全局约定目录，pi 与 Claude Code 会话共用同一份调研（跨 harness 可复用）。
- **spec ≠ plan（不可混淆）**：spec = 设计（决策表/数据流/组件契约/降级/非目标）；plan = 任务拆解（有序 task、文件级改动、每步验证）。**spec 再详也不算 plan，Step 6 不可跳。**
- **worktree 命名**：`issue-<N>-<shortslug>`，无 `feat/`/`fix/` 前缀、无 `/`、总长 ≤64 字符；**禁止 `git checkout -b` / `git switch -c` 在主 checkout 切分支**。
- `git add <file>` 按文件 stage，**别用 `git add -A`**（会把 untracked 临时文件 sweep 进 commit）。
- 调研/spec draft **不进项目目录**（会污染 commit），放 `~/.github-issue-driven/...`。
- issue 的调研结论要评论回 issue 区（留轨迹）。
- **spec 草稿的模型记录不得省略**（`Drafted:` / `Revised:` 行）：异模型判据依赖它，缺了只能按降级复核。
- **授权落盘**：任何许可（起手授权或临时许可）都要写进 `authorization.md`，执行时在报告首行注明依据路径；**口头授权不落盘等于没有授权**。
