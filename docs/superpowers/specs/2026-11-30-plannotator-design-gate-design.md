# Spec: github-issue-driven 步 4 设计 gate 接入 Plannotator（issue #283）

Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-11-29T23:27:00+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-11-29T23:42:00+08:00（第 1 轮复核 R1-G1/G2 与 R1-D1~D5 全部接受并改，处置见 `~/.github-issue-driven/zhuxixi/zima-blue-cli/issue-283/research/spec-review-round-1.md`）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-11-30T00:01:00+08:00（第 2 轮收敛轮：R2-D1~D6 六条细化全部接受并改——D6 修法为「先问档位再开 review」，见 `~/.github-issue-driven/zhuxixi/zima-blue-cli/issue-283/research/spec-review-round-2.md`）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-11-30T09:05:00+08:00（最终 whole-branch review：P1 手动 slash 路径不可自动重开——§5.5/§5.6(c) 降级行与序列第 4 步补「再次打印命令」；P2 §5.3 第 1 步「档位已知」句改为先看档位、已知 `auto` 不执行）
Issue: https://github.com/zhuxixi/zima-blue-cli/issues/283
Scope: `pi/github-issue-driven/SKILL.md` + `pi/spec-cross-review/SKILL.md` + `pi/README.md` + `tests/unit/test_plannotator_review_contracts.py`（新增）+ `CHANGELOG.md`

## 1. 目标

github-issue-driven 步 4 在 `spec-cross-review` 收敛后、进入步 5 worktree 之前，需要用户确认设计。
现行方式只有一种：在会话里读 markdown、用自然语言转述要改哪里。本设计把这个 ⏸ 换成
**Plannotator 浏览器批注评审**（`plannotator` 工具 `annotate` + `gate: true`）：用户逐段批注 / 直接改
markdown / 点 Approve，决定以消息回到会话；批准才进步 5。

## 2. 非目标

- 不把 Plannotator 用于代码 CR（步 8/9 仍走 `requesting-code-review` / zima CR）。
- 不启用 Plannotator plan mode（`/plannotator-plan-mode`）——只借 annotate gate，不接管 Pi 的写入限制与阶段状态机。
- 不改 `spec-cross-review` 的复核循环、异构判据、轮次上限与 pinned 收敛行。
- 不做 Plannotator remote / Inbox / 项目级 `.pi/plannotator.json` 配置。
- 不把 review 结果自动写回 issue 正文（只评论留痕）。
- 不写扩展、不加 Python 运行时代码：实现面是纯文档 + 契约测试 + CHANGELOG。

## 3. 已定决策（用户拍板 2026-11-29，见 issue「已定决策」节）

| # | 决策 | 对设计的约束 |
|---|---|---|
| D1 | 评审对象 = 步 4 的 draft `~/.github-issue-driven/<owner>/<repo>/issue-<N>/spec.md` | 步 5 复制进 worktree 的是批准后的版本，改动零搬运 |
| D2 | 用户批注后的修订**不补交叉复核** | 修订即采纳，不派发 spec-reviewer，不占 4 轮上限 |
| D3 | 修订后**自动重新打开** review | 不先问「要不要再看一眼」 |
| D4 | `auto` 档**不打开、不提示** | 该档没有人审设计文档的环节；最终报告也不给手动命令 |

## 4. 方案比较

**结论：采用方案 A；B 只作工具缺席时的降级入口；C 否决。**

| 方案 | 做法 | 优点 | 代价 |
|---|---|---|---|
| A（采用） | agent 调 `plannotator` 工具 `annotate` + `gate: true` | 自动打开、修订后自动重开（满足 D3）、决定以消息回来可编程识别 | 依赖 Pi 宿主的 agent 工具开关（默认关）与交互式 session |
| B | 用户手敲 `/plannotator-annotate <spec> --gate` | 不依赖 agent 工具开关 | 每次重开都要用户再敲，违背 D3；决定消息格式同 A |
| C | `/plannotator-plan-mode` 接管 | 自带 checklist 进度 | 接管 Pi 写入限制与 idle→planning→executing 状态机，与 worktree 纪律和步 6-7 的实现阶段冲突 |

## 5. 设计

### 5.1 触发与档位

- 位置：`spec-cross-review` 收敛行 `[spec-cross-review] 收敛：…待用户确认设计后进入步 5（worktree）。` 之后、
  步 4 的 ⏸ 处。
- 档位：`stepwise` / `design-only` → 打开 review；`auto` → 不打开、不提示（D4）。
- 对象：spec draft 绝对路径（D1）。Plannotator 的路径解析对绝对路径原样 resolve、不限制在 cwd 内
  （`generated/resolve-file.ts:168-180`），`~/.github-issue-driven/` 下的文件可直接作 target。

### 5.2 前置

1. 扩展 `npm:@plannotator/pi-extension` 已装（Pi ≥ 0.79.1）。
2. `plannotator` 工具在本 session 的工具列表里。**Pi 宿主默认关闭该工具**（`generated/config.ts`
   `AGENT_TOOL_DEFAULTS.pi = false`），开关优先级：环境变量 `PLANNOTATOR_AGENT_TOOL=1` →
   `~/.plannotator/config.json` 的 `"agentTool": true` → 宿主默认。工具激活在 session 首次请求前一次性决定。
3. 交互式 session：print / JSON 模式（PJob、daemon）下工具在 session 启动时即被移出工具列表
   （`index.ts:543-556` `settleAgentToolActivation`：`!ctx.hasUI` → 移除），**不可调用**；源码里的
   `no interactive UI` 报错串只是对「工具仍可调用但无 UI」宿主的防御，Pi 上正常路径到不了。

任一不满足 → 走 5.5 降级。

### 5.3 序列

1. **授权档位**：先看档位——`auto` → 5.3 不执行，`[auth] gate=auto · 依据 <路径>` 直接入步 5；`stepwise` / `design-only` →
   进入第 2 步；档位未知（`authorization.md` 不存在）→ 先按「授权从哪来」用散文问一次档位并**结束 turn 等答案**（纯文本，
   本 turn 不调用工具），答案按 gate 判定规则 5 落盘后按前两条分支。
   这样 review 只在档位已知且命中时才打开，不会出现「已开 review 后用户答 auto」的处置缺口。
2. **进度行**（必须在调用前打印——工具返回 `terminate: true`，当前 turn 立即结束，之后的输出会被截断）：

   ```
   [spec-review] 打开 Plannotator：<spec 绝对路径>
   ```

3. **调用**：`plannotator`，`action: "annotate"`、`target: <spec 绝对路径>`、`gate: true`。返回文本含
   `Opened <subject> in Plannotator: <url>` 与 `Session: pn-xxxxxx`。随后结束 turn，等消息。
4. **决定消息**：以用户消息回来，首行固定 `Plannotator: <subject> (pn-xxxxxx) — <outcome>.`；outcome 是
   `Feedback` / `Approved with notes` / `Approved` 三者之一，**后缀可带 ` · N comments`**（中点分隔、无括号，
   `plannotator-tool-host.ts:273-277` `commentCountSuffix`；Feedback 与 Approved with notes 都会拼）。分支按
   **前缀匹配**，不做全等：
   - 以 `Feedback` 开头 → 按锚点逐条修订 spec，头部追加 `Revised: <provider>/<model> (selected) ·
     <provider>/<model> (physical) @ <ISO8601>`；在 `research/` 落 `plannotator-review-<id>.md`（review id、时间、
     批注摘要、逐条处置）；然后**自动重新打开**（回到第 2 步，新 id；仅限工具驱动的 review——手动 slash 路径改为
     再次打印命令，见 5.5）。不补 `spec-cross-review`（D2）。
   - 以 `Approved with notes` 开头 → notes 是非阻塞指引（正文自带「non-blocking guidance, not a request for another
     revision」）：写进 spec 末尾 `## 实现备注`，不重开，按批准处理。
   - 以 `Approved` 开头（且不是 with notes）→ 进入第 5 步。
   - 没有消息 → 用户关掉页面不发任何消息（只发 UI notify）。保持 ⏸，等用户在会话里说下一步；需要时
     `action: "list"` 查仍开着的 review、`action: "close"` 收掉。
5. **批准后**：`authorization.md` 追加一行 `Scope: spec-approved @ <ISO8601>`（文件不存在时创建，`Gate:` 只写
   `stepwise`）——**不动 `Gate:`**，Approve 是单点许可、不升档；issue 评论一条（review id、URL、批准时间）；
   进入步 5。

### 5.4 与授权档位的衔接

- Plannotator 的 Approve 与「设计可以，继续」同属 gate 判定规则 4 的**单点许可**：只在当次 turn 生效，
  不写、不改 `Gate:`；下一个 gate（步 9 push / 开 PR）照常发问。
- `design-only` 档：批准后步 9 自动放行（既有档位语义），与 Approve 无关。
- `auto` 档：整个 5.3 不执行；收敛行之后直接 `[auth] gate=auto · 依据 <路径>` 进步 5。

### 5.5 降级

| 情形 | 判定依据 | 行为 |
|---|---|---|
| 非交互宿主 | session 由 PJob / daemon 以 print / JSON 模式拉起（无 UI：工具列表无 `plannotator`，且 `question` 类交互工具不可用） | 一律纯文本 ⏸，**不提示 slash 命令**（没有用户可敲）；按 `stepwise` 暂停，与「失败处理」表一致 |
| 工具缺席（交互 session） | 工具列表无 `plannotator` 但 session 有 UI | 扩展已装 → 提示用户手动 `/plannotator-annotate <spec 绝对路径> --gate`，决定消息格式同 5.3；但本路径**不能自动重新打开**——修订与留痕照旧，重开时再次打印该 slash 命令并等用户执行；未装 → 纯文本 ⏸ |
| 打开失败 | 调用报错（含防御串 `no interactive UI`、固定端口被占 busy） | 打印错误原文，纯文本 ⏸ |
| 用户拿不到页面 | 用户在会话里说打不开 | 纯文本 ⏸ |

判定顺序：先判交互性，再判工具是否在列。纯文本 ⏸ = 现行行为：给出 spec 路径 + 决策摘要，等用户文字确认。
降级时进度行写 `[spec-review] 降级：<原因>`。

### 5.6 文件级改动清单（含精确插入位置）

**约束总纲**：所有新增内容**追加**在既有 pinned 文案之后；`pi/spec-cross-review/SKILL.md` 的新增只能放
文件末尾——github-issue-driven「与 spec-cross-review 收敛提示的关系」节按行号引用 `:16` / `:62` / `:64` / `:86`，
中间插行会让引用失真、契约测试 `assert_precedence_clause` 的 `:86` 片段失去锚点。

| 文件 | 改动 | 位置 |
|---|---|---|
| `pi/github-issue-driven/SKILL.md` | (a) 步 4 新增 bullet「设计评审（收敛后 · `stepwise` / `design-only` 档）」：调用 `annotate` + `gate: true`、`auto` 档不打开不提示、先打印进度行、调用后 turn 即结束、指向新节 | 步 4 的「复核留痕在 …」bullet 之后（位于 pinned 子串 `收敛后才 ⏸ 暂停等待用户确认设计` 之后，顺序约束保持） |
| 同上 | (b) gate 判定规则 4 括号扩为「（如步 4 的「设计可以，继续」或 Plannotator 的 Approve）」 | 原位改写，不动 `单点许可不升档` / `整档授权才写档位` / `判定逻辑不消费` 三个片段 |
| 同上 | (c) 新节「## 设计评审（Plannotator）」：正文 = 5.1 触发档位 + 5.2 前置 + 5.3 序列 + 5.5 降级表 + 末句指向 cross 交接节名 | 插在「### 与 spec-cross-review 收敛提示的关系」之后、「## 关键纪律」之前 |
| `pi/spec-cross-review/SKILL.md` | (d) 新节「## 收敛后的交接（Plannotator）」：本 skill 只输出收敛行、不调用 Plannotator；⏸ 由 github-issue-driven 新节承接；用户批注的修订不回到本循环 | **文件末尾**追加（零行号漂移） |
| `pi/README.md` | (e) 「前置依赖」新增 bullet：扩展名 + Pi 版本 + `agentTool` 开关两种方式 + 非交互降级一句 | 「前置依赖」列表末尾 |
| `tests/unit/test_plannotator_review_contracts.py` | (f) 新文件，见第 7 节 | — |
| `CHANGELOG.md` | (g) `[Unreleased]` › `### Features` 新增一条 `**skill**: 步 4 设计评审接入 Plannotator …`（验收 A8） | Features 列表末尾 |

新节 (c) 的正文（将原样落入 SKILL.md）：

```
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
```

新节 (d) 的正文：

```
## 收敛后的交接（Plannotator）

本 skill 只输出收敛行，不调用 Plannotator。收敛后的 ⏸ 由 github-issue-driven「设计评审（Plannotator）」节承接：
`stepwise` / `design-only` 档用 `plannotator` 工具打开 spec 草稿让用户批注 / 批准（降级时为纯文本 ⏸），
`auto` 档不停、不打开。用户批注导致的修订**不回到本 skill 的复核循环**（用户即终审）。
```

README bullet (e) 的正文：

```
- `npm:@plannotator/pi-extension`（Pi ≥ 0.79.1；步 4 设计评审用）——Pi 宿主默认关闭 agent 工具，需在
  `~/.plannotator/config.json` 设 `"agentTool": true`（或环境变量 `PLANNOTATOR_AGENT_TOOL=1`）；缺失或
  非交互 session 时步 4 降级为纯文本确认
```

## 6. 验收矩阵

自动化项 A1–A5、A7、A8 落在同一命令：`uv run pytest tests/unit/test_plannotator_review_contracts.py -q`；A6 跑既有单测全量
`uv run pytest tests/unit/ -q`（与 CI 单测面对齐——本 PR 改动的文档还被 `test_issue_driven_home_contracts.py`（扫 `pi/**/*.md`）
与 `test_session_finalize_contracts.py`（读 README + CHANGELOG）读取，issue A5 钉的两文件命令只是最小集）。
用户实测项在**合并后**执行，且必须先在本地主 checkout `git checkout main && git pull` 到含本 PR 的合并提交再开新
session——pi 技能包从本地路径加载（`~/.pi/agent/settings.json` packages 含本仓绝对路径），远端合并 ≠ 本地生效。

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 | issue 对应 |
|----|--------|----------|----------|----------|-----------|
| A1 | 评审序列成文：触发档位、档位未知先问再开、调用参数、outcome 三分支（前缀匹配 + 可带后缀）+「没有消息」分支、批准落盘、两处留痕（`plannotator-review-<id>.md` + issue 评论） | 自动化验证（unit） | 上述命令 `TestDocuments::test_review_sequence_documented` | `assert_review_sequence_documented` 通过 | — |
| A2 | `auto` 档不打开、不提示成文（两份 SKILL.md 都写） | 自动化验证（unit） | `test_auto_tier_skips_review` | `assert_auto_tier_skips_review` 通过 | issue A6 |
| A3 | 四条降级分支成文且**非交互排首位、不提示 slash**（非交互宿主 / 工具缺席（交互）/ 打开失败 / 拿不到页面）+ 判定顺序句 + 降级进度行 | 自动化验证（unit） | `test_degrade_branches_documented` | `assert_degrade_branches_documented` 通过——排序子断言在 `_section(设计评审)` 内按**完整行前缀** `| 非交互宿主 |` < `| 工具缺席（交互 session） |` 比较（失败处理表的「`**非交互宿主**（PJob 等）`」字面不同，不会误配） | issue A3（文档半） |
| A4 | Approve 不升档成文：新节含 `**不动 \`Gate:\`**`，gate 判定规则 4 含 `Plannotator 的 Approve` | 自动化验证（unit） | `test_approve_keeps_gate` + 既有 `test_issue_driven_contracts.py` 全绿 | 两处通过 | issue A4（文档半） |
| A5 | README 前置依赖成文：扩展名、`agentTool`、`PLANNOTATOR_AGENT_TOOL`、非交互降级 | 自动化验证（unit） | `test_readme_prerequisite_documented` | `assert_readme_prerequisite_documented` 通过 | — |
| A6 | spec-cross-review 交接节成文 + pinned 行与行号引用未动 + 既有单测全量不破 | 自动化验证（unit） | `test_cross_review_handoff` + `uv run pytest tests/unit/ -q`（61 文件，含读本 PR 文档的 `test_issue_driven_home_contracts.py` / `test_session_finalize_contracts.py`） | 全绿 | issue A5 |
| A7 | 契约断言具备突变敏感性：每条断言配一个 mutation 用例（A3 的 mutation 为交换降级表两行顺序） | 自动化验证（unit） | `TestMutations` 8 个用例 | 每个 `pytest.raises(AssertionError)` 命中 | — |
| A8 | CHANGELOG 条目成文：`[Unreleased]` › `### Features` 含 `**skill**: 步 4 设计评审接入 Plannotator` | 自动化验证（unit） | `test_changelog_entry` | `assert_changelog_entry` 通过 | — |
| U1 | 档位命中时真的打开 review | 用户实测 | 合并后新开 pi session，`stepwise` 档认领真实 issue 到步 4 收敛 | 浏览器打开 spec 且带 Approve 按钮；会话打印 `[spec-review] 打开 Plannotator：` 与 `pn-` id | issue A1 |
| U2 | 反馈回填 + 自动重开 + 留痕，且不派发 spec-reviewer | 用户实测 | 在 U1 的 review 里对 2 段加批注 → Send Feedback | 会话收到首行 `— Feedback · 2 comments.` 的消息；两段按批注修订、追加 `Revised:` 行；`research/plannotator-review-<id>.md` 存在且含两条处置；自动重开（新 `pn-` id）；全程未派发 spec-reviewer | issue A2 |
| U3 | 非交互降级 | 用户实测 | 构造：pi 类型 agent + workflow prompt「认领 issue #<N>，按 github-issue-driven 执行到步 4 收敛」，`zima pjob run <code>`（executor 以 print 模式拉起 pi）。前置：PJob 环境里 `gh` 已登录；`authorization.md` **不预落盘**（预期走 `stepwise` 暂停）。 | 不调用 `plannotator`，不提示 slash 命令，输出 `[spec-review] 降级：<原因>`，按 `stepwise` 暂停 | issue A3（实跑半） |
| U4 | Approve 不升档 + 留痕（实跑） | 用户实测 | U1 流程点 Approve 后查看 `authorization.md` 与 issue 评论 | 只新增 `Scope: spec-approved @ …`，`Gate:` 行不变；issue 有一条含 `pn-` id 与 URL 的批准评论 | issue A4（实跑半） |

U1 / U2 / U4 可在同一次试点里完成；U3 单独一次。执行时机：PR 合并后、新 session；未执行前在最终报告中标 `pending`，
不得宣称验收完成。

## 7. 可测性拆分设计（A1–A8 的硬约束）

实现面是文档，自动化验证的对象是**文档契约**：断言「关键片段存在、位于正确节内、顺序正确」，不测 Plannotator
运行时行为（那是 U1–U4）。拆分如下，全部为纯函数、单一 IO 边界：

```
tests/unit/test_plannotator_review_contracts.py
├── 常量：_REPO_ROOT、_PATHS（四份文档：pi/github-issue-driven/SKILL.md、pi/spec-cross-review/SKILL.md、pi/README.md、CHANGELOG.md）、BANNED_LITERALS
├── load_contract_texts(repo_root=_REPO_ROOT) -> dict[str, str]      # 唯一 IO 边界；缺文件 pytest.fail
├── _section(text, heading) -> str                                     # 纯函数：截取「## <heading>」到下一个「## 」之间
├── 纯断言函数（输入一个或多个字符串 / 字符串字典，无 IO；失败抛 AssertionError，带缺失片段名）
│   ├── assert_review_sequence_documented(flow)          # A1：节存在 + 档位未知先问句 + 调用参数 + 三分支前缀键 + ` · N comments` 后缀句 + 「没有消息」/「保持 ⏸」/`action: "list"` + Scope 落盘 + 两处留痕片段 + 步 4 bullet 在 pinned 子串之后
│   ├── assert_auto_tier_skips_review(flow, cross)      # A2：flow 含「`auto` 档不打开、不提示」；cross 含「`auto` 档不停、不打开」
│   ├── assert_degrade_branches_documented(flow)        # A3：四行判定依据 + 在 _section(设计评审) 内按完整行前缀比「| 非交互宿主 |」<「| 工具缺席（交互 session） |」+ 非交互行含「不提示 slash」+ 判定顺序句 + 降级进度行 + slash 命令
│   ├── assert_approve_keeps_gate(flow)                 # A4：_section(设计评审) 内含「**不动 `Gate:`**」；规则 4 含「Plannotator 的 Approve」
│   ├── assert_readme_prerequisite_documented(readme)   # A5
│   ├── assert_cross_review_handoff(cross, flow)        # A6：交接节存在 + 「不调用 Plannotator」+ flow 新节末句指向该节名（5.6 (c) 交付）
│   ├── assert_changelog_entry(changelog)               # A8：[Unreleased] 的 ### Features 段内含条目前缀「**skill**: 步 4 设计评审接入 Plannotator」
│   └── assert_no_banned_literals(texts)                # 防御：四份文档不含 BANNED_LITERALS
└── 测试类
    ├── TestDocuments   —— 每条断言一个正向用例（class 级 fixture 调一次 loader）
    └── TestMutations   —— 每条断言一个反向用例：对内存字符串 replace 掉关键片段 → pytest.raises(AssertionError)；A3 的 mutation 为交换降级表「非交互宿主」与「工具缺席」两行顺序
```

测试边界：
1. 测试只读四份文档（pi/github-issue-driven/SKILL.md、pi/spec-cross-review/SKILL.md、pi/README.md、CHANGELOG.md），不 import `zima` 包、不触网、不启动 pi；`uv run pytest tests/unit/test_plannotator_review_contracts.py` 可独立运行。
2. mutation 用例在内存字符串上操作，不写盘——保证纯函数无副作用可被验证。
3. 不复用 `test_issue_driven_contracts.py` 的 loader（它锁的是授权档位契约，键名集合是该文件的内部约定）；新文件自带 loader，
   既有文件零改动，A6 的「既有契约不破」由跑 `tests/unit/` 全量证明（含读本 PR 文档的 `test_issue_driven_home_contracts.py` / `test_session_finalize_contracts.py`）。
4. A4 的断言必须用 `_section` 限定在「设计评审（Plannotator）」节内——规则 4 已有近似句「不写、不改 `Gate:` 档位」与「单点许可不升档」，
   未来文案复用该短语、或断言片段被缩短成 `Gate:` / 「不升档」时会在新节被删后仍通过（假阳性）；`_section` 限定是防御纵深，
   不是可选加固。同理 A3 的排序子断言也限定在该节内（失败处理表已有「非交互宿主」行，全文比较恒真）。

## 8. 风险与边界

| 风险 | 处置 |
|---|---|
| 工具默认关闭（Pi 宿主） | README 前置依赖写明两种开关方式；skill 的「工具缺席」降级覆盖未开的机器 |
| 关页无消息 | 5.3 第 4 步写明：保持 ⏸，等用户在会话里说话；`list` / `close` 兜底 |
| 调用后输出被截断 | 档位提问在**前一个 turn**（5.3 第 1 步，纯文本），进度行在调用前打印（第 2 步）；调用 turn 内除工具调用外不做其他事 |
| 误升档 | 新节与 gate 判定规则 4 双处钉「不动 `Gate:`」；A4 断言 + mutation 钉文档；U4 钉实跑 |
| 行号引用失真 | `spec-cross-review/SKILL.md` 只在文件末尾追加（5.6 约束总纲） |
| 用户批注引入新设计缺口 | 按 D2 不补交叉复核；靠「修订后自动重开」让用户再看一眼修订结果兜底（用户知情、已拍板） |
| outcome 后缀形态（` · N comments`）仅有静态代码证据 | 分支按前缀匹配不做全等；U1/U2 试点确认真实消息首行，若形态不同只改文档字面量 |
| session 重启丢 review id | 本期不做 `review-status` 恢复；重启后按「工具缺席 / 打开失败」降级为纯文本 ⏸ |
| 固定端口被占（另一 review 仍开） | 工具抛 busy 文本 → 「打开失败」降级；skill 提示用 `list` 查、`close` 收 |

保证边界：本设计只改文档与契约测试，不改 pi 运行时；U1–U4 未执行前，机制层的结论全部来自源码阅读
（调研文件 F1–F14），不是实跑证据。

## 9. 实施决策记录（起草者定，可被复核推翻）

| # | 决策 | 理由 |
|---|---|---|
| I1 | `spec-cross-review/SKILL.md` 的新增放文件末尾而非「每轮编排」第 5 条之后 | 零行号漂移；github-issue-driven 的 `:62` / `:64` / `:86` 引用与 `assert_precedence_clause` 不用动 |
| I2 | 新建契约测试文件而非扩展 `test_issue_driven_contracts.py` | 既有 loader 的键名集合是该文件内部约定；新文件零侵入，A6 直接跑既有文件证明不破 |
| I3 | 工具缺席但扩展已装时，降级到 slash 命令而非直接纯文本 | 保住批注评审的核心价值（锚定反馈），只是重开要多敲一次；未装才退纯文本 |
| I4 | 新节放在「与 spec-cross-review 收敛提示的关系」之后 | 该节讲「档位判定是唯一权威」，新节是其直接下游（档位命中后做什么） |
| I5 | 档位未知时先问、结束 turn，档位已知再开 review（5.3 第 1 步） | 工具 `terminate: true`（同 turn 提问会被截断）；更重要的是 review 只在档位命中时才打开，auto 档下不出现「已开再关」（R2-D6；比「先开再关」更贴合 D4 字面） |
| I6 | outcome 分支按前缀匹配，不按全等 | 真实 label 拼接 `commentCountSuffix`（` · N comments`），Feedback 与 Approved with notes 都可带后缀；全等匹配会在真实消息上必败（R1-G1） |
| I7 | 降级先判交互性、再判工具在列 | print/JSON 模式下工具根本不在列表（R1-G2）；非交互宿主没有用户可敲 slash 命令 |
