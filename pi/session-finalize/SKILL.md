---
name: session-finalize
description: |
  会话收尾编排：回放当前会话旅程 → 按客观完成度置信度驱动判定主线（高置信度直通，
  低置信度暂停确认）→ 联动 jfox-session-to-permanent（默认自动放行）与
  jfox-session-summary 沉淀 → 展示事后审计面板与可逆撤回指引。
  Use when the user wants to wrap up or finalize the current session, save it to the
  knowledge base, or says "finalize", "session finalize", "会话收尾", "收尾", "结束会话",
  "沉淀这个会话".
  Triggers: "finalize", "session finalize", "会话收尾", "收尾", "结束会话", "沉淀这个会话".
---

# Session Finalize

会话收尾的唯一入口：先把「这个会话干了什么」讲清楚，默认按客观证据置信度驱动自动完成主线判定与 jfox 沉淀（仅低置信度、冲突或异常时暂停问人），最后输出事后审计面板与可逆撤回指引；同时保留显式全手动逃生口。本技能只做编排，不改 `jfox-session-to-permanent` / `jfox-session-summary` 的规则。

## 何时使用

- 用户说 `finalize`、`session finalize`、`会话收尾`、`收尾`、`结束会话`、`沉淀这个会话`
- 长会话结束前，用户想先看旅程再决定是否沉淀

## 前置检查（第 0 段）

逐项检查，任一失败即停并给出指引：

1. `jfox kb current --json` 必须成功；失败 → 提示先用 `jfox-common` 技能初始化知识库。
2. 可用技能列表里必须同时有 `jfox-session-to-permanent` 与 `jfox-session-summary`；缺任一 → 提示安装 jfox 技能包。
3. **宿主识别与交互工具检查**（按当前可用工具自动判定）：

   | 宿主（Coding Agent） | 识别信号 | 选择题工具 | 会话日志路径 (`<session-file>`) | `--agent` |
   |---|---|---|---|---|
   | **Antigravity** | 工具列表含 `ask_question` | `ask_question` | `<AppDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl` | `antigravity` |
   | **Pi** | 工具列表含 `question` 或 `$PI_SESSION_FILE` 非空 | `question`（pi 本地扩展） | `$PI_SESSION_FILE` | `pi-coding-agent` |
   | **其他宿主** | 上述均无 | 无（降级为文本提问） | 对应宿主 transcript 绝对路径（取不到则为空） | 对应宿主标识 |

   选择题工具（`ask_question` / `question`）不可用时**不停止**，本次所有选择题降级为文本提问，并在报告首行注明 `question 不可用，已降级为文本提问`。
4. 解析当前宿主的会话日志路径 `<session-file>`（Pi 读 `$PI_SESSION_FILE`，Antigravity 读当前会话的 `transcript.jsonl`）；为空或文件不存在 → **不停止**，第 1 段降级（见「失败与降级」）。
5. **收尾模式识别（#343）**：
   - **默认模式（置信度驱动自动收尾）**：常规触发 `finalize` / `会话收尾` / `结束会话` 时生效；高置信度环节直接放行，仅低置信度、未完成信号、归档/歧义冲突或下游降级条目暂停提问。
   - **显式全手动模式（逃生口）**：当用户明确说出「手动收尾」「逐条审阅」「慢收尾」或「全部手动确认」时生效；第 2 段与第 3.1 段一律弹窗确认，并向下游 `jfox-session-to-permanent` 传递「逐条审阅」口径关闭其自动档。

## 第 1 段：会话旅程（Session Travel）

运行技能目录下的脚本（必须用绝对路径 + `python3` 前缀；触发会话的 cwd 通常是别的项目；脚本默认 `--format auto` 自动识别 Pi JSONL 与 Antigravity `transcript.jsonl`）：

```bash
python3 <skill-dir>/scripts/session_journey.py --file "<session-file>" --json
```

（Pi 宿主下 `<session-file>` 即 `"$PI_SESSION_FILE"`；Antigravity 宿主下为当前会话的 `transcript.jsonl` 绝对路径。）

读取 JSON 后，用中文写 3–8 个阶段：

```markdown
本会话共 <N> 轮、跨 <duration_human>（活跃 <active_human>），<first_ts_display> → <last_ts_display>，改动 <M> 个文件。

### 阶段 1 — <一句话诉求>（<话题：引用编号 + 要解决的问题>）
- 诉求：<用户原话摘要>
- 动作：bash ×12、read ×8、edit ×5；写入 a.py / b.md
- 结论：<该阶段最后一条 assistant 叙述>
```

纪律：

- 只呈现「用户在推动什么、做了什么、落到哪里」，不复述 toolResult，不读 `thinking`。
- 阶段划分以用户消息为边界；脚本已按「合并最短相邻对」处理超过 8 个阶段的情况。
- **话题必须可读**：阶段标题不能只留裸编号、裸 URL 或「这个问题」之类的无实质指代。脚本为每个阶段给出 `stages[i].refs`（含 `ref` / `kind` / `number` / `repo` / `title` / `source`）；有 `title` 的引用直接采用，写成「编号 + 要解决的问题」（标题过长可压成一句，不得改变原意）。该阶段没有带标题的 `refs`、但用户原话或上下文明确指向某个 issue / PR 时，先从当前会话上下文提炼它要解决的问题；上下文因压缩丢失原文时，只做一次只读核对（`gh issue view <N> --json title` 或 `gh pr view <N> --json title`），仍取不到就如实写「#N（标题未取到）」。**不得编造标题**；`title` 为 `null` 的 `refs` 只是线索（可能是枚举 `#1` 等噪音），是否采纳由上下文决定。
- 每阶段最多 3 条 bullet，单条不超过 120 字。
- 首行的轮数、时长、时间范围直接取 `meta.user_turns` / `meta.duration_human` / `meta.active_human` / `meta.first_ts_display` / `meta.last_ts_display`；**不要**用 `meta.first_ts` / `meta.last_ts` 自行相减或换算——它们是 UTC 原文，只供机器对账。
- 「跨」是墙钟跨度（含离开的空档），「活跃」是扣除空闲后的时长：相邻两条消息记录间隔 ≤ 600 秒计活跃、超过的整段计空闲；两者差距大时可用 `meta.max_gap_human` 说明「其中离开了多久」。
- 可选参数：`--idle-threshold <秒>`（默认 600）、`--tz local|utc`（默认 `local`，按运行脚本那台机器的时区显示）、`--format auto|pi|antigravity`（默认 `auto`，一般无需显式指定）。
- 脚本输出的 `meta.agent_model`（若非空）可供第 3.3 段写入 `--agent-model` 时复用。

降级：当前宿主的会话文件路径（Pi 的 `$PI_SESSION_FILE` 或 Antigravity 的 `transcript.jsonl`）为空、文件不存在或脚本失败时，用当前会话上下文 + `git status --short` 回放，并输出一行 `旅程回放降级：未找到会话文件`（脚本失败时改为 `旅程回放降级：脚本不可用`）。降级不阻止后续段落。

## 第 2 段：主线判定

先给结论，再列客观证据：

```markdown
主线：<一句话，动词开头，说明这个会话要达成的结果>

当前进度：
- <证据 1>
- <证据 2>

判定结论：<高置信度已结束（自动进入第 3 段） / 存在未完信号或显式手动模式（需确认）>
```

证据来源顺序：会话内 todo → `git status --short` / `git log --oneline -5` → `gh pr view`（若涉及 PR）→ issue 状态。取不到的证据标注「未确认」，不编造；非 git 目录或不涉及代码改动时，以会话内 todo 与末轮 assistant 结论为主依据。

**置信度分流规则（#343 / #346）**：

| 情形 | 判定 | 行为 |
|------|------|------|
| **高置信度已结束**（默认模式）：`git status --short` 为空（或非代码会话）、无未勾选 todo、无阻塞/待修 PR、末轮无未解决报错卡点，且用户主动触发收尾（含用户在交互中明确发出收尾/结束指令） | 高置信度直通 | 直接输出主线结论与客观证据摘要，**不弹窗**，自动进入第 3 段 |
| **低置信度 / 未完成信号 / 非用户主动触发**：`git status --short` 非空（绝不自行猜测脏文件是否无关）、存在未完成 todo、关联 PR 仍在阻塞/待修、会话停在报错排查中、关键证据全缺无法判断，或**非用户主动触发（由上游技能自动调用且未获用户显式收尾指令）** | fail-closed 暂停 | 暂停并调用当前宿主的选择题工具（Antigravity 用 `ask_question`，Pi 用 `question`，均不可用时文本提问）询问「这条主线是否已经结束？」 |
| **显式全手动模式** | 强制确认 | 无论客观证据是否干净，一律暂停并调用选择题工具提问 |

需要暂停提问时，固定三个选项：`已结束` / `未结束` / `其他`。

- **已结束** → 进入第 3 段。
- **未结束** → 只输出「未收尾」报告（主线 / 卡点 / 下一步），再问一次：`只报状态` / `也写 session 笔记`。默认不写任何笔记；用户选后者时只走 `jfox-session-summary`，**不写 permanent**。
- **其他** → 请用户说明，按说明处置后重新提问。

## 第 3 段：执行沉淀

顺序固定：先 permanent，后 summary。

### 3.1 幂等检查

```bash
jfox list --type session --limit 200 --format json --include-archived
```

先判定最近 200 条扫描窗口是否完整覆盖本会话起点（**窗口覆盖判定，#346**）：

- 列表条数 `< 200`：已覆盖全库，视为**窗口完整覆盖**。
- 列表条数达到 `200 条上限`：`jfox list` 默认按本地时间 ID / `created` 倒序返回最新 200 条（`created` 为本机本地时间，无时区后缀）。先确认返回列表按 `created` 降序，再将第 200 条（最旧一条）的 `created` 与本会话起始时间**统一至本地时区**比较（首选第 1 段默认 `--tz local` 输出的 `meta.first_ts_display`；若使用 `--tz utc` 或仅取 UTC `meta.first_ts` 须先换算为本地时区；若 `created` 带显式时区偏移则按 aware 时间比较）：
  - 第 200 条 `created` **严格早于**本会话起始时间 → 本会话开始前创建的笔记不可能属于本会话，视为**窗口完整覆盖**（消除成熟库恒达 200 条上限的假阳性弹窗）；
  - 第 200 条 `created` **晚于或等于**本会话起始时间，或列表未按 `created` 降序，或第 200 条 `created` 缺失/不可解析，或第 1 段降级未能取得本会话起始时间（`first_ts_display` / `first_ts` 缺失）→ **fail-closed 判定「扫描窗口未覆盖本会话起点（可能漏检）」**，不得静默新建或覆写，直接弹窗确认。

再按当前宿主的会话文件绝对路径（Antigravity 为 `transcript.jsonl`，Pi 为 `$PI_SESSION_FILE`）匹配 `session_file`：

| 结果 | 默认模式处置（#343 / #346） | 显式全手动模式处置 |
|------|------|------|
| 扫描窗口未覆盖本会话起点（达 200 条上限且可能漏检） | 判低置信度：明确提示「可能漏检」，不得静默新建或覆写，弹窗确认（有命中时提供更新 / 跳过 / 另建；0 命中时提供继续新建 / 跳过 session 笔记） | 同左 |
| 窗口完整覆盖，且 `session_file` 唯一命中（活跃） | **高置信度自动更新**：第 3.3 段改用 `jfox edit <existing_id> --content-file <path> --format json` 原地更新已有 session 笔记（不传 `--tag` 以完整保留原 `session_file` 与溯源/标签），不弹窗，并在第 4 段标注「已更新既有 session 笔记」 | 选择题工具（`ask_question` / `question`）：更新已有笔记 / 跳过 session 笔记 / 另建一条 |
| `session_file` 命中（已归档）或命中多条 | 判低置信度：弹窗三选一（更新 / 跳过 / 另建），并明确提示该笔记已归档或存在多条重复命中，绝不静默覆写 | 同左 |
| 窗口完整覆盖，且 `session_file` 未命中（含老笔记无 `session_file` 情形） | 按标题 `jfox search "Session: <topic>" --type session` 二次匹配：**0 命中**直接继续新建；**命中 ≥ 1 条（含无 `session_file`、仅凭标题唯一命中老笔记，以及命中多条或存在歧义）**均无法证实为同一会话，仍属低置信度、绝不静默覆写，弹窗三选一 | 同左 |

扫最近 200 条；仅当达 200 条上限且窗口未证明覆盖本会话起点时提示「可能漏检」并弹窗确认，绝不静默新建或覆写。

### 3.2 permanent

按名定位已安装的 `jfox-session-to-permanent` skill，读其 `SKILL.md` 并完整遵循其去重、多库显式路由、分级闸门与落库规则。不重复、不放宽其内部规则：

- **默认模式**：沿用 `jfox-session-to-permanent` 默认开启的高确信度自动放行与跨批连续推进口径（高确信度条目直接落库并入事后审计；仅当下游汇总出低确信度、冲突或路由歧义草稿时集中暂停确认一次，确认后继续第 3.3 段）。若某台机器下游尚未升级为默认开启版本，本步明确附带会话内高确信度自动放行授权以保持行为一致。
- **显式全手动模式**：明确向下游传递「逐条审阅 / 关闭自动档」口径，所有草稿走 Step 4 选择题工具（`ask_question` / `question`）逐批人工审阅后落库。

### 3.3 summary

按 `jfox-session-summary` 生成并直接写入（或按 3.1 结论原地更新）。三条硬要求：

1. **新建 session 笔记**时，写入命令必须按当前宿主带齐溯源参数与标题 `Session: <topic>`（取不到某参数时省略，不传空字符串）：
   - **Antigravity**：`--session-path "<当前会话 transcript.jsonl 绝对路径>"`、`--agent antigravity`、`--agent-model "<meta.agent_model 或当前模型>"`；
   - **Pi**：`--session-path "$PI_SESSION_FILE"`、`--agent pi-coding-agent`、`--agent-model "${PI_PROVIDER}/${PI_MODEL}"`。
   `session_file` 只在传了 `--session-path` 时存在，它是 3.1 幂等的唯一依据。
2. **更新已有活跃 session 笔记**（3.1 自动更新或用户选「更新已有笔记」）时，使用 `jfox edit <existing_id> --content-file <path> --format json`（需要时带 `--kb <target_kb>`），**不传 `--tag` 或空溯源参数**，以完整保留既有 `session_file`、`agent`、`agent_model` 与标签。
3. 若本次写入或追加了 permanent 笔记，在「完成的工作」下补一条 `- 沉淀永久笔记：<标题>（<ID>）`。

### 3.4 失败处理

| 失败点 | 行为 |
|--------|------|
| permanent 任一写入失败 | 停止链路，不写 summary；报告失败笔记与重试命令 |
| permanent 被用户全部跳过 | 继续 summary（用户全部跳过不等于失败） |
| summary 写入失败 | 报告 permanent 已写入的结果 + 错误；不重试、不静默 |
| 重复触发且用户选择「跳过」 | 跳过 summary，仍展示上次写入的笔记信息 |

## 第 4 段：收尾展示

收尾展示同时承担「事后审计面板」职责（#343），让用户一眼核对全部自动或人工写入结果并可随时可逆撤回：

```markdown
## 收尾完成

- **收尾模式**：<默认置信度驱动自动放行 / 含低置信度人工确认 / 显式全手动模式>

### 会话总结
<summary 全文>

### 本次写入与事后审计
| 类型 | 动作 | 标题 | ID | 目标库 | 方式 | 依据摘要 |
|------|------|------|----|--------|------|----------|
| session | 新增 / 更新 | Session: ... | ... | <target_kb> | 自动 | 溯源命中状态 / 摘要 |
| permanent | 新增 / 追加 | ... | ... | <target_kb> | 自动 / 人工 | S1 证据 + S2 去重 / MOC 状态 |

> **可逆撤回与调整指引**：
> - 首选可逆软删除归档：`jfox archive <ID> --kb <target_kb>`（随时可用 `jfox unarchive <ID> --kb <target_kb>` 恢复）
> - 微调正文或标题：`jfox edit <ID> --kb <target_kb>`
> - 彻底删除已自动挂载 MOC 的笔记前，先摘链再强删：`jfox moc remove-member <MOC_ID> <ID> --kb <target_kb>` → `jfox delete <ID> --kb <target_kb> --force`
> - 回查自动沉淀：`jfox list --tag auto-distilled --kb <target_kb>`

### 未完成事项
- <...>

### 下一步
<一句话>
```

## 幂等与重复触发

- 写入前必做 3.1；默认模式下扫描窗口完整覆盖本会话起点（列表 `< 200` 条，或达 200 条上限但按 `created` 降序且第 200 条 `created` 严格早于本会话本地起始时间）时，唯一命中活跃 `session_file` 自动 `jfox edit` 更新已有笔记，0 命中且标题二次匹配 0 命中直接新建；命中已归档、`session_file` 多条命中、标题二次匹配命中 ≥ 1 条（含无 `session_file` 老笔记唯一命中）、窗口未覆盖存在漏检风险，或显式全手动模式时，一律由用户选择更新、跳过或另建。
- 选「跳过」不报错，按成功收尾展示上次笔记。
- 同一会话第二次 finalize 时主线按当前客观证据重新判定，不复用上一次结论。

## 失败与降级

| 情形 | 行为 | 用户可见提示 |
|------|------|--------------|
| 会话文件路径为空（`$PI_SESSION_FILE` / `transcript.jsonl`） | 用上下文 + git 回放 | `旅程回放降级：未找到会话文件` |
| 文件不存在 / 为空 / 0 条有效消息 | 同上 | 同上 |
| `python3` 或脚本不可用 | 用上下文回放 | `旅程回放降级：脚本不可用` |
| `jfox kb current` 失败 | 第 0 段停止 | 初始化指引 |
| 缺任一 jfox skill | 第 0 段停止 | 安装指引 |

## 与两个 jfox skill 的边界

- 本技能只决定「何时调用、以什么顺序调用、失败怎么办」，不复制它们的去重阈值、审阅交互或写入格式。
- `jfox-session-to-permanent` 记现状（事实 / 决策 / 文件位置），`jfox-session-summary` 记行为历史（做了什么）；两者都写，顺序不可颠倒。
