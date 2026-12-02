# spec — spec-cross-review preflight 撞车时从允许集合内改选异构模型（issue #284）

Drafted: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-11-30T08:10:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-11-30T08:28:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-11-30T08:51:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T07:50:00+08:00
Revised: qwen-token-plan-individual-cn/qwen4-max (selected) · qwen-token-plan-individual-cn/qwen4-max (physical) @ 2026-12-01T07:58:00+08:00

- Issue: https://github.com/zhuxixi/zima-blue-cli/issues/284
- 授权：`Gate: auto`（`~/.github-issue-driven/zhuxixi/zima-blue-cli/issue-284/authorization.md`）
- 调研留痕：`research/01-candidate-source.md` / `02-contract-constraints.md` / `03-history-and-notes.md`
- 排序口径：成本升序（用户 2026-11-30 08:07 默认认可，未反对）

## 1. 问题与调研修正

现状 preflight（`pi/spec-cross-review/SKILL.md:32-45`）在复核者 effective model 与草稿
`Drafted:`/`Revised:` 记录的 selected/physical 任一相等时直接 fail-closed，把「挑一个异构模型」
的成本转嫁用户。复核者 effective model 来自用户级 `agentOverrides.spec-reviewer.model`——一个固定值，
主力模型单一的用户撞车概率高。

调研修正了 issue 正文的三处认知，设计必须按修正后的事实走：

| # | issue 正文的说法 | 实测事实 | 依据 |
|---|---|---|---|
| M1 | 「可用模型集合在第 2 步已经拿到了」 | 带 agent 的 `{action:"models"}` 只回 6 个字段，registry 段被 `if (!requestedAgent)` 挡住 | `pi-subagents/src/agents/agent-management.js:1148-1168` vs `:1185-1197` |
| M2 | allow 是可直接 glob 匹配的模型名列表 | 本机 `allow = ["scoped"]`，是保留字面量，不展开则候选恒空 | live settings；`src/runs/shared/model-scope.js:61-69` |
| M3 | 「provider 与起草者不同」即异构 | 同 model id 跨 provider 是同一个模型（本机 registry 有三个 provider 提供 `glm-5.3`） | codemode registry 实测 |

另有一条 issue 未提的约束：`modelScope` 的存在理由是**成本闸门**（JFox 成本控制 ADR 笔记），
自动改选必须成本可见、默认挑最便宜的合格候选。

**R1-G2 更正（第 1 轮复核拦下）**：撞车场景（drafter selected 与 physical **均为复核者模型**
`zai-coding-cn/glm-5.3`）下，按 §3.3–§3.4 过滤链在本机 scoped 集内产出的是 **3 个**候选，不是 2 个：
`qwen-token-plan-individual-cn/qwen4-max`（costSum 0，套餐档）、`deepseek/deepseek-flash`（1.5）、
`kimi-coding/k3.1-pro`（12.0）。调研 01 E5 的「2 个」漏算了 qwen4-max（其 provider 与 id 均与起草者不同），
已在该留档文件追加更正段。成本升序下排第一的是 0 成本套餐档模型——这是 §3.5 口径的预期结果，不是缺陷。

**R2-G2 再核对（第 2 轮复核提出磁盘缓存反证，起草者部分接受）**：复核者据磁盘
`models-store.json` 的 `qwen4-max` 条目（`thinkingLevelMap.max = null`）主张应排除它、候选改回 2 个。
起草者用 **live registry 三个独立 API**（`getAvailableOfType` / `getModelsOfType` / `getModelOfType`）
复测，三者一致返回 `max: "max"`（全档支持）。**磁盘缓存与 live registry 在本机确实分叉**，
而派发解析用的是 live registry（`ctx.modelRegistry.getAvailable()`）——故 A7 保持 3 个候选，
该拒绝已记入 state 的「已拒绝裁定」。但复核者的另两点成立并已接受：
（a）**不支持的思考档是静默钳位，不是启动失败**（见 §3.1 更正）；
（b）**必须显式声明数据源权威性与磁盘分叉风险**（见 §7 R8）。

## 2. 目标与非目标

### 目标

- G1 撞车时计算候选：在生效 allow 内、与起草者**真异构**、支持 `max` 思考档，按成本升序取 ≤3。
- G2 A 档（默认）：列出候选（含价格/上下文/max），要求用户一行确认后继续。
- G3 B 档（自动）：自动取排序第一，报告头披露选择方式与代价，不停顿。
- G4 候选为空或取数不可证 → **保留现有 fail-closed 语义 + 现有部署指引**。
- G5 选定后每轮派发**显式**传 `model`，轮次之间不重挑（复核者身份稳定）。
- G6 现有「用户显式要求同模型降级复核」路径不受影响。

### 非目标

- N1 不改 `pi/agents/spec-reviewer.md`（契约测试禁 `model:` 字段）。
- N2 不写用户 settings（不自动改 `allow` / `agentOverrides`）——只读。
- N3 不改 child 的 `references/output-schema.json`（契约测试禁 `mode` 属性）。
- N4 不动 pinned 进度行与收敛行字面量。
- N5 不做「模型家族」映射表（无权威数据源，且会退化成硬编码模型名，触 `BANNED_LITERALS`）。
- N6 不顺带改 #271（部署前置顺序）范围，不动 `zima-blue-cli-mdbot/` 镜像副本。
- N7 不重实现 pi 的模糊模型匹配（registry 条目已是解析后的精确 `provider/id`）。

## 3. 架构：确定性脚本 + skill 编排

**决策：候选计算落成 skill 自带的确定性 Python 脚本，SKILL.md 只做编排。**

依据是同仓 `pi/github-code-review-batch/` 的既有范式：skill 目录下有 `scripts/`（10 个 `.py`），
SKILL.md 明写「确定性逻辑在 scripts/」，多数脚本有专属单测（`tests/unit/test_cr_batch_*.py` 共 9 个文件；
`compress_diff` / `build_review_body` / `render_status_report` 无同名专属测试）。
`package.json` 的 `pi.skills: ["./pi"]` 会随包分发脚本。纯文档改动只能靠字符串断言，
证明力不足以支撑「候选过滤链正确」这类行为验收。

### 3.1 数据流

```
父 session（起草者）
  ├─ 1. 读 spec 头 → drafter selected / physical
  ├─ 2. subagent({action:"models", agent:"spec-reviewer"})
  │      → effective model / Source / Override file / Current session model
  ├─ 3. 异构？ ── 是 ─→ 直接进循环（Mode: preflight verified），不取数
  │      └─ 否（撞车）↓
  ├─ 4. codemode: models.getAvailableOfType("chat")
  │      → 写 <issue目录>/research/registry-snapshot.json（父写，唯一写者）
  ├─ 5. python3 <skill>/scripts/pick_reviewer_model.py
  │      --registry <snapshot> --settings <Override file 路径>
  │      [--project-settings <repo>/.pi/settings.json]
  │      --drafter-selected X --drafter-physical Y --parent-model Z [--limit 3]
  │      → stdout JSON（status / candidates / allowEffective / excluded / reason）
  ├─ 6. status=ok  → A 档列候选等一行确认 / B 档自动取第一
  │      status=empty|unprovable → fail-closed + 部署指引
  └─ 7. 每轮派发显式传 model=<选定>；run artifact steps[0].model 事后审计
```

**取数路径决策：registry 只走 codemode `models.getAvailableOfType("chat")`。**
另一条 `{action:"models"}`（不带 agent）虽也列 registry，但源码 `slice(0, 80)` 截断
（本机 85 个模型必然截断），且**不带 `thinkingLevelMap`**，无法机检 `max` 档。
codemode 不可用 → `status=unprovable` → fail-closed，不降级到路径 A。

**数据源权威性（R2-G2 新增保证边界）**：live registry 是唯一权威源，因为派发解析读的就是它
（`agent-management.js:1107` 的 `ctx.modelRegistry.getAvailable()`）。磁盘 `models-store.json` 是落盘快照，
**可与 live 分叉**（本机实测：`qwen4-max` 磁盘 `max=null`、live `max="max"`），且只覆盖部分 provider
（调研 01 E7）——**不得用作候选数据源**。

**`max` 过滤的真实理由更正（R2-G2）**：原写「漏检会在 child 启动前派发失败」**不准确**。
pi-subagents 的 `getSupportedThinkingLevels`（`src/shared/model-info.js:87-101`，`mapped === null` 判不支持）
只用于 watchdog / profiles / admin 三处，**不在派发路径上**；启动前硬失败只来自 `subagents.maxThinking` 天花板。
模型不支持的档位会被下游 **静默钳到低档**（如 `max` → `xhigh`）。
故 `max` 过滤是**复核质量护栏**（防止静默降级而不自知），不是防启动失败；
U2 通过标准相应增加「child 实际思考档为 `max`、未被钳位」的核对。

### 3.2 脚本契约

路径：`pi/spec-cross-review/scripts/pick_reviewer_model.py`（snake_case，与同仓 sibling 脚本一致；
Python 模块可导入性优先于全局 kebab-case 偏好）。

CLI：

```
python3 pick_reviewer_model.py
  --registry <path>              # 必填，codemode 快照 JSON（数组）
  --settings <path>              # 必填，用户级 settings（来自 Override file）
  [--project-settings <path>]    # 可选，<repo>/.pi/settings.json
  --drafter-selected <p/id>      # 必填
  --drafter-physical <p/id>      # 必填
  --parent-model <p/id>          # 必填，当前会话模型
  [--limit N]                    # 默认 3
```

stdout 恰一个 JSON object：

```json
{
  "status": "ok | empty | unprovable",
  "reason": "<机器可读原因码>",
  "allowSource": "<生效 settings 路径，或 (unenforced)>",
  "allowEffective": ["<展开后的模式>"],
  "scopedIds": ["<provider/id>"],
  "candidates": [
    {"model": "<provider/id>", "costInput": 0.3, "costOutput": 1.2,
     "costSum": 1.5, "contextWindow": 1000000, "max": "max"}
  ],
  "excluded": {"outOfScope": 0, "sameProvider": 0, "sameId": 0, "noMax": 0}
}
```

原因码（封闭集合）：

| status | reason | 含义 |
|---|---|---|
| ok | `ok` | 有 ≥1 候选 |
| empty | `no-heterogeneous-candidate` | allow 内无真异构且支持 max 的模型 |
| empty | `scoped-degraded-to-inherit` | allow（全局闸或 agent 闸任一生效方）含 `scoped` 但 scoped 集为空 → 退化为 inherit（= 起草者） |
| unprovable | `registry-unavailable` | 快照缺失/不可解析/为空数组 |
| unprovable | `settings-unlocatable` | `--settings` 路径不存在（Override file 缺失） |
| unprovable | `settings-unreadable` | settings 存在但 JSON 不可解析 |
| unprovable | `parent-model-missing` | `--parent-model` 空 → 保留字面量无法展开 |
| unprovable | `drafter-record-missing` | selected/physical 任一为空 |
| unprovable | `scoped-pattern-unsupported` | `enabledModels` 含本脚本不重实现的 minimatch 元字符（见 §3.3.6） |

退出码：`ok` → 0；`empty` → 0（正常判定，非错误）；`unprovable` → 0（判定结果由 JSON 承载）；
参数错误 / 未捕获异常 → 非 0。父按 `status` 分支，不按退出码分支。

### 3.3 生效 allow 的解析口径（与 pi 语义对齐）

1. **项目级整块替换用户级**：`--project-settings` 存在且含 `subagents.modelScope` → 用它，
   否则用 `--settings` 的。`allowSource` 记录实际取用的文件路径。
   （项目信任状态读不到 → 见 §6 风险 R3，派发拒绝是兜底。）
2. **enforce 决定是否生效**：`modelScope.enforce != true` → 全局 allow 不生效（候选池 = registry 全集）。
   `agents["spec-reviewer"]` 存在时，其 `enforce` 缺省继承全局；两道闸**都必须过**，agent 规则不能放宽全局。
3. **`strict` 不参与候选过滤**：本方案每轮**显式**传 `model`，而显式传入的越界模型无论 strict 与否
   都是硬错误（`model-scope.js:46`：`source === "explicit" || scope.strict === true` → error）。
   故候选必须过 allow，与 strict 取值无关。
4. **保留字面量展开**（镜像 `model-scope.js:61-69`）：
   - `inherit` → `[parent_model]`
   - `scoped` → `scopedIds` 非空时取之；为空时 → `[parent_model]`
   - `parent_model` 缺失 → 字面量保留 → `status=unprovable` / `parent-model-missing`
5. **glob 匹配口径**（镜像 `model-scope.js:19-23`）：全串锚定、**大小写不敏感**，匹配对象是**未归一化**的
   `provider/id`（去掉已知思考档后缀）。**转义集精确钉死为 `.+^${}()|[]\`**（源码
   `pattern.replace(/[.+^${}()|[\]\\]/g, "\\$&").replace(/\*/g, ".*")`），**不含 `?`**——
   `?` 以正则量词语义原样通过（R2-D2）。实现不得自行把 `?` 加进转义集，否则与 pi 执法口径分叉。
   ⚠ 这里**不做**点/下划线归一化——allow 里的 `glm-5.3` 必须字面匹配 `glm-5.3`。
6. **scopedIds 重建**（pi `docs/extensions.md:1220` 的 `ctx.scopedModels` 口径）：
   用 `enabledModels` 的模式匹配 registry；模式尾部的 `:<level>` 思考档后缀先剥离。
   `enabledModels` 缺失/为空/无命中 → `scopedIds = []`。

   匹配口径钉死在 pi 源码（`dist/core/model-resolver.js:268-269`）：
   ```js
   matches = models.filter((m) => minimatch(`${m.provider}/${m.id}`, globPattern, { nocase: true }) ||
       minimatch(m.id, globPattern, { nocase: true }));
   ```
   即：**大小写不敏感**（`nocase: true`），且**每个模式同时尝试两条匹配臂**——
   完整 `provider/id` **或**裸 id 段，任一命中即算命中；**不是**按「模式含不含 `/`」选一条臂。
   后果：qualified 模式也能命中含 `/` 的叶子 id（openrouter 式 id，如模式 `openai/*` 命中
   registry 条目 `prov/openai/gpt-x` 的叶子臂），模式与 registry 大小写不同也能命中。

   ⚠ **匹配器分叉（R1-D3）**：pi 这里用的是 **minimatch**，与 §3.3.5 的 allow glob **不是同一个匹配器**。
   差异：minimatch 的 `*` **不跨 `/`**，且支持 `?` / `[]` / `{}` / `**` 等元字符；
   pi-subagents 的 allow glob 只有 `*` 特殊、`*` 跨 `/`。两者都大小写不敏感、全串锚定，
   故仍必须**分开实现两个匹配函数**：
   - `glob_match_scope(pattern, text)`：allow 用，`*` → `.*`（跨 `/`），大小写不敏感（镜像 `model-scope.js:19-23`）。
   - `glob_match_scoped(pattern, text)`：`enabledModels` 用，`*` → `[^/]*`（不跨 `/`），
     大小写不敏感（`model-resolver.js:268-269` 的 `nocase: true`）。
   `resolve_scoped_ids` 对每个模式**双臂**尝试：
   `glob_match_scoped(pattern, full_id)` OR `glob_match_scoped(pattern, leaf_id)`。

   **保守边界**：`enabledModels` 的模式若含 `*` 以外的 minimatch 元字符
   （`?` `[` `]` `{` `}` `!` `+` `@` `(` `)` `|`）或含 `**`，本脚本不重实现 minimatch，
   直接返回 `status=unprovable` / `reason=scoped-pattern-unsupported`，交用户处置。
   漂移方向：支持范围内本口径与 minimatch 一致；不支持的模式一律 fail-closed，不猜。

### 3.4 异构判定口径（与 allow 匹配**不同**的归一化）

候选与起草者比较时，对 provider 段与 id 段分别做 **pi 的 `normalizeModelSegment` 归一化**
（`model-resolution.js:68-74`：小写 → `[._]+` 替换为 `-` → 折叠连续 `-` → 去首尾 `-`），
再剥离尾部日期戳（`:82-90`：`-YYYY-MM-DD` 与 `-YYYYMMDD` 两种形态，且日期需合理）。

判定：`candidate.provider != drafter.provider` **且** `candidate.id != drafter.id`，
对 drafter 的 **selected 与 physical 两条记录都要成立**。

**为什么两套归一化并存**：allow 匹配是 pi 的**字面 glob**（不归一化），异构判定要防
`glm-5.3` / `glm-5-3` / `glm-5.3-20251001` 这类**同模型不同写法**被误判为异构。
两者目的不同，口径必须分开实现、分开测，不得共用一个 normalize 函数。

### 3.5 排序口径

排序键三元组：`(cost 是否已知, costSum 升序, fullId 字典序升序)`。
`costSum = cost.input + cost.output`；`cost` 缺失或字段非数值 → 视为未知，排在所有已知成本之后。
`0` 是合法成本（套餐档），不视为缺失。取前 `limit`（默认 3）。
**预期后果**：0 成本套餐档模型会排在按量计费模型之前——这是口径的预期结果（边际成本最低），
报告头必须把 `costSum` 与单价一并披露，让用户看得见自动挑了谁、代价多少。

理由：`modelScope` 是成本闸门，自动模式默认挑最便宜的合格候选最不容易违背用户设白名单的初衷；
价格是 catalog 客观字段，排序确定、可单测。异构性下限已由 §3.4 保证，不需要家族映射表。

### 3.6 自动档触发条件

`auto-pick` 生效当且仅当：**环境变量 `PI_SPEC_REVIEW_AUTO_PICK=1`** 或
**本 issue 的 `authorization.md` 的 `Gate: auto`**。否则走 A 档（列候选等一行确认）。

理由：preflight 属于步 4 内部，`github-issue-driven` 的 `auto` 档语义就是「步 4 设计 gate 不停」，
若模型选择仍强制确认，`auto` 档会在此处意外停顿，与档位承诺矛盾。环境变量保留给
`stepwise` / `design-only` 档下也想自动的场景。显式触发 spec-cross-review 且无 issue 上下文时
读不到 authorization → 按 `stepwise` → A 档。

**边界**：本节只**读** `Gate:`，不写不改（遵守「单点许可不升档」）。

## 4. 文档改动契约

### 4.1 `pi/spec-cross-review/SKILL.md`

- `## Preflight 门禁` 重写为 7 步（§3.1 数据流的文字版），保留 `fail-closed` / `agentOverrides` /
  `spec-reviewer` 字样（`test_preflight_markers`）。
- 新增小节 `## 撞车改选（候选计算与披露）`，承载脚本调用契约、A/B 档分支、候选表格式。
  （新增小节允许；`REQUIRED_SECTIONS` 的 11 个标题一个不删。）
- `## 降级` 节补一句：**候选改选不是降级**——改选后仍是异构 fresh-context 复核；
  降级仅指用户明确回复「降级复核」的同会话形态。保留 pinned 降级提示两行逐字不变。
- `## 部署前置` 补两条：
  （a）**候选为空**时按本节配置 allow / `enabledModels` 后重新触发；
  （b）**取数依赖 codemode**（opt-in 工具，需 `defaultTools` 含 `+codemode`，见 pi `docs/cli.md`「Enable codemode」）；
  未启用则每次撞车都返回 `registry-unavailable` 并 fail-closed，指引里必须写明如何启用（R1-D5）。
- **部署前置第 3 条的机制表述更正（R2-G2，明列为本 issue 范围内）**：现文「所选模型的
  thinkingLevelMap 若不含 `max`，派发会在 child 启动前失败」不成立（§3.1 已核实：静默钳位）。
  改为「所选模型的 `thinkingLevelMap` 若不含 `max`，会被静默钳到低档而非报错——复核质量静默下降，
  故候选必须机检 `max`」。
  ⚠ **替换句必须保留 `thinkingLevelMap` 字样（R3-G1）**：该词在 `pi/spec-cross-review/SKILL.md`
  全文件**唯一出现于 :164**（部署前置节内），而 `test_deploy_prerequisite_requires_max_thinking`
  （`tests/unit/test_spec_cross_review_contracts.py:267-272`）断言该节必须同时含「必须支持 `max`」
  与 `thinkingLevelMap`。丢词则 A8 必红——这是第 4 个钉锚测试，已纳入 §4.5 保留清单。
  该句是本 issue `max` 过滤的直接依据，故纳入范围；**不动 #271 的白名单顺序部分**。
- 开头自述段与 frontmatter 描述同步修订（R1-D1a）：现文「循环全自动跑到收敛，人只在收敛后的 ⏸ 出现」
  （**位置：首个 `##` 之前的导语段，SKILL.md:15-17**）在 A 档下失真，改为
  「异构配置下全自动跑到收敛；撞车且未开启自动改选时，preflight 处有一次候选确认停点」。
  ⚠ 该句被第三个契约测试钉死，同步方案见 §4.6（R2-G1）。
- **frontmatter `description` 的括注同步（R3-D3）**：`pi/spec-cross-review/SKILL.md:5` 的
  「preflight 校验复核者模型与起草者异构（fail-closed）」同样失真，改为
  「preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed」；
  同段的「全自动循环至收敛」补上「撞车且未开启自动改选时 preflight 有一次候选确认停点」。
  该 description 会被写进 system prompt（pi `docs/skills.md:43`），失真会误导后续会话；
  §4.5 的 frontmatter 断言只查「撞车 / 候选确认」在场，**不替代本条的括注替换**。
- `## 失败处理` 表新增 3 行，**处置文本写死**（R1-D4）：
  | 失败 | 处置 |
  |---|---|
  | registry 取数不可用（codemode 未启用 / 快照缺失或不可解析） | 停循环，`registry-unavailable`，输出启用 codemode 指引，不进循环、不降级到截断路径 |
  | settings 定位不到 / 不可解析 | 停循环，`settings-unlocatable` / `settings-unreadable`，输出部署前置指引，不猜 allow |
  | 候选计算脚本异常或输出不合契约 | 按派发失败处理：停循环 + 留痕 + 报错，不手写兜底、不静默重派 |
- **禁止**出现具体模型字面量与 `~/.pi/` 字面量；settings 路径一律表述为
  「`{action:"models", agent:"spec-reviewer"}` 返回的 `Override file` 路径」。举例用 `<provider>/<model>`。

### 4.2 `references/report-template.md`

现有 `Reviewer:` 行的 `(selected)` 在改选后会误导——`{action:"models"}` 的 effective model
**不反映 per-run 覆盖**（JFox 实测笔记）。故**保留原行不动**，在其后新增四个字段：

```
- Dispatched model: `<provider/id>` (per-run override；未改选时记 `(agent effective)`)
- Pick: `none` | `user-confirmed` | `auto (cost-ascending)`
- Pick cost: `costSum=<costSum>；costInput=<costInput>；costOutput=<costOutput>` | `(unknown)`（成本未知） | `(n/a)`（未改选）
- Allow source: `<生效 settings 路径>` | `(unenforced)`
```

`Mode:` 枚举新增两值（原三值保留）：

- `cross-model (candidate-picked, user-confirmed)`
- `cross-model (candidate-picked, auto)`

**B 档成本披露行（#284 终局复核补钉，逐字）**：B 档自动改选时，SKILL.md 撞车改选节在
不停顿前输出固定一行，把选定模型、三项成本与 allow 来源一并载明：

```
[spec-cross-review] 自动改选：<provider/id>；costSum=<costSum>；costInput=<costInput>；costOutput=<costOutput>；Allow source=<allowSource>。
```

该行与 `Pick cost:` 字段共同承接 §3.5 的「`costSum` 与单价一并披露」要求；成本未知时
`<costSum>` 等占位按 `(unknown)` 记，未改选的轮次整行记 `(n/a)`。

### 4.3 `references/edge-cases.md`

首行「preflight 同构 → fail-closed」改为分支表述，并新增下列行，**处置单元格文本写死**（R1-D4）：

| 情形 | 处置 |
|---|---|
| `scoped` 集为空 | 退化为 `inherit`（= 起草者）→ 候选为空 → fail-closed + 部署指引 |
| `Override file` 缺失（复核者无 override） | `settings-unlocatable` → fail-closed，提示先按部署前置钉模型 |
| codemode 不可用 | `registry-unavailable` → fail-closed + 启用 codemode 指引 |
| `enabledModels` 含不支持的 minimatch 元字符 | `scoped-pattern-unsupported` → fail-closed，交用户处置 |
| 候选为空 | fail-closed + 现有部署指引（不自动降级、不放宽 allow） |
| 项目级 modelScope 覆盖用户级 | 取项目级并在报告头 `Allow source` 披露；派发被拒时按下一行处置 |
| 改选后派发仍被 `modelScope` 拒 | 停循环、**回显拒绝原文**（含 Allowed patterns）、**不自动换下一个候选重试** |
| 同 id 跨 provider | 判为同模型，排除出候选（§3.4） |

保留现有 16 个 marker 字样。

### 4.4 `references/dispatch-contract.md`

注入变量表新增 `<DISPATCH_MODEL>`（改选后的 per-run `model`，未改选时为空即沿用 agent effective），
并在硬规则里写明：**选定后每轮必须显式传同一个 `model`，不得轮间重挑**。

### 4.5 `tests/unit/test_spec_cross_review_contracts.py`

- `test_template_pins_mode_enum` 增两条新 Mode 字面量断言。
- `test_template_fields` 增 `Dispatched model:` / `Pick:` / `Allow source:`。
- `REQUIRED_SECTIONS` 增 `## 撞车改选`。
- `test_edge_case_documented` 增 `scoped` / `Override file` / `候选为空` marker。
- 新增 `TestDispatchModelContract`：dispatch-contract 含 `<DISPATCH_MODEL>` 与「不得轮间重挑」语义字样。
- 新增断言钉住安全攸关行为（R1-D4）：edge-cases 含「不自动换下一个候选重试」；
  SKILL.md 含 `PI_SPEC_REVIEW_AUTO_PICK` 与 `Gate: auto` 两个自动档触发字样。
- 现有 `BANNED_LITERALS` / `~/.pi/` / profile 无 model / schema 无 mode 断言**全部保留不动**。
- **点名保留的第四个钉锚测试（R3-G1）**：`test_deploy_prerequisite_requires_max_thinking`
  （`:267-272`）的两个词样均不得丢失；§4.1 的替换句已按此钉死。
- **frontmatter 描述锁定（R3-D2）**：新增轻量断言——spec-cross-review/SKILL.md 的 frontmatter
  `description` 含「撞车」或「候选确认」字样，防止实现者静默跳过 R1-D1a 的 frontmatter 改写
  （`test_frontmatter` 只断言字段存在、不钉内容，而 description 正是写进 system prompt 的那段）。
- **终局复核补钉（#284 final review）**：
  - `test_template_fields` 增 `Pick cost:` 字段；新增 `test_template_pins_pick_cost_markers`
    钉住 `costSum=<costSum>` / `costInput=<costInput>` / `costOutput=<costOutput>` 三个成本标记、
    `(unknown)` / `(n/a)` 口径，以及 `Pick cost:` 紧邻 `Pick:` 的头部次序。
  - 新增 `test_skill_pins_b_tier_cost_line`：B 档自动改选披露行（§4.2 新钉的逐字行）在
    SKILL.md 在场。
  - 新增 `test_skill_pins_candidate_picked_modes`：两个 candidate-picked Mode 值必须出现在
    SKILL.md（不只模板），防止留痕纪律摘要漂移。
  - 新增 `test_guarantee_boundary_cost_disclosure_by_path`：保证边界第 5 条按路径改写后的
    措辞在场，且旧的「成本在 preflight 行一次性告知」与「不设中途停点」表述不在场。

### 4.6 相邻文档同步（R1-D1b）

`pi/github-issue-driven/SKILL.md` 的「判定优先级」节把覆盖范围钉成**行号锚**
（`:16` / `:62` / `:64` / `:86` / `edge-cases.md:19`）。本 issue 重写 preflight、插入新小节、
edge-cases 增行后这些行号全部漂移，必须同步。

**关键约束（复核建议未覆盖、起草者核实后补）**：这些行号字面量被
`tests/unit/test_issue_driven_contracts.py:120-131` 的 `assert_precedence_clause` **逐个钉死**，
且 `:219-222` 有删除 `edge-cases.md:19` 的变异测试。故改锚点必须**文档与测试同步改**：

- 行号锚改为**内容锚**（durable，不随编辑漂移），映射如下（R2-G1 更正了错位）：
  - `:16` → **导语段新句**（首个 `##` 之前）+ 新增的 `## 撞车改选` 小节
    （原方案错误地锚到 `## 触发与前置`，会让新停点落在优先级条款覆盖之外）；
  - `:62` / `:64` → `## 每轮编排` 的进度行与 pinned 收敛行（后者不改写）；
  - `:86` → `## 收敛与轮次上限`；
  - `edge-cases.md:19` → `references/edge-cases.md` 的「显式触发落在**已收敛** / 已批准状态」行。
- `assert_precedence_clause` 的 fragment 列表同步换成新锚字样；
  `test_mutation_dropping_precedence_scope_breaks_assertion` 的变异目标同步换成新锚字样。
- **第三个钉锚测试（R2-G1 新增，第 1 轮漏找）**：`:280-282` 的
  `test_precedence_citations_are_anchored_by_content` 断言 spec-cross-review/SKILL.md 含
  「人只在收敛后的 ⏸ 出现」——正是 §4.1 R1-D1a 要改写的那句。必须把该断言的 SKILL.md 侧
  fragment 换成**改写后的新句**；edge-cases 侧的「进入 ⏸ 等用户」保持不动（§4.3 未删该行）。
- `TestFlowStep4` 的 marker 顺序断言与 pinned 收敛行**不动**。
- **步 4 交接段括注同步（R3-D1）**：`pi/github-issue-driven/SKILL.md` 步 4 的
  「preflight 校验复核者模型与起草者异构（fail-closed）」括注在新分支下失真，改为
  「preflight 校验异构；撞车时按撞车改选分支处理，取数不可证或候选为空才 fail-closed」。
  `TestFlowStep4` 钉的 marker 顺序、`Drafted:`、`自动进入` 断言均不受影响。

此改动面在 §5 由 A11 承接，**三个钉锚测试均须同步**。

## 5. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|----|--------|----------|----------|----------|
| A1 | allow 解析与保留字面量展开 | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k "allow or scoped or expand or unenforced or agent_gate" -v` | 全部通过；覆盖 enforce 开关、agent 双闸、项目级替换、`scoped` 空集退化（含 agent 侧）、parent 缺失 |
| A2 | glob 匹配口径（不归一化） | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k "glob or strips_thinking_suffix" -v` | `glm-5.3` 字面命中、`glm-5-3` 不命中、`*` 通配、大小写不敏感、思考档后缀剥离；**转义集不含 `?`**（`?` 以量词语义通过，R2-D2）；`glob_match_scoped` 的 `*` 不跨 `/` 且大小写**不**敏感；`resolve_scoped_ids` 双臂命中（qualified/bare 模式均对 full id 或叶子 id 尝试，`model-resolver.js:268-269`） |
| A3 | 异构判定（provider + id 双条件、归一化、日期戳） | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k heterogen -v` | 同 provider 排除、同 id 跨 provider 排除、`glm-5.3`/`glm-5-3`/日期戳变体判为同模型、selected 与 physical 都比 |
| A4 | `max` 档过滤 | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestMaxSupport tests/unit/test_spec_review_candidate_pick.py::TestEndToEnd::test_no_max_support_excluded -v` | `thinkingLevelMap.max` 为 null/缺失/空串的条目被排除 |
| A5 | 成本升序排序与 limit | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k rank -v` | 成本升序、同价字典序、cost 缺失排后、`0` 合法、limit 截断 |
| A6 | CLI 三态与原因码 | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k cli -v` | **原因码全集 9 个各一例**（`ok` / `no-heterogeneous-candidate` / `scoped-degraded-to-inherit` / `registry-unavailable` / `settings-unlocatable` / `settings-unreadable` / `parent-model-missing` / `drafter-record-missing` / `scoped-pattern-unsupported`）；stdout 恰一个 JSON；`empty`/`unprovable` 退出码 0；参数错误非 0 |
| A7 | 端到端候选计算（本机快照夹具） | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestEndToEnd -v` | 夹具钉死：allow=`["scoped"]`、`enabledModels` 为调研 01 E4 的 6 条、**drafter selected 与 physical 均为 `zai-coding-cn/glm-5.3`**、parent-model 同值；期望 **3 个**候选，按成本升序为 `qwen-token-plan-individual-cn/qwen4-max`（0）→ `deepseek/deepseek-flash`（1.5）→ `kimi-coding/k3.1-pro`（12.0）。**夹具的 `thinkingLevelMap` 必须取自 live registry 快照**（本机 live 下 qwen4-max 全档支持），不得用磁盘 `models-store.json`（与 live 分叉，见 §7 R8） |
| A8 | 文档契约（新增 + 不回归） | 自动化验证（unit） | `uv run pytest tests/unit/test_spec_cross_review_contracts.py -v` | 全部通过，含新增 Mode/字段/小节/marker 断言与原有禁字面量断言 |
| A9 | 全量单测不回归 | 自动化验证（unit） | `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60` | 全绿且覆盖率 ≥60%（与 CI `integration-test.yml:109` 同口径） |
| A10 | lint / format | 自动化验证（static） | `uv run ruff check zima/ tests/ scripts/ pi/` + `uv run black --check zima/ tests/ scripts/ pi/ --line-length 100` | 无 error；范围 = CI 实际范围（`zima/ tests/ scripts/`）加 `pi/` |
| A11 | 相邻文档锚点契约同步 | 自动化验证（unit） | `uv run pytest tests/unit/test_issue_driven_contracts.py -v` | 全绿；**三个钉锚测试均已同步**（`assert_precedence_clause`、删锚变异测试、`test_precedence_citations_are_anchored_by_content`），且变异仍能拦下删锚 |
| U1 | 真实撞车下 A 档改选并派发成功 | 用户实测 | 见 §5.1 U1 步骤 | 候选表出现 → 一行确认 → child 启动 → run artifact `steps[0].model` == 选定模型 → 报告头 `Pick: user-confirmed` |
| U2 | 真实撞车下 B 档自动改选 | 用户实测 | 见 §5.1 U2 步骤 | 无停顿 → 报告头 `Pick: auto (cost-ascending)` + `Mode: cross-model (candidate-picked, auto)` → run artifact model == 排序第一 |

### 5.1 用户实测步骤与时机

**U1（A 档）**——可执行时机：本 PR 合并后，且用户愿意临时切换主会话模型时。

0. **部署前置（R1-G1，必做）**：本仓 skill 是以**路径包**从主 checkout 加载的
   （用户级 settings 的 `packages` 含 `../../git-repo/github/zima-blue-cli`，`package.json` 的 `pi.skills: ["./pi"]`），
   worktree 分支的改动**不会**被会话加载。故须：
   （a）主 checkout `git pull`（确认 `pi/spec-cross-review/SKILL.md` 已含新小节）；
   （b）**新开 pi 会话或执行 `/reload`**（pi 在启动时把 skill 写入 system prompt，见 pi `docs/skills.md:43` 与 `:89`）；
   （c）确认 codemode 已启用（`defaultTools` 含 `+codemode`），否则取数必 fail-closed。
1. 确认复核者钉的模型 `<R>`（`subagent({action:"models", agent:"spec-reviewer"})` 的 Effective model）。
2. 把主会话切到 `<R>`（Ctrl+P 循环或 `/model`）。
3. 在任一 issue 的步 4 spec 草稿落盘后触发 spec-cross-review（确保 `authorization.md` 不是 `auto` 档，
   且 `PI_SPEC_REVIEW_AUTO_PICK` 未设为 1）。
4. 观察：preflight 输出候选表（≤3 行，含 model / 价格 / ctx / max），并停在一行确认。
5. 回复选定序号 → 观察 child 启动、第一轮报告落盘。
6. 核对 run artifact 的 `steps[0].model` 等于选定模型；报告头含 `Dispatched model` / `Pick: user-confirmed` /
   `Allow source`，`Mode: cross-model (candidate-picked, user-confirmed)`。

通过标准：第 4 步不再直接 fail-closed；第 6 步三项证据齐全且一致。

**U2（B 档）**——可执行时机：同 U1，且用户接受自动选模型的代价。

1. 同 U1 第 0–2 步（部署前置同样必做）。
2. 开启自动档，二选一：
   （a）**在启动 pi 的 shell 里** `export PI_SPEC_REVIEW_AUTO_PICK=1` 后再启动 pi
   （R1-D6：环境变量须在进程启动前设置，TUI 会话中途无法给父进程补 env）；
   （b）或把本 issue 的 `authorization.md` 置 `Gate: auto`（推荐，无进程重启成本）。
3. 触发 spec-cross-review。
4. 观察：preflight 输出披露行后**不停顿**，直接进第 1 轮。
5. 核对 run artifact `steps[0].model` == 候选排序第一；报告头 `Pick: auto (cost-ascending)`、
   `Mode: cross-model (candidate-picked, auto)`。
6. **核对 child 实际思考档为 `max`、未被静默钳位**（R2-G2：不支持的档位会静默降级而非报错，
   故必须从 run 产物 / 子会话记录里读到实际档位，不能以「child 启动成功」代替）。

通过标准：无意外停顿；自动选中的是成本最低的合格候选；证据链一致；**实际思考档为 `max`**。

**为什么 U1/U2 不能自动化**：撞车的前提是「主会话当前模型 == 复核者钉的模型」，
而主会话模型由用户在 TUI 里切换，测试进程无法改变自己所在会话的模型；
真实派发还需要真实 provider 凭证与计费。候选过滤链本身已由 A1–A7 用夹具在 unit 层证明，
U1/U2 只覆盖「真实会话 + 真实派发」这一段。

## 6. 可测性拆分设计（硬约束）

**副作用隔离**：所有文件读取、JSON 解析、argv 处理、stdout 输出集中在 `load_inputs()` 与 `main()`；
下列 8 个函数**不碰 IO、不读全局状态**，只吃参数吐返回值。实现阶段不得把它们重新耦合回 IO。

| # | 函数（纯函数） | 输入 → 输出 | 怎么测 | 测试边界 |
|---|---|---|---|---|
| 1 | `parse_model_ref(raw)` | `str` → `(provider, id)`，剥离已知思考档后缀 | 表驱动：带/不带后缀、bare id、空串 | 只做切分与后缀剥离，不做模糊匹配 |
| 2 | `normalize_segment(seg)` | `str` → `str`，镜像 pi `normalizeModelSegment` | 表驱动：大小写、`.`/`_`→`-`、折叠、首尾 | 仅用于异构判定，**禁止**用于 allow 匹配 |
| 3 | `strip_date_stamp(seg)` | `str` → `str`，两种日期形态 + 合理性校验 | 表驱动：合法/非法日期、无后缀 | 与 `normalize_segment` 组合顺序固定 |
| 4 | `glob_match_scope(pattern, text)` | `(str, str)` → `bool`，allow 用：只有 `*` 特殊、`*` 跨 `/`、大小写不敏感、全串锚定 | 表驱动：`*`、元字符转义、点号字面、跨 `/` | 不做任何归一化 |
| 4b | `glob_match_scoped(pattern, text)` | `(str, str)` → `bool`，`enabledModels` 用：`*` → `[^/]*`（不跨 `/`）、大小写**不**敏感（`model-resolver.js:268-269` `nocase: true`） | 表驱动：`*` 不跨 `/`、大小写不敏感、元字符拒绝判定 | 与 4 **不得共用实现** |
| 5 | `expand_allow(patterns, parent_model, scoped_ids)` | → `list[str]` | 表驱动：`inherit`/`scoped`/空集退化/parent 缺失 | 不读 settings，只吃已解析参数 |
| 6 | `resolve_scoped_ids(enabled_models, registry_ids)` | → `list[str]`（双臂：每个模式对 full id **或**叶子 id 命中，`model-resolver.js:268-269`） | 表驱动：qualified/bare 模式、双臂命中（含叶子含 `/` 的 openrouter 式 id）、大小写不敏感、`:level` 后缀、无命中 | 不读文件 |
| 7 | `is_heterogeneous(cand, drafter_refs)` | → `bool` | 表驱动：同 provider、同 id 跨 provider、归一化变体、双记录 | 只比较，不排序不过滤 allow |
| 8 | `rank_candidates(entries, limit)` | → `list[dict]` | 表驱动：成本升序、同价、缺失、0、limit | 不做 allow/异构/max 过滤 |

组合层 `pick_candidates(registry, scope_config, drafter_refs, parent_model, enabled_models, limit)`
也是纯函数（吃已解析的 dict），产出 §3.2 的 JSON 结构。IO 只在 `load_inputs()` / `main()`。

**由此形成的测试边界**：A1–A7 全部可在无网络、无凭证、无真实 settings 的条件下跑；
夹具是脱敏的 registry 数组 + settings dict，不含任何真实凭证或机器私有路径。

## 7. 风险与降级

| # | 风险 | 处置 |
|---|---|---|
| R1 | codemode 不可用 → 拿不到 `thinkingLevelMap` | `status=unprovable` / `registry-unavailable` → fail-closed + 部署指引；**不**降级到截断且无 thinking 信息的路径 A |
| R2 | 复核者无 override → `{action:"models"}` 不输出 `Override file` | `settings-unlocatable` → fail-closed，提示用户先按部署前置钉模型 |
| R3 | 项目级 `.pi/settings.json` 覆盖用户级，但项目信任状态读不到 | 按文档优先级取项目级并在报告头 `Allow source` 披露；若因信任被拒导致派发越界，派发拒绝是兜底（R5） |
| R4 | `--models` CLI flag 无法从 settings 读到；且 `enabledModels` 用 minimatch、allow 用只-`*` glob，**两个匹配器语义不同** | 匹配器已拆为两个函数（§3.3.6 / §6 函数 4 与 4b）。第 1 轮 CR 后 `glob_match_scoped` 已按 `model-resolver.js:268-269` 对齐（大小写不敏感 + 双臂）；与 minimatch 的**剩余分叉仅是**本脚本不重实现的元字符（`?` `[` `]` `{` `}` `!` `+` `@` `(` `)` `|`、`**`），含之 → `scoped-pattern-unsupported` fail-closed。两函数间 `*` 是否跨 `/` 的差异是 pi 两侧本就用不同匹配器（§3.3.5 vs §3.3.6），非分叉误差。`--models` 引起的偏窄 → 候选少/为空 → fail-closed（保守）；偏宽 → 派发被拒（R5）。报告头披露 `scopedIds` 供对账 |
| R5 | 改选后派发仍被 `modelScope` 拒 | 停循环、**回显拒绝原文**（含 Allowed patterns）、不自动换下一个候选重试（防重复扣费与身份漂移） |
| R6 | 候选计算脚本异常 / 输出不合契约 | 按派发失败处理：停循环 + 留痕 + 报错，不手写兜底 |
| R7 | 撞真身（per-run 生效但 physical 与起草者同） | 沿用现有事后审计：`Mode` 记 `cross-model (post-hoc same-physical)`，该轮按降级轮对待 |
| R8 | **磁盘 `models-store.json` 与 live registry 分叉**（本机实测：qwen4-max 磁盘 `max=null`、live `max="max"`） | 候选只取 live registry（§3.1 保证边界）；夹具也必须源于 live 快照。若将来有人改用磁盘源，候选集会错且无警示——故 A7 通过标准明写数据来源 |
| R9 | **不支持的思考档被静默钳位**（非启动失败） | `max` 过滤作为质量护栏前置拦截；U2 增「实际档位为 max」核对；部署前置第 3 条机制表述同步更正 |

**命令来源说明（A10）**：CI 实际命令是 `uv run ruff check zima/ tests/ scripts/` 与
`uv run black --check zima/ tests/ scripts/ --line-length 100`
（`.github/workflows/integration-test.yml:62,65`；`AGENTS.md` 的记载滞后，以 CI 为准）。
本 issue 新增的脚本在 `pi/` 下，故 A10 在 CI 范围上加 `pi/`，**不改 CI 配置**（超出范围）。
第 1 轮复核已实测 `uv run ruff check pi/` 与 `uv run black --check pi/ --line-length 100` 当前全绿，
原「留给 plan 核实」的开放项已闭合。

## 8. 命名与追溯

- 脚本：`pi/spec-cross-review/scripts/pick_reviewer_model.py`
- 单测：`tests/unit/test_spec_review_candidate_pick.py`
- 快照留痕：`<issue目录>/research/registry-snapshot.json`（父写，跨 harness 留档，不清理）
- spec 落 worktree：`docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md`
- plan：`docs/superpowers/plans/2026-11-30-spec-review-candidate-pick.md`
- worktree / 分支：`issue-284-spec-review-candidate-pick`（≤64 字符，无 `/`，无前缀）