# Flow: github-code-review-batch

本文件包含 SKILL.md 主流程总览中各 Step 的详细规则。SKILL.md 通过锚点引用本文件具体小节。

---

## Step 0: 审查类型判断 {#step-0}

本 Skill 为非监听模式，每次调用都是独立短会话。状态完全通过 PR 评论中的 metadata 持久化。在正式审查之前，判断本次审查的类型：首次完整审查，还是基于前一轮 metadata 的增量审查。

### 0.1 检测 previous review metadata {#step-0-1}

使用 `bash` 执行：

```bash
gh pr view <PR> --json reviews --jq '.reviews[] | {body: .body, submitted_at: .submittedAt}'
```

把 JSON 通过 stdin 传给 `scripts/parse_metadata.py`，脚本返回最新一条 pi 评论的 pi-cr-meta JSON（无则返回 `{}`）。详见 [scripts/parse_metadata.py](../scripts/parse_metadata.py)。

脚本内部规则：

1. 评论 body 包含 `"Generated with pi-coding-agent"`
2. 评论 body 包含 `"<!-- pi-cr-meta"`
3. 按 `submitted_at` 排序，取最新一条
4. 用正则 `<!-- pi-cr-meta\n(.*?)\n-->` 提取 JSON

得到 metadata 字段：`round`, `head_sha`, `previous_head_sha`, `issues` 等。

### 0.2a 读取并解析 committer 回应 {#step-0-2a}

对于增量审查，在提取 previous_issues 后，需要读取 committer 对上一轮 issues 的回应，避免重复标记已解释/已拒绝修复的问题。

**执行步骤：**

1. 使用 `bash` 执行以下命令获取结构化评论（可直接程序化解析，不要用人类可读的 `--comments` 纯文本，也不要把 `--comments` 与 `--json` 混用——后者会导致 jq 逐条输出多个 JSON 对象，`json.load` 报 "Extra data"）：

```bash
gh pr view <PR> --json comments --jq '[.comments[] | {author: .author.login, createdAt: .createdAt, body: .body}]'
```

1. 过滤掉所有 AI CR 评论（pi 版包含 `"Generated with pi-coding-agent"`，cc 版包含 `"Generated with Claude Code"`，kimi 版包含 `"<!-- kimi-cr-meta"`），保留 committer / human reviewer 的评论。各 harness 的审查结论互不参考，保证审查独立性
2. 对每个 `status="open"` 的 previous issue，检查 committer 评论中是否提及该 issue：
   - 匹配方式：issue 描述前 10 个单词、或 `file:lines` 组合、或 `"issue-{id}"` 引用
3. **分类 committer 回应**（关键词匹配，不区分大小写）：

| 信号关键词 | 分类 (`resolution`) | 处理方式 |
| ----------- | --------------------- | --------- |
| "wontfix", "won't fix", "by design", "intentional", "not a bug", "不需要修复", "不修复", "设计如此" | `wontfix` | 标记为 acknowledged，不列入 "Still open" |
| "fixed", "已修复", "done", "resolved", "addressed" | `resolved` | 标记 `status="resolved"`（delta-reviewer 再验证） |
| "clarify", "说明", "actually", "context:", "returns", "只返回", "strictly" | `clarified` | 添加 `committer_note`，传递给 delta-reviewer |
| 无明确信号 | `null` | 无变化，按原有流程处理 |

1. 当分类为 `wontfix` 或 `clarified` 时，在对应 issue 上增加字段：
   - `resolution`: `"acknowledged"` / `"wontfix"` / `"resolved"` / `null`
   - `committer_note`: committer 评论中的相关原文片段

**为什么不完全脚本化这一步**：分类是启发式的，"前 10 个单词"匹配本身需要 NLP 直觉，完全脚本化容易因边界情况失真。不确定时，优先分类为 `clarified` 而非 `wontfix`，以保留人工判断空间。

**可脚本化的核心（#125）**：关键词表与三种匹配键（`issue-{id}` / `file:lines` / 描述前若干 token）已固化在 [scripts/match_committer_response.py](../scripts/match_committer_response.py)，作为可单测的确定性参考实现（优先级 resolved > clarified > wontfix）。LLM 可把它当作"候选匹配 + 初步分类"的预筛，再对歧义做最终裁决；该脚本的关键词表是单一事实来源，本节表格与之保持一致。

### 0.3 判断分支 {#step-0-3}

**有 previous review metadata？**

- 是 → 使用 `bash` 执行 `gh pr view <PR> --json headRefOid --jq '.headRefOid'` 获取当前 head SHA
  - 当前 SHA == `previous_head_sha` → **无新 commit**
    - 输出：`"No new commits since Round-{round} review. Previous issues may still be open."`
    - 列出仍 `status: open` 的 findings（排除已标记 `resolution="acknowledged"` / `"wontfix"` 的），并区分 blocking 与 advisory
    - 输出【状态报告】（见 [Step 10](#step-10)），Status: `NO_NEW_COMMITS`；是否仍需 fix 由 open blocking findings 决定
    - 结束
  - 当前 SHA != `previous_head_sha` → **有新 commit**
    - 标记当前为 `Round = round + 1`
    - 提取 `previous_issues = issues`
    - 执行 [Step 0.2a](#step-0-2a)：读取并解析 committer 对上一轮 issues 的回应，更新 `previous_issues` 的 `resolution` 和 `committer_note` 字段
    - 进入【增量审查流程】（见 [delta-review.md](delta-review.md)），跳过 Step 1 之后的 Step 3-5
- 否 → 首次审查 → 走完整流程（Round = 1）；metadata_state=empty，Step 1 允许运行 trivial precheck

### 0.4 异常情况 {#step-0-4}

- **Metadata 字段部分损坏但能拿到 round**：以读到的 round 为底线，本轮取 `round + 1`，其余字段按 fallback 默认（如 `previous_head_sha=null`，`previous_issues=[]`），输出警告
- **Metadata 完全无法解析（连 round 都拿不到）**：报错并停止执行。**不再静默 fallback 到 Round-1**，因为对已存在 Round-N 历史的 PR 重置 round 会破坏外部调度器的状态机
- `gh pr view --json reviews` 失败 → 视为无 previous review，继续正常 Round-1 流程；但此时 metadata 状态未知（unavailable），Step 1 不得运行 trivial precheck，不得走 approved 快速路径

---

## Step 1: PR 资格审查 {#step-1}

### 1.0 确定性 trivial precheck（仅首轮，metadata_state=empty）

只有 Step 0 确认无 previous pi-cr metadata（metadata_state=empty）的首轮才运行本小节；NO_NEW_COMMITS、delta-review、metadata 状态未知（unavailable）分支不运行。

使用 `bash` 执行（PR 引用必须带引号，`owner/repo#N` 未引用时 `#` 会被 shell 当作注释起点）：

```bash
set +e
python3 scripts/trivial_check.py "<PR>" --report
rc=$?
set -e
if [ "$rc" -eq 0 ]; then
    # stdout 已是完整状态报告（Status: PASS + approved verdict + Note）
    # 原样保留 stdout 并结束，不走 Step 2-9，不发 PR 评论
    exit 0
elif [ "$rc" -eq 1 ]; then
    # 数据有效但非 trivial（含 closed/draft/rename/非 .md），继续下方检查
    :
else
    # 脚本/API 异常（exit 2），记录 stderr 后继续下方检查（fail-open）
    :
fi
```

trivial 判定权完全属于 `scripts/trivial_check.py`（v1 规则：OPEN + 非 draft + 完整文件列表 + 无 rename/copy + 全部变更文件以 `.md` 结尾）。LLM 不得自行宣布 trivial。

**架构边界**：本 precheck 是 skill 内部短路——parent Pi 仍会启动并执行少量流程指令，但不读取完整 diff、不执行 LLM 推理、不派发 Step 2-9 的审查 agent。若要在 parent Pi 启动前由 zima executor/preExec 短路，属于另一个 issue 的范围。

### 1.1 其余资格检查

使用 `bash` 执行 `gh pr view <PR>` 和 `gh pr view <PR> --comments` 检查 PR 状态。

检查以下任一条件：

- PR 是否已关闭 (state: CLOSED)
- PR 是否为草稿 (isDraft: true)
- PR 是否是自动化 PR（PR 标题或描述包含 "automated"、"bot" 等标识）

如果上述任一条件为真，立即停止执行，向用户说明原因，不继续审查。

**为什么不检查"是否已有 bot 评论"**：与监听模式不同，非监听模式下同一 PR 会被外部调度器多次审查（首次 → 增量 → 增量...），这是预期行为。Step 0 会通过 metadata 和 SHA 对比自动判断是首次审查还是增量审查。

**为什么不跳过 AI 生成的 PR**：AI 生成的 PR 也可能存在规范违规或逻辑错误，因此不跳过。

---

## Step 2: 收集项目规范 {#step-2}

使用 `bash` 执行 `gh pr diff <PR> --name-only` 获取变更文件列表。

根据变更文件路径，读取以下规范文件（使用 `read` 工具）：

- 根目录的 `CLAUDE.md`
- 根目录的 `AGENTS.md`
- 变更文件所在子目录的 `CLAUDE.md`
- 变更文件所在子目录的 `AGENTS.md`

例如，如果变更文件为 `src/utils/helpers.py`，则需要检查：

- `./CLAUDE.md`
- `./AGENTS.md`
- `./src/CLAUDE.md`
- `./src/AGENTS.md`
- `./src/utils/CLAUDE.md`
- `./src/utils/AGENTS.md`

将读取到的规范文件内容汇总为一个规范上下文字符串，供后续审查 Agent 使用。如果某目录下没有规范文件，则跳过。

**冲突处理**：子目录的规范文件优先于父目录。如果存在冲突，以最深目录的规范为准。

---

## Step 2.5: 合并形态探测 {#step-2-5}

在派发 checker 之前先确定本仓库的 PR 落地形态（`squash` / `rebase` / `merge` / `unknown`）。元数据类规则（commit subject 格式、`(#N)` 尾号）是否成立完全取决于这个形态：squash 下分支 subject 被重写，rebase/merge 下原样落地。checker 不得自行猜测（见 [Step 4](#step-4) 输入边界）。

**执行范围**：Step 2.5 仅完整轮执行（Round-1 全量审查）；增量轮按 [Step 0](#step-0) 分支跳过 Step 3-5，Step 2.5 一并跳过（不探测、不写 JSON），因此 delta-review 路径零改动。

使用 `bash` 执行：

```bash
python scripts/merge_strategy.py --repo <owner>/<repo> --pr <PR> \
    --json-out /tmp/pi-cr-merge-strategy.json
```

stdout 恰一行：`merge_strategy=<strategy> basis=<basis>`；完整 payload（`evidence` / `policy`）写入 `--json-out`，供 [Step 4](#step-4) / [Step 5](#step-5) 读取（**不重复探测**）。脚本细节见 [scripts/merge_strategy.py](../scripts/merge_strategy.py)。

**分类规则**（脚本内 `classify_flags` / `classify_headline` / `classify_history` + `decide()`）：

1. 仓库 flags 只有一种 merge 方式为 true → 直接定论（`basis=flags`）。
2. 否则一次 GraphQL 取最近 **30** 个已合并 PR（`first: 30, orderBy: {field: UPDATED_AT, direction: DESC}`）：
   `nodes{ number mergedAt mergeCommit{ message } }`。`PullRequestOrderField` **没有 MERGED_AT**，所以窗口按
   `UPDATED_AT` 取、再按 `mergedAt` 客户端降序排序取前 10；只取 `message` 首行（`split("\n")[0]`）交给分类器。GraphQL 的 headline 简写字段**不可用**：实测对长 subject 截断到 70 字符并追加 `…`，`(#N)` 尾号丢失，会把 squash 误判成 rebase。
3. 首行分桶：以 `Merge pull request #` 开头 → `merge`；以 ` (#<该 PR 号>)` 收尾 → `squash`（GitHub 自动追加）；其余 → `rebase`（subject 原样落地、无自动尾号）。
4. 多数判定：样本 n ∈ [5,10] 且某桶计数 ≥ `ceil(0.8 × n)` → 该形态（`basis=history`）；n < 5 或无一桶达标 → `unknown`（`basis=history-ambiguous`）。

**策略表**（脚本 `policy` 字段派生，按 `merge_strategy` 注入 checker）：

| strategy | 注入分支 commit subject | 校验 PR 标题 | 元数据类 finding 上限 |
|---|---|---|---|
| `squash` | 否（subject 被重写） | 是（只查 type token；`(#N)` 由 GitHub 自动追加） | `severity: low` |
| `rebase` | 是（subject 原样落地、无自动 `(#N)`） | 否 | `severity: low` |
| `merge` | 是 | 否 | `severity: low` |
| `unknown` | 否 | 是（只查 type token） | `severity: low` |

所有形态下元数据类 finding 都是 `severity: low`（advisory，不派生 blocking）；确需阻断时必须显式 `blocking: true` 并在 description 说明理由。

**失败不阻塞**：`gh` 未认证 / 离线 / payload 异常 → `strategy=unknown`、`basis=probe-failed`，脚本 exit 0，stdout 已是降级行，流程按 `unknown` 继续（只校验 PR 标题 type token，元数据类 finding 一律 `low`）。

---

## Step 3: 获取 PR 摘要 {#step-3}

使用 `bash` 执行：

- `gh pr view <PR>` 获取 PR 标题和描述
- `gh pr diff <PR>` 获取完整 diff

由 parent 直接完成（300 字摘要成本低，无需派 subagent；如需隔离上下文，用 `subagent` 单发，`agent: "reviewer"`、`context: "fresh"`）。summarizer 输出一段简洁的变更摘要（不超过 300 字），帮助后续审查 subagent 快速理解变更意图。

---

## Step 3.5: Diff 预处理 {#step-3-5}

在将 diff 传入 sub-agent 之前，进行预处理和长度保护，避免完整 diff 直接嵌入 prompt 导致 JSON 解析失败（参见原 issue #4）。

调用 [scripts/compress_diff.py](../scripts/compress_diff.py) 执行预处理：

**源码优先重排（#169，默认开启）**：脚本默认对文件块做稳定重排（**源码 → tests → docs 殿后**，同类内保持原顺序）。字母序 diff 下文档（plan/spec 类 30KB+）曾吃光预算、核心源码完全不可见（PR #11/#166 实测）；重排后截断优先吃掉 docs，实测覆盖率 1/6 → 4/6（源码+测试全覆盖）。`--no-reorder` 可退回原序。

**按 agent 类型差异化预算与过滤（#169 实测口径）**：

- CLAUDE.md checker、AGENTS.md checker：接收**完整 diff**（规范检查需要完整上下文），预算 20K

  ```bash
  gh pr diff <PR> | python scripts/compress_diff.py --max-len 20000 \
      --meta-file /tmp/pi-cr-diff-meta.json > /tmp/pi-cr-diff.txt
  ```

- Bug scanner、Logic analyzer：接收**过滤后的 diff**（排除测试文件），预算 12K

  ```bash
  gh pr diff <PR> | python scripts/compress_diff.py --filter-tests --max-len 12000 \
      --meta-file /tmp/pi-cr-diff-meta.json > /tmp/pi-cr-diff.txt
  ```

> 预算按 agent 职责分档（20K/12K，PR #166 Round-3 实测无质量异常）；若采用补偿手段（手动提取完整文件等），**必须用重排后的输入重新生成 meta**，保证 `Coverage` 口径诚实。

`--meta-file`（#120）写一份覆盖 meta（`diff_truncated`、`covered_files`/`total_files`、被丢弃文件等）到 sidecar JSON，供 [Step 10](#step-10) 在状态报告中显式提示部分覆盖；各 agent 改为读取 `/tmp/pi-cr-diff.txt` 作为 diff 输入。

**脚本内部规则**：

1. `--filter-tests` 排除：`tests/`、`test/` 目录下的文件；`*_test.py`、`*_spec.py`、`*_tests.py`；`.test.`、`.spec.` 等测试文件
2. `--max-len N`：超长时先压缩为 hunk-only（保留 +/- 行及前后各 2 行上下文）；仍超长则截断至 N 字符并附 `... (diff truncated)`，并在 meta 中置 `diff_truncated: true`（#120）
3. 默认稳定重排 source → test → docs（#169）；`--no-reorder` 保持输入顺序

**效果**：过滤后 diff 长度通常减少 60-70%（测试文件往往占据大比例 diff）。

---

## Step 4: 4 个并行审查 Agent {#step-4}

**确定性 tool-layer（#121）**：启动 LLM agent 之前，先运行 [scripts/run_tool_layer.py](../scripts/run_tool_layer.py)——按仓库 manifest 自动探测并执行 `ruff` / `mypy` / `tsc` / `eslint`（缺失则静默降级，不报错）。它用零误报工具吃掉"缺失导入 / 未解析引用 / 类型错误 / 语法错误"，产出 reason 为 `lint` / `typecheck` 的 issue，与下面 agent 的结果一起进入 [Step 5](#step-5) / [Step 6](#step-6)。bug-scanner 不再重复这些类别。

**变更文件交集（#174，必做）**：tool-layer 必须限定在 PR 变更文件内，两种方式任选其一：

```bash
# 方式 A：命令行传入变更文件
gh pr diff <PR> --name-only | xargs python scripts/run_tool_layer.py --files
# 方式 B：stdin JSON 的 changed_files 字段
echo '{"repo_root": ".", "changed_files": ["zima/a.py", "tests/b.py"]}' | python scripts/run_tool_layer.py
```

脚本对 ruff/mypy/eslint 直接以文件为参数目标，tsc（项目级）靠输出后置交集兜底。**若不传变更文件，脚本会全仓扫描，pre-existing lint 债务会淹没审查轮**（PR #166 实测 40 个无关 findings）——LLM agent 审查遵循"只关注 PR 修改的内容"，tool-layer 输出同样必须遵守。

启动 4 个并行 `subagent`（subagent 工具 `workflowScript` + `runs.all`，每个 `agent: "reviewer"`、`context: "fresh"`），每个接收经过 [Step 3.5](#step-3-5) 预处理的输入包。派发结构：

```js
// Parent resolves each profile once per round (see "模型分档 preflight").
// FAST_OVERRIDE / STRONG_OVERRIDE hold the registry-confirmed canonical
// provider/id selector for their tier when preflight enabled it; a fallback
// tier uses {} so the dispatch item omits that property entirely
// (Pi resolution chain applies).
await runs.all([
  { key: "claude-checker", agent: "reviewer", context: "fresh", ...FAST_OVERRIDE, task: "<claude-compliance-checker prompt（两阶段：阶段 1 显式规则 → 阶段 2 隐含约定/反模式）>" },
  { key: "agents-checker",   agent: "reviewer", context: "fresh", ...FAST_OVERRIDE, task: "<agents-compliance-checker prompt>" },
  { key: "bug-scanner",      agent: "reviewer", context: "fresh", ...FAST_OVERRIDE, task: "<bug-scanner prompt>" },
  { key: "logic-analyzer",   agent: "reviewer", context: "fresh", ...STRONG_OVERRIDE, task: "<logic-analyzer prompt>" },
])
```

spread 对象在 preflight 通过时持有 registry 确认过的 canonical `provider/id`；fallback 时为空对象，对应派发项的 `model` 属性整个省略（禁止 `model: ""` / `model: null` 伪装省略），由 Pi 正常 resolution chain 解析。

**模型分档 preflight（#224，每轮一次，必做）**：subagent 工具的派发项支持 `model` 字段。本流程的模型分档由环境变量驱动（部署策略），父 Pi agent 只做解析与守门，不自选、不猜模型名；child reviewer 自身不参与选型。首轮在 Step 4 派发前、增量轮在进入 delta-review 前各执行一次 preflight，该轮内 Step 4 / Step 5 / Round-2 的所有派发项复用同一结果。

对 fast 与 strong 两档各自独立执行 preflight（两档独立解析、独立 fallback，只配一档不影响另一档；档位映射见下表）：

1. **读取并 trim 环境变量**：空值或仅空白视为该档未启用（disabled），不记 fallback。
2. **格式校验**：值必须是完整 `provider/id` 形态；先 trim，包含换行、控制字符或未闭合引号的值视为格式非法（invalid）。可选保留 Pi 已知 thinking 后缀（off/minimal/low/medium/high/xhigh/max）。失败 → 该档省略 `model`，reason 记 `invalid`。
3. **registry 可用性确认**：`provider/id` 外形不等于 registry 可用性。父 agent 调用 `subagent({action:"models"})` 获取当前 registry——该列表用于确认候选值存在，不代表模型通过了 modelScope 政策。剥离已知 thinking 后缀后，候选 base selector 必须能在当前 registry 中确认；显式传入时使用 registry 确认过的 canonical 完整的 `provider/id`，不要使用可能跨 provider 歧义的 bare model ID（多 provider 注册同名 ID 时无法消歧，会在 modelScope 检查前解析失败）。查询失败、候选不存在或无法唯一确认 → 该档省略 `model`，reason 记 `registry-unavailable`。
4. **有效 modelScope 确认**：读取当前 Pi 进程实际生效的 settings，检查 `subagents.modelScope.allow`；本流程所有 child 都用 `agent: "reviewer"`，若存在 `subagents.modelScope.agents.reviewer.allow`，还必须同时通过该角色级 allowlist。项目级 `.pi/settings.json` 只有在当前非交互 Pi 进程信任并加载时才生效；生效时项目级 `subagents.modelScope` 整体替换用户级同名配置。**没有有效 modelScope 或限制未启用（如 `enforce: false`）时视为无范围限制**，registry 确认仍然必需；**modelScope 存在但无法可靠判断有效配置时按 scope-unverified 处理，不得当作无限制**。已启用限制且候选不匹配 → 该档省略 `model`，reason 记 `scope-rejected`。
5. **条件注入或省略**：通过全部确认的档，把 registry 确认过的 canonical selector 以安全 JS 字符串字面量写入派发项 `model`（禁止把未经确认的环境变量原文直接拼接进 workflowScript）；任何一步无法确认的档，**省略整个 `model` 属性**（不写空字符串、不写 null），由 Pi 沿用正常 subagent model resolution chain 解析——这不保证最终模型等于父 session 模型，也不修复既有 strict modelScope 越界（后者是既有部署配置问题，不由本流程处理）。

档位映射（详见下方派发示例与 [Step 5](#step-5) / [delta-review.md](delta-review.md)）：

| 职责 | profile |
|---|---|
| CLAUDE.md checker、AGENTS.md checker、bug-scanner | fast（`PI_CR_FAST_MODEL`） |
| issue-validator ×N | fast（`PI_CR_FAST_MODEL`） |
| logic-analyzer、delta-reviewer | strong（`PI_CR_STRONG_MODEL`） |

`subagents.modelScope` 是模型范围政策，不负责选择便宜模型：`enforce: true` 时显式传入的越界模型在 child 启动前报错；`strict: true` 进一步拒绝从 agent frontmatter、`subagents.defaultModel`、父 session 或 fallback 链解析出的越界模型。`allow` 按 resolved `provider/id` 做 glob 匹配，已知 thinking 后缀（如 `:max`）匹配时被剥离，无需为后缀单独加条目。

注意：`enabledModels`（settings 顶层）是主会话模型循环候选范围，不是 subagent 的 modelScope allowlist；它可能间接影响继承父 session 模型的 child，但不能用来判断 child 是否获准派发。

task 的 prompt 模板见 [subagent-prompts.md](subagent-prompts.md) 对应小节，输入包（diff 文件路径、摘要、规范文本）以模板变量方式填入。4 个 subagent 职责：

- **CLAUDE.md checker、AGENTS.md checker**：完整 diff（或截断后的）+ 变更摘要 + PR 标题和描述 + 相关规范文件内容 + 合并形态与分支 commit subject（见下）
- **Bug scanner、Logic analyzer**：过滤掉测试文件的 diff（或截断后的）+ 变更摘要 + PR 标题和描述

两个 checker 的输入包在 [Step 2.5](#step-2-5) 结论上再补两条（父流程注入，checker 不自行探测）：

- 合并形态：{merge_strategy}（basis={basis}）
- PR 标题：{pr_title}

`inject_branch_subjects=true`（rebase / merge）时，父流程额外执行：

```bash
gh api repos/<owner>/<repo>/pulls/<PR>/commits --jq '.[].commit.message | split("\n")[0]'
```

结果作为「分支 commit subject 列表」注入 checker 输入包（rebase 不追加 `(#N)`，该列表就是落地 subject）。`inject_branch_subjects=false` 时不注入：squash 的输入包注明「本仓库按 squash 落地，分支 subject 被重写」，unknown 注明形态未知——squash 下分支 subject 不会落地，注入只会制造误报。

4 个 agent 的具体职责、输入输出契约、prompt 模板见 [subagent-prompts.md](subagent-prompts.md)：

- [claude-compliance-checker](subagent-prompts.md#claude-compliance-checker)（单实例两阶段：显式规则 → 隐含约定/反模式，#225）
- [agents-compliance-checker](subagent-prompts.md#agents-compliance-checker)
- [bug-scanner](subagent-prompts.md#bug-scanner)
- [logic-analyzer](subagent-prompts.md#logic-analyzer)

每个 Agent 输出统一的 JSON 格式问题列表：

```json
[
  {
    "description": "问题描述（1-2 句话）",
    "reason": "问题类别，如 'CLAUDE.md' / 'AGENTS.md' / 'bug' / 'logic' / 'security'",
    "file": "相对仓库根目录的文件路径",
    "lines": "行号范围，格式如 '45-52'",
    "suggestion": "可选的修复建议",
    "severity": "critical | high | medium | low（#119）",
    "blocking": false
  }
]
```

如果未发现任何问题，输出空列表 `[]`。

**severity 判定口径（#119）**：每个 issue 必须给出 `severity`，供状态报告计算 `Critical issues` 计数与 `Verdict`：

| severity | 适用 |
| ---------- | ------ |
| `critical` | 数据损坏、安全漏洞、崩溃/不可恢复错误、阻塞主流程 |
| `high` | 资源泄漏、错误处理缺失、很可能触发的边界 bug |
| `medium` | 偶发边界、逻辑健壮性、规范硬性违规（非运行时文件仅限静默损毁数据、凭据泄露或主路径必然报错，常规防御性边角归 `low`） |
| `low` | 命名/风格类规范、轻微不一致、非运行时文件的罕见前提防御性边角 |

issue-validator 验证时若 agent 未给 severity，按 `medium` 兜底。Agent 通常只需提供 severity；显式 JSON boolean `blocking` 仅用于有充分理由的策略覆盖。`build_review_body.py` 渲染时按 severity 降序排列（critical 在前），metadata `issues[]` 保留原始顺序并补齐规范化后的 `blocking`。

**为什么 CLAUDE.md checker 只派发一次（#225：两阶段合并）**：#122 曾以两个不同 framing 的 checker 做视角互补（显式规则 / 隐含约定）；#225 将其合并为单 checker——prompt 内分两阶段，先逐条核对明文规则、再切换视角检查隐含约定与反模式，视角互补保留在同一份 prompt 内，Round-1 fanout 由 5 降为 4。`reason` 仍包含 `"CLAUDE.md"`、schema 不变，下游无需改动。合并是否无损由同一真实 PR 的新旧对比验证（issue #225 验收 U1）确认后定稿。这与跨 harness 的并行审查（pi vs cc）是两个不同层次的冗余——前者在同一 skill 内部，后者跨 harness。

---

## Step 5: Issue 验证 {#step-5}

对 [Step 4](#step-4) 中发现的每一个 issue，启动一个并行 `subagent` 进行验证（`agent: "reviewer"`、`context: "fresh"`，task 为 [subagent-prompts.md#issue-validator](subagent-prompts.md#issue-validator) 的 prompt 模板 + 单个 issue 信息），N 个候选 issue 用 subagent 工具的 `workflowScript` `runs.all` 一并 fanout。

issue-validator 使用 fast profile（`PI_CR_FAST_MODEL`）：派发项复用本轮 Step 4 的 preflight 结果（见 [Step 4 模型分档 preflight](#step-4)），不在每个 validator 前重复解析。

验证 agent 输入：

- 单个 issue 的完整信息
- PR diff
- 相关规范文件内容
- 合并形态：{merge_strategy}（读 [Step 2.5](#step-2-5) 的 JSON，不重复探测；`basis` 一并传入）

验证 agent 输出 JSON `{valid: boolean, explanation: string}`。只有 `valid: true` 的 issue 才会进入下一步。`valid: false` 的 issue 被直接丢弃。

**元数据类 finding 按合并形态分流**（#253）：`{merge_strategy}=squash` 时 subject 不落地 → `valid: false`；`unknown` 时保留但强制 `severity: low` + `blocking: false`；`rebase` / `merge` 时按下方既有规则校验。细节见 [subagent-prompts.md#issue-validator](subagent-prompts.md#issue-validator)。

**核心原则（#124：按 reason 差异化精度）**：验证 agent 确认问题不是明显误读。对 `bug`/`logic`/`security` 保持宽松（宁纵不枉，只有明显误读/变更前已存在/完全假设性才标 `valid: false`）；对 `CLAUDE.md`/`AGENTS.md`（规范类，主观误报高发区）收紧——必须能在规范中**定位到具体规则**，否则标 `valid: false`，且 explanation 含 `rule_quote`/`rule_location`。这样在不损失真实缺陷召回的前提下降低喂给 fix-agent 的噪声。

---

## Step 6: 过滤与汇总 {#step-6}

对通过验证的 issue 进行后处理：

1. **丢弃无效 issue**：移除所有 `valid: false` 的 issue
2. **去重**：如果多个 issue 的 `file`、`lines`、`reason` 相同或高度相似，合并为一个
3. **排序优先级**（#119：severity 优先）：
   1. 先按 `severity` 降序（critical → high → medium → low）
   2. 再按 reason 类别：CLAUDE.md → AGENTS.md → bug → logic / security

   最终渲染顺序由 `build_review_body.py` 保证（见 [output-examples.md](output-examples.md)）。

**确定性 blocking 与收敛阻尼策略（#183 / #326）**：每个通过验证、去重后的 finding 都必须由 `issue_policy.py` 规范化 `blocking`：
1. 显式 JSON boolean 覆盖默认策略（非 boolean override 被忽略）；
2. `severity=low` 或锚定到 `CLAUDE.md`/`AGENTS.md` 的规范元数据 finding → `blocking=false`；
3. **轮次阻尼与非运行时分层（#326）**：
   - 运行时代码（`.py`/`.ts`/`.js`/`.go` 等）：Round 1–2 的 `medium`/`high`/`critical` → `blocking=true`；**Round 3+ 新发现**（`first_round >= 3`）的 `medium` 自动降为 `blocking=false`，仅 `critical`/`high` 阻塞；
   - 非运行时文件（`*.md`/`docs/`/`tests/`/`*_test.*`/`test_*.*`/`*.spec.*`）：Round 1 保留 `medium+` 阻塞，**Round 2+ 新发现**（`first_round >= 2`）的 `medium` 自动降为 `blocking=false`，仅 `critical`/`high` 阻塞；
   - **Carried 保活**：早期轮次遗留未修复的阻塞项保留其原始 `first_round`，不因 PR 进入 Round 3+ 而自动失效；
4. 旧 metadata 缺少 `blocking` 且无轮次信息时按 severity 派生（缺失/非法 severity 按 `medium` 回退，因此为 blocking）。

**advisory 降噪预算（#326）**：本轮保留的新增 `advisory` 优先控制在 **≤ 3 条最高价值建议**，丢弃低信号细枝末节；`build_review_body.py` 也会在 Markdown 折叠区对每组默认最多渲染前 **3 条**（`--max-advisories`，`0` 禁用截断，超出附一行省略说明），同时保持 `metadata issues[]` 与所有 `*_count` 为全量事实记录。

`status` 仍只表示生命周期（`status: open` / `status: resolved`），不得用 `suppressed` 表示 low 策略。`metadata issues[]` 保留所有 findings 及输入顺序；`total_issues` / `new_count` 继续记录所有 finding 的事实数量（包含 advisory），而 `blocking_open_count` / `blocking_new_count` 驱动 Status、fix 和收敛，`advisory_open_count` / `advisory_new_count` 只作披露。PR 评论把 `blocking=true` findings 放在主列表，把 `blocking=false` findings 放入折叠的 `Advisory / non-blocking findings` 小节。

去重规则：

- 如果两个 issue 指向同一个文件、同一行范围、且原因相同，视为重复
- 如果描述内容高度相似（超过 80% 相似度），也视为重复
- 合并时保留描述更详细、建议更具体的一个

**可选：跨 PR suppress（#126，默认 off，与 severity advisory 策略分离）**：只有仓库根显式提供 `.pi/cr-suppressions.json`（历史 `.claude/cr-suppressions.json` 仍可读，双路径兼容）时，去重后才调用 [scripts/apply_suppressions.py](../scripts/apply_suppressions.py) 把命中的 issue 放入脚本的 `suppressed` 输出——不计入 open、不触发 fix-agent，但仍出现在终端输出供人工核验。此处 “suppressed” 仅指 #126 的 opt-in 跨 PR 匹配，不得用于描述默认 `severity=low` 的 advisory finding。条目格式：

```json
[
  {"reason": "CLAUDE.md", "pattern": "naming", "expires": "2026-12-31", "rationale": "wontfix on #12,#18"},
  {"pattern": "ci 配置", "expires": null, "rationale": "by design"}
]
```

匹配规则：`reason` 精确匹配 AND `pattern`（描述子串、不区分大小写）命中；`expires` 过期则忽略该条。无文件 = 无抑制。**宁可漏抑不可误抑**：条目应窄；committer 仍可在 PR 评论 override。

---

## Step 7: 最终资格审查 {#step-7}

使用 `bash` 执行 `gh pr view <PR> --json state` 再次检查 PR 状态。

如果 PR 已关闭 (closed) 或已合并 (merged)，立即停止执行，**不发布评论**。

**为什么需要二次检查**：整个审查流程（特别是并行 Agent 执行）可能需要数分钟时间，在此期间 PR 状态可能发生变化。直接发布评论会污染已关闭 PR 的评论流。

---

## Step 8: 终端输出 {#step-8}

输出 Markdown 格式的审查报告到终端。完整模板与字段拼装由 [scripts/build_review_body.py](../scripts/build_review_body.py) 生成；终端输出直接使用脚本输出的 Part B（Markdown 部分）。报告主列表展示 blocking findings；所有 advisory findings 在同一 Part B 的折叠 `Advisory / non-blocking findings` 小节中展示描述、severity 和文件链接，因此终端与 PR 评论都自包含，不再使用 “suppressed low-severity” 或 “see terminal report” 措辞。

精简模板：

存在 blocking findings 时，主列表只展示 active blocking findings，并在其后完整披露 advisory findings：

```markdown
### Code Review

Found N blocking issues:

1. {description} ({reason}, {severity})

https://github.com/owner/repo/blob/{full-sha}/{file}#L{start}-L{end}

<details>
<summary>Advisory / non-blocking findings (A)</summary>

1. {advisory_description} ({reason}, low)

https://github.com/owner/repo/blob/{full-sha}/{file}#L{start}-L{end}

</details>
```

仅有 advisory findings 时：

```markdown
### Code Review

No blocking issues found. {advisory_count} advisory findings remain.

<details>
<summary>Advisory / non-blocking findings (A)</summary>

1. {advisory_description} ({reason}, low)

https://github.com/owner/repo/blob/{full-sha}/{file}#L{start}-L{end}

</details>
```

完整 Round-N 多轮格式见 [output-examples.md](output-examples.md)。

代码链接格式要求：

- 使用 `bash` 执行 `gh pr view <PR> --json headRefOid --jq '.headRefOid'` 获取 PR head SHA（40 字符）
- 链接格式必须严格为：`https://github.com/owner/repo/blob/[sha]/path#L[start]-L[end]`
- 行范围至少包含 1 行上下文（评论目标行的前后至少各 1 行）
- 仓库 owner 和 repo 名通过 `gh pr view --json headRepositoryOwner,headRepository` 获取

行号提取方法：

- 在 diff 中，新增内容以 `+` 开头，对应的行号在 diff hunk 头部标明
- 例如 `@@ -45,7 +67,9 @@` 表示旧文件从第 45 行开始，新文件从第 67 行开始
- 计算目标代码在新文件中的实际行号

---

## Step 9: 构建并发布 PR Review 评论 {#step-9}

此步骤构建包含 metadata 的结构化 review 评论，并发布到 PR。

### 9.1 构建评论 Body

调用 [scripts/build_review_body.py](../scripts/build_review_body.py)，输入 JSON 包括：

- `round`, `pr_number`, `head_sha`, `previous_head_sha`
- `repo_owner`, `repo_name`
- `issues`（含 status / resolution / committer_note / severity；构建器为每项写入规范化后的 boolean `blocking`）
- 事实计数：`resolved_count`, `acknowledged_count`, `new_count`, `total_issues`
- 工作流计数：`blocking_open_count`, `blocking_new_count`, `advisory_open_count`, `advisory_new_count`（调用方显式提供时优先，否则从 finding 列表派生）
- `timestamp`（ISO 8601）

脚本输出完整 review body，由两部分组成：

**Part A: HTML Comment Metadata（机器可读，GitHub 渲染时隐藏）**

```markdown
<!-- pi-cr-meta
{"round":N,"pr_number":...,"head_sha":"...","previous_head_sha":"...","total_issues":...,"resolved_count":...,"new_count":...,"acknowledged_count":...,"blocking_open_count":...,"blocking_new_count":...,"advisory_open_count":...,"advisory_new_count":...,"issues":[...],"timestamp":"..."}
-->
```

字段说明：

- `round`: 当前轮次（首次审查为 1，增量审查为 N+1）
- `pr_number`: PR 编号
- `head_sha`: 当前 PR head commit 的完整 SHA（40 字符）
- `previous_head_sha`: 上一轮 review 时的 head SHA（Round-1 为 null）
- `total_issues`: 当前轮次所有 active findings 总数（不含 acknowledged / wontfix；包含 blocking 与 advisory）
- `resolved_count`: 本轮标记为 resolved 的 finding 数（Round-1 为 0）
- `new_count`: 本轮所有新 findings 数（包含 blocking 与 advisory）
- `acknowledged_count`: 本轮标记为 acknowledged / wontfix 的 finding 数
- `blocking_open_count`: 当前 active findings 中 `blocking=true` 的数量
- `blocking_new_count`: 本轮新 findings 中 `blocking=true` 的数量
- `advisory_open_count`: 当前 active findings 中 `blocking=false` 的数量
- `advisory_new_count`: 本轮新 findings 中 `blocking=false` 的数量
- `issues`: finding 数组，每个元素含 `status`（"open"/"resolved"）、`resolution`（"acknowledged"/"wontfix"/"resolved"/null）、`committer_note`（string 或 null）、`severity`（"critical"/"high"/"medium"/"low"，#119，缺省 medium）以及规范化后的 boolean `blocking`

Round-1 的 open/new 口径都来自 `issues[]`。Round-N 的 metadata 和 Part B 必须使用同一个 canonical collection：非空 `issues[]` 优先作为 current collection，并以 `first_round == round` 判定 new、其余 active findings 判定 carried；旧 finding 缺 `first_round` 时，可用与 `new_issues` 相同的稳定 identity（优先 `id`，否则 description/reason/file/lines）作为兼容 fallback。仅当 `issues[]` 为空时，才以 `unresolved_issues + new_issues` 派生 current，并由两个 bucket 直接区分 carried/new；派生后的 normalized current 必须写回本轮 metadata `issues[]`，供下一轮恢复，不能只用于当轮计数/渲染。显式 count 值沿用现有规则并保持权威。

- `timestamp`: ISO 8601 格式时间戳

**Part B: Markdown 人类可读部分**

模板分三种：Round-1、Round-N（增量）、All-resolved。Round-N 的摘要必须分别披露 `Still open: X blocking; Y advisory` 与 `New issues found: X blocking; Y advisory`；折叠 advisory 小节再按 `Carried from previous rounds` / `New this round` 分组，不能用合并计数掩盖本轮新增 low finding。三种完整模板见 [output-examples.md](output-examples.md)。

### 9.2 发布 Review 评论

使用 `bash` 执行：

```bash
# 将 review body 写入临时文件（避免 shell 转义和长命令问题）
python scripts/build_review_body.py < input.json > /tmp/pi-cr-{pr_number}.md
gh pr review <PR> --comment --body-file /tmp/pi-cr-{pr_number}.md
```

注意：

- 每轮审查都发布**新评论**，不编辑旧评论。原因：metadata 是审查历史的事实记录，覆写会丢失中间状态
- 必须包含 `"🤖 Generated with pi-coding-agent"` 标识，用于后续识别（脚本已固化）
- 必须包含 `"### Code Review | Round-{N}"` 标题（脚本已固化）
- 此步骤必须执行：只要资格审查通过，无论是否发现问题，都必须发布评论
- 如果 `gh pr review` 命令失败，向用户报告错误详情，不重复尝试

---

## Step 10: 状态报告输出 {#step-10}

每次审查结束时，无论发现问题与否，都必须输出状态报告到终端。状态报告是供 PJob 调度器（zima daemon 或 webhook-server）和 fix agent 消费的机器可读摘要。

调用 [scripts/render_status_report.py](../scripts/render_status_report.py) 生成。

### 输出时机

以下情况均须输出状态报告：

- [Step 0](#step-0-3) 检测到无新 commit → 输出当前 open findings 状态，Status: `NO_NEW_COMMITS`
- [Step 6](#step-6) 过滤后存在 open blocking findings → 输出问题统计，Status: `NEEDS_FIX`
- [Step 6](#step-6) 过滤后无 open blocking findings → Status: `PASS`；若仍有 advisory findings，表述为 “no blocking issues”，不得声称所有 findings 已解决
- PR 在 [Step 7](#step-7) 被判定为已关闭/已合并 → 已停止，**不输出**状态报告

### 状态报告格式

```
=== CR Batch Status Report ===
PR: #{pr_number} | Round: {round} | Head SHA: {head_sha}
Previous Head SHA: {previous_head_sha}
Total open issues: {open_count}
- New this round: {new_count}
- Still open from previous: {unresolved_count}
- Resolved this round: {resolved_count}
- Acknowledged / Won't Fix: {acknowledged_count}
Blocking open issues: {blocking_open_count}
- New blocking this round: {blocking_new_count}
Advisory open issues: {advisory_open_count}
- New advisory this round: {advisory_new_count}
Status: {status}
Critical issues: {critical_count}
Verdict: {verdict}
================================
```

字段说明：

- `Total open issues` / `New this round`：事实计数，包含 blocking 与 advisory（不含 acknowledged / wontfix）
- `Blocking open issues` / `New blocking this round`：工作流计数，分别对应 `blocking_open_count` / `blocking_new_count`
- `Advisory open issues` / `New advisory this round`：披露计数，分别对应 `advisory_open_count` / `advisory_new_count`
- `Critical issues`：当前 open 且 blocking 的 findings 中 `severity=critical` 的数量（#119，向后兼容：未提供视为 0）
- `Status` 枚举三态（不变，PJob 调度器仍 grep 此行）：
  - `NEEDS_FIX` — `blocking_open_count > 0`
  - `PASS` — `blocking_open_count == 0`（可能仍有 open advisory 或 acknowledged findings）
  - `NO_NEW_COMMITS` — Step 0 检测到无新 commit
- `Verdict`（#119，不替换三态；由 `Status` + `critical_count` + `blocking_open_count` 派生）：
  - `SKIP` — NO_NEW_COMMITS
  - `BLOCK_MERGE` — blocking critical count > 0
  - `READY_TO_MERGE` — `blocking_open_count == 0`
  - `MERGE_WITH_CAUTION` — 其余（有 open blocking findings 但无 blocking critical）

`critical_count` 由 Step 6 汇总后的 open blocking findings 中 severity=critical 的个数得出。调用 `render_status_report.py` 时继续传 `open_count` / `new_count` 作为全量事实计数，并传入四个 blocking/advisory count。新字段存在时，renderer 防御性地从 `blocking_open_count` 派生 NEEDS_FIX/PASS（保留 NO_NEW_COMMITS）；旧 caller 完全缺少 blocking 字段时，回退到旧语义，把 `open_count` / `new_count` 当作 blocking counts 并保留其 Status。

**部分覆盖提示（#120）**：若 [Step 3.5](#step-3-5) 的 `--meta-file` 指示 `diff_truncated: true`，把 `diff_truncated` / `covered_files` / `total_files` 传入 `render_status_report.py`，报告会在 `Verdict:` 之后追加：

```
Diff truncated: yes
Coverage: 7/10 files
```

调度器据此识别"本轮 0 finding 但 diff 被截断、覆盖不全"，不会把截断导致的空结果误读为"全量审查通过"。未提供这些字段时省略（向后兼容）。

**模型 fallback note（#224）**：仅当已配置（非空）的档位在 preflight 中失败时，向 `render_status_report.py` 传入 `note`，固定格式：

```text
model profile fallback: <tier>=resolution-chain (<reason>)
```

reason 取 preflight 结果：`invalid` / `registry-unavailable` / `scope-rejected` / `scope-unverified`。两档同时 fallback 时合并为一条（以 `; ` 分隔），例：

```text
model profile fallback: fast=resolution-chain (invalid); strong=resolution-chain (scope-rejected)
```

未启用的档（未配置或空白）不出现、不记 fallback，报告保持静默；正常 enabled 档同样静默。`resolution-chain` 只表示派发项省略了 per-run `model` 属性（由 Pi 正常 resolution chain 解析），不表示最终模型一定是父 session 模型。模型 fallback note 与上文 `Diff truncated` / `Coverage` 提示相互独立、可同时存在（note 与 coverage 是 renderer 的不同输入字段）。

**机器可读 trailer（#176）**：`render_status_report.py` 会在分隔线 `====` 之后追加 `<zima-review><verdict>approved|needs_fix</verdict><summary>...</summary></zima-review>` XML——zima executor 靠它驱动 postExec 标签流转（pi 型 agent 的 CR PJob 必需）；`Status:` 行与报告块形状不变，PJob 调度器的 grep 契约不受影响。

### 用途

- **zima 调度器**：根据 blocking-aware `Status` 决策是否调度 fix agent
  - `NEEDS_FIX` → 调度 fix agent，只修复 `status: open` 且 effective `blocking=true` 的 findings
  - `PASS` → 当前 PR 无 blocking work；advisory findings 可继续保留
  - `NO_NEW_COMMITS` → 本轮跳过，等待下次调度
  - 可选：消费 `Verdict` 行优先处理 `BLOCK_MERGE`（有 blocking critical）的 PR
- **fix agent**：只消费当前 open blocking findings，不把未 override 的 low advisory 当作必修项
- **人工查看**：一目了然了解当前审查状态
