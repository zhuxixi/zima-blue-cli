---
name: spec-cross-review
description: |
  对 github-issue-driven 步 4 产出的 spec / 根因报告草稿做交叉复核：草稿落盘后自动进入，
  preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed，
  派发 fresh-context 的 spec-reviewer subagent 逐轮复核，起草者逐条修订，全自动循环至收敛
  （无真缺口）或轮次上限；撞车且未开启自动改选时 preflight 处有一次候选确认停点。

  Use when: 步 4 草稿完成自动进入；或显式触发做 state 重建 / 中断恢复 / 显式降级复核。

  触发词: "spec-cross-review", "复核 spec", "spec 交叉复核"
---

# Spec Cross Review

步 4 的内嵌复核环节：复核者是 fresh-context 的 `spec-reviewer` subagent，父 session（起草者）
逐轮编排并统一写留痕。异构配置下循环全自动跑到收敛；撞车且未开启自动改选时，
preflight 处有一次候选确认停点。本 skill 只审设计文档，不碰代码 CR（步 8/9 原样）。

## 触发与前置

- **步 4 自动进入**：spec / 根因报告草稿落盘（含 `Drafted:` 行）后，直接进入下方 preflight →
  每轮编排，不等用户说触发词。
- 显式触发词（`spec-cross-review` / 中文自然语言）保留为边界情况入口：state 重建、
  中断恢复、显式降级复核。自然语言触发且会话没有 issue 上下文时：要求用户给出 issue 编号。
- 前置：草稿头部含起草记录行，格式固定为
  `Drafted: <provider>/<model> (selected) · <provider>/<model> (physical) @ <ISO8601>`；
  每次修订追加同格式的 `Revised:` 行。缺该行：询问用户起草模型；答「未知」则停在
  preflight 前，不得自动降级。
- 留痕目录：`~/.github-issue-driven/<owner>/<repo>/issue-<N>/`；轮次文件与 state 放其
  `research/` 下。

## Preflight 门禁（循环开始前，一次）

1. 读草稿头 `Drafted:` / 最近一条 `Revised:` → 起草模型（selected + physical）。
2. 调 `subagent({action:"models", agent:"spec-reviewer"})` → 评审者 effective model / source /
   override file / current session model。**该查询不返回可用模型集合**，候选取数见「撞车改选」。
3. 异构判定：effective model 与 selected / physical 均不相等 → 异构，直接进入循环
   （`Mode: cross-model (preflight verified)`），**不做候选取数**。相等 → 进第 4 步。
   effective model 为 `(unresolved)` / 空，或起草记录缺失 → 视同无法证明异构，**fail-closed**。
4. 撞车 → 按「撞车改选」小节计算候选。
5. 候选 `status=ok`：A 档列候选等一行确认；B 档自动取排序第一并披露。
   `status=empty` / `unprovable` → **fail-closed**，输出部署指引（见「部署前置」）。
6. 选定后每轮派发**显式**传同一个 `model`，不得轮间重挑。
7. 事后审计：每轮报告头记录 child run 的 `model`（来自 run 产物）与主会话该轮 physical
   （`PI_SESSION_FILE` JSONL 最后一条 assistant message 的 `model`）。撞真身则 `Mode` 记
   `cross-model (post-hoc same-physical)`，该轮按降级轮对待。`PI_SESSION_FILE` 读不到时
   报告头 physical 记 `(unavailable, ephemeral session)`，本轮跳过撞真身判定并注明。

## 撞车改选（候选计算与披露）

撞车时不再只报错，而是从**生效 allow 集合内**确定性地算出候选。计算交给 skill 自带的
确定性脚本 `scripts/pick_reviewer_model.py`，本节只负责取数、调用与披露。

### 取数（两步，缺一不可）

1. **registry**：用 codemode 的 `models.getAvailableOfType("chat")` 取 **live registry** 全量，
   把结果数组写到 `<issue 目录>/research/registry-snapshot.json`（父是唯一写者）。
   **只有这条路径带 `thinkingLevelMap`**，能机检 `max` 档；`{action:"models"}`（不带 agent）
   虽也列 registry 但会截断且无 thinking 信息，**不得用作候选数据源**。
   磁盘模型快照文件同样**不得用作数据源**——它可与 live registry 分叉。
   codemode 不可用 → `registry-unavailable` → fail-closed，并提示启用 codemode。
2. **allow**：读 `{action:"models", agent:"spec-reviewer"}` 返回的 `Override file` 路径指向的
   settings 文件；若目标仓存在项目级 `.pi/settings.json` 且含 `subagents.modelScope`，
   项目级**整块替换**用户级。该字段缺失（复核者无 override）→ `settings-unlocatable` → fail-closed。

### 调用

```bash
python3 <skill 目录>/scripts/pick_reviewer_model.py \
  --registry <issue 目录>/research/registry-snapshot.json \
  --settings <Override file 路径> \
  [--project-settings <repo>/.pi/settings.json] \
  --drafter-selected <provider>/<model> --drafter-physical <provider>/<model> \
  --parent-model <provider>/<model> [--limit 3]
```

stdout 恰一个 JSON object：`status`（`ok` / `empty` / `unprovable`）、`reason`、`allowSource`、
`allowEffective`、`scopedIds`、`candidates`、`excluded`。父按 `status` 分支，不按退出码分支。

### 过滤链（脚本内固化，不得在文档侧另立口径）

registry 可解析 → allow 展开后命中（`scoped` / `inherit` 按 pi 语义展开）→ provider 与起草者不同
**且** model id 不同（归一化后比较，同 id 跨渠道判为同模型）→ `thinkingLevelMap.max` 存在
→ **成本升序**（`cost.input + cost.output`，同价按 `provider/id` 字典序，成本未知排最后）取 ≤3。

### A 档（默认）与 B 档（自动）

- **A 档**：列出候选表（model / 单价 / 上下文 / `max`），停在一行确认，用户回复序号后继续。
- **B 档**：自动取排序第一，输出以下披露行（逐字钉死，含 `costSum` 与单价）后**不停顿**：

  [spec-cross-review] 自动改选：<provider/id>；costSum=<costSum>；costInput=<costInput>；costOutput=<costOutput>；Allow source=<allowSource>。

  触发条件二选一：环境变量 `PI_SPEC_REVIEW_AUTO_PICK=1`，或本 issue `authorization.md` 的
  `Gate: auto`。本节只**读** `Gate:`，不写不改。

### 披露与失败

报告头必须写 `Dispatched model` / `Pick` / `Pick cost` / `Allow source`
（见 `references/report-template.md`）。
改选后派发仍被 `modelScope` 拒 → 停循环、回显拒绝原文、**不自动换下一个候选重试**。
候选计算脚本异常或输出不合契约 → 按派发失败处理：停循环 + 留痕 + 报错，不手写兜底、不静默重派。

## 每轮编排（父逐轮，至收敛或上限）

1. 父算被审版本 `sha256sum <spec 绝对路径>`，按 `references/dispatch-contract.md` 渲染任务
   （注入变量 + 从 `references/checklist.md` 读盘注入五视角清单全文），读取并解析
   `references/output-schema.json`，将同一 JSON object 传给 `options.outputSchema`，派发
   `spec-reviewer`（cwd 为目标仓库），等待 native 完成通知，不轮询。
2. child 核对 hash 一致 → 从磁盘重读 spec + 真实代码 + 仓约定 → 五视角全过 →
   返回结构化报告（`references/output-schema.json`）。
3. 父裁定：真缺口 = 0 → 收敛轮；> 0 → 父逐条处置（接受并改 / 部分接受并说明边界 /
   拒绝并给证据），改 spec、写修订摘要，开第 k+1 轮。
4. 每轮结束输出一行进度，不停下：

   [spec-cross-review] 第 <k> 轮完成：复核者 <effective-model> (fresh)，真缺口 <N>、细化 <M>，报告 <绝对路径>。

5. 收敛后输出并进入 ⏸（`auto` 档不停，见 github-issue-driven「授权与档位」节）：

   [spec-cross-review] 收敛：第 <k> 轮无真缺口。待用户确认设计后进入步 5（worktree）。

## 写入归属（父是唯一写者）

- child 的 tools 不含 write/edit，报告以结构化输出返回。
- 父写轮次报告第 1–4 段 + 末尾附 child 结构化输出 verbatim JSON、追加第 5 段修订摘要、
  更新 state 索引、发 issue 评论。任何人可对账正文与 verbatim JSON。
- state 是轮次 k 的唯一权威来源；缺失/矛盾时按轮次文件重建并回写（含「已拒绝裁定」清单，见边界情况）。
- 报告落盘失败：停循环、报错、不重派。

## 发现分级

- 三档：`真缺口`（阻塞，必须修订）/ `细化`（应修订）/ `核对通过`。
- 编号：`R<轮次>-G<n>` / `R<轮次>-D<n>` / `R<轮次>-P<n>`。
- 每条发现：级别、定位、为什么是问题、建议修订、若不复核会在实现阶段付出什么代价。
- 给不出定位的降级为「待证」，不计入真缺口。
- 五个复核视角（每轮全过，清单全文由父从 `references/checklist.md` 读盘注入）：
  ① 验收矩阵完备性 ② 可测性拆分可实现性 + 触发时序 ③ 部署/执行路径真实性
  ④ 契约与边界 ⑤ 命令与命名可追溯。

## 收敛与轮次上限

- 判定时点：每轮复核回收后。真缺口 = 0 → 收敛轮（细化项改完即进 ⏸（`auto` 档不停））；> 0 → 修订后开下一轮。
- 默认上限 4 轮；用户可在当轮明确提高（记录在 state 与 issue 评论）。
- 到达上限仍有真缺口：停止循环，如实交用户决定（继续 / 降级接受 / 改设计），
  不允许自动继续或假装收敛。
- 修订处置：父对每条发现三选一——接受并改 / 部分接受并说明边界 / 拒绝并给证据；
  全部写入当轮修订摘要。真缺口不得静默跳过；用户明确说跳过时记录「用户决定跳过」及理由。
- **拒绝的生命周期**：被「拒绝并给证据」的发现不进 state 的 Open findings（已裁定闭环），
  记入 state 索引的「已拒绝裁定」清单，并每轮随 `<PREV_OPEN_FINDINGS>` 注入（编号 +
  一句话证据 + 轮次）；child 只有在握有拒绝证据未覆盖的新证据时才可重报，且重报必须写明新证据。
- **防空转终止**：若本轮全部新真缺口都是对已裁定拒绝项的无新证据重报，停止循环并如实
  交用户决定（这是起草者与复核者的真实分歧，循环无法收敛）——与到达上限同等处置。

## 降级（同模型）

- 默认无降级路径：preflight fail-closed 保证循环只在异构配置下启动。候选改选**不是降级**——
  改选后仍是异构 fresh-context 复核；降级仅指用户明确回复「降级复核」的同会话形态。
- 用户显式要求同模型复核：停在派发前，输出定稿提示并等待：

  [spec-cross-review] 当前模型 <provider>/<model> 与起草/修订记录相同（记录：<provider>/<model>）。
  请切到异构模型后重新触发；若确定用当前模型降级复核，请明确回复「降级复核」。

  仅在用户明确回复「降级复核」后继续；报告头写 `Mode: degraded (same-model, user-confirmed)`，
  并强制加码对照三类材料（真实代码与测试核到行 / 仓约定文档 / 验收矩阵与可测性拆分）。
  降级形态下复核改为**同会话**执行（不派发）——隔离与只读均退回纪律，报告头如实标注。

## 失败处理

| 失败 | 处置 |
|---|---|
| `spec-reviewer` 未注册 / 无法解析 | preflight 报错，给出部署指引，不进循环 |
| `modelScope` 拒绝（preflight 或运行期） | 停循环，输出报错形态与当前 allow 实况，交用户处置 |
| `output-schema.json` 缺失、JSON 不可解析或结构契约测试失败 | 停循环 + 留痕 + 报错；不手写兜底、不静默重派 |
| 派发失败 / 超时 / 结构化输出缺失或不合 schema | 停循环 + 留痕（原因写 state 与 issue 评论）+ 报错；不静默重派 |
| hash 不匹配（child 复核不一致 / 父回收时与派发时不一致） | 停下要求对齐，不审来历不明的版本 |
| 报告落盘失败 | 停循环、报错、不重派（防重复扣费） |
| registry 取数不可用（codemode 未启用 / 快照缺失或不可解析） | 停循环，`registry-unavailable`，输出启用 codemode 指引，不进循环、不降级到截断路径 |
| settings 定位不到 / 不可解析 | 停循环，`settings-unlocatable` / `settings-unreadable`，输出部署前置指引，不猜 allow |
| 候选计算脚本异常或输出不合契约 | 按派发失败处理：停循环 + 留痕 + 报错，不手写兜底、不静默重派 |

## 留痕纪律

```
~/.github-issue-driven/<owner>/<repo>/issue-<N>/
├── spec.md
└── research/
    ├── spec-cross-review-state.md
    ├── spec-review-round-1.md
    └── spec-review-round-2.md
```

- 轮次报告五段与模板见 `references/report-template.md`。报告头：
  `Round k` / `Reviewer: spec-reviewer (<effective-model>) (selected) · <run-model> (physical from run artifact) (fresh context)` /
  `Drafter:` / `Parent physical:` / `Reviewed spec sha256:` / `Dispatched model:` / `Pick:` /
  `Pick cost:` / `Allow source:` / `Mode:` / 时间戳。
  `Mode:` 取值：`cross-model (preflight verified)` / `cross-model (post-hoc same-physical)` /
  `degraded (same-model, user-confirmed)` / `cross-model (candidate-picked, user-confirmed)` /
  `cross-model (candidate-picked, auto)`。
- sha256 口径：`sha256sum <spec 绝对路径>`（字节流原样）；哈希只记在轮次文件与 state，
  不写回被计算的文件自身。
- issue 评论：每轮一条（复核者模型、轮次、真缺口/细化计数、报告路径），收敛时追加汇总。

## 保证边界

1. preflight 证明的是「解析时异构」，不是「运行中不切换」——运行中模型固定依赖
   pi-subagents ≥0.68 已移除运行中模型切换（fallbackModels 删除），此结论依赖版本行为。
2. child 无 write/edit 是机制保证；**但 child 仍有 bash**（可执行任意命令），「只读」部分
   仍靠纪律。缓解：父侧 sha256 对账能发现 child 改过 spec（hash 不一致即停）。
3. 父是唯一起草者与唯一写者，存在「弱化不利发现」的动机风险——缓解：报告末尾附
   verbatim JSON，正文与原文可对账。
4. run 产物的模型字段是证据链，其保留期与清理策略未核实。
5. 全自动循环无人值守的成本披露按路径区分：异构快路径不改选、不输出候选成本行；A 档在
   候选确认停点的候选表内披露单价；B 档在自动改选披露行内载明 `costSum` 与单价；
   每轮进度行保持不变。B 档不停顿由自动档触发条件（`PI_SPEC_REVIEW_AUTO_PICK` /
   `Gate: auto`）显式开启，是与用户明确确认的选择。
6. 契约测试只锁文档契约；语义质量与真实可用性由 U1/U2 试点兜底。

## 部署前置

1. **先放行白名单**：把复核者模型写进用户级 settings.json 的 `subagents.modelScope.allow`。
   `modelScope` 为 `enforce + strict` 时这是必做前置，不是可选加固——漏了会在派发前被拒。
2. **再钉模型**：在 `subagent({action:"models", agent:"spec-reviewer"})` 返回的 **Override file**
   路径（用户级 settings.json）的 `subagents` 块中设置
   `"agentOverrides": {"spec-reviewer": {"model": "<provider>/<model>"}}`——选一个与常用
   起草模型异构的模型。
3. **复核者模型必须支持 `max` 思考档**：profile 的 `thinking: max` 是硬要求；所选模型的
   `thinkingLevelMap` 若不含 `max`，会被静默钳到低档而非报错——复核质量静默下降，
   故候选必须机检 `max`。可选加固：`subagents.modelScope.agents.spec-reviewer.allow` 钉同一模型。
4. 核实生效：再次 `subagent({action:"models", agent:"spec-reviewer"})`，同时确认 Effective
   model 与起草模型不同、Thinking 为 `max`。
5. 「未注册 / 无法解析」排查：profile 随包经 `package.json` 的 `pi.subagents.agents` 注册
   （`./pi/agents`）。未注册通常是 pi-subagents 版本过旧（需 ≥0.76）或包安装过期——
   重新安装 / 升级包后重试 `{action:"models"}`。
6. **候选为空**：按本节配置 allow / `enabledModels` 后重新触发（改 allow 即改候选池）；
   不自动降级、不放宽 allow。
7. **取数依赖 codemode**（opt-in 工具）：需 `defaultTools` 含 `+codemode`（见 pi
   `docs/cli.md`「Enable codemode」）；未启用则每次撞车都返回 `registry-unavailable` 且
   fail-closed。

## 边界情况

见 `references/edge-cases.md`。

## 收敛后的交接（Plannotator）

本 skill 只输出收敛行，不调用 Plannotator。收敛后的 ⏸ 由 github-issue-driven「设计评审（Plannotator）」节承接：
`stepwise` / `design-only` 档用 `plannotator` 工具打开 spec 草稿让用户批注 / 批准（降级时为纯文本 ⏸），
`auto` 档不停、不打开。用户批注导致的修订**不回到本 skill 的复核循环**（用户即终审）。
