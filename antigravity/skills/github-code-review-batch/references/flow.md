# Flow: github-code-review-batch (Antigravity / agy)

本文件包含 SKILL.md 主流程总览中各 Step 的详细规则。SKILL.md 通过锚点引用本文件具体小节。

> **跨仓库脚本与临时目录约定**：
> - `<skill-dir>` 指本技能根目录（`<zima-blue-cli>/antigravity/skills/github-code-review-batch`）。所有脚本调用统一写作 `python3 <skill-dir>/scripts/run_cr_script.py <script_name.py> ...`，由薄分发器路由至单一事实源并为前缀脚本自动注入 `--meta-prefix agy-cr-meta --bot-marker "Generated with Antigravity"`。
> - 本文件命令示例以 POSIX bash 为基准；每次执行应使用独占临时目录（如 `TMP_DIR="$(mktemp -d)"` 并在退出时 `rm -rf "$TMP_DIR"`，或在单条复合命令中设 `trap 'rm -rf "$TMP_DIR"' EXIT`）。在原生 Windows（无 bash）环境下，用 `python3 -c "import tempfile; print(tempfile.mkdtemp(prefix='agy-cr-'))"` 等价创建临时目录并在结束时清理。**严禁在目标仓库目录内写任何临时文件，也严禁调用 `write_file` / `edit_file` / `ask_question`。**

---

## Step 0: 审查类型判断 {#step-0}

本 Skill 为非监听模式，每次调用都是独立短会话。状态完全通过 PR 评论中的 metadata 持久化。在正式审查之前，判断本次审查的类型：首次完整审查，还是基于前一轮 metadata 的增量审查。

### 0.1 检测 previous review metadata {#step-0-1}

使用 `run_command` 执行：

```bash
gh pr view <PR> --json reviews | python3 <skill-dir>/scripts/run_cr_script.py parse_metadata.py
```

脚本返回最新一条 Antigravity 评论的 `agy-cr-meta` JSON（无则返回 `{}`）。

脚本内部规则（由 `run_cr_script.py` 自动注入前缀参数）：

1. 评论 body 包含 `"Generated with Antigravity"`
2. 评论 body 包含 `"<!-- agy-cr-meta"`
3. 按 `submittedAt` / `submitted_at` 排序，取最新一条
4. 用正则 `<!--\s*agy-cr-meta\s*\n(.*?)\n\s*-->` 提取 JSON

得到 metadata 字段：`round`, `head_sha`, `previous_head_sha`, `issues` 等。

### 0.2a 读取并解析 committer 回应 {#step-0-2a}

对于增量审查，在提取 `previous_issues` 后，需要读取 committer 对上一轮 issues 的回应，避免重复标记已解释/已拒绝修复的问题。

**执行步骤：**

1. 使用 `run_command` 执行以下命令获取结构化评论（不要用人类可读的 `--comments` 纯文本，也不要把 `--comments` 与 `--json` 混用）：

```bash
gh pr view <PR> --json comments --jq '[.comments[] | {author: .author.login, createdAt: .createdAt, body: .body}]'
```

2. 过滤掉所有 AI CR 评论（Antigravity 版包含 `"Generated with Antigravity"`，Pi 版包含 `"Generated with pi-coding-agent"`，Claude Code 版包含 `"Generated with Claude Code"`，Kimi 版包含 `"<!-- kimi-cr-meta"`），保留 committer / human reviewer 的评论。各 harness 的审查结论互不参考，保证审查独立性。
3. 对每个 `status="open"` 的 previous issue，检查 committer 评论中是否提及该 issue：
   - 匹配方式：issue 描述前 10 个单词、或 `file:lines` 组合、或 `"issue-{id}"` 引用
4. **分类 committer 回应**（关键词匹配，不区分大小写）：

| 信号关键词 | 分类 (`resolution`) | 处理方式 |
| ----------- | --------------------- | --------- |
| "wontfix", "won't fix", "by design", "intentional", "not a bug", "不需要修复", "不修复", "设计如此" | `wontfix` | 标记为 acknowledged，不列入 "Still open" |
| "fixed", "已修复", "done", "resolved", "addressed" | `resolved` | 标记 `status="resolved"`（delta-reviewer 再验证） |
| "clarify", "说明", "actually", "context:", "returns", "只返回", "strictly" | `clarified` | 添加 `committer_note`，传递给 delta-reviewer |
| 无明确信号 | `null` | 无变化，按原有流程处理 |

5. 当分类为 `wontfix` 或 `clarified` 时，在对应 issue 上增加字段：
   - `resolution`: `"acknowledged"` / `"wontfix"` / `"resolved"` / `null`
   - `committer_note`: committer 评论中的相关原文片段

**确定性预筛脚本**：关键词表与三种匹配键（`issue-{id}` / `file:lines` / 描述前若干 token）固化在共享脚本 `match_committer_response.py` 中（优先级 resolved > clarified > wontfix），可通过 `python3 <skill-dir>/scripts/run_cr_script.py match_committer_response.py` 做候选预筛，再对歧义做最终裁决。不确定时优先分类为 `clarified` 而非 `wontfix`。

### 0.3 判断分支 {#step-0-3}

**有 previous review metadata？**

- 是 → 使用 `run_command` 执行 `gh pr view <PR> --json headRefOid --jq '.headRefOid'` 获取当前 head SHA
  - 当前 SHA == `previous_head_sha` → **无新 commit**
    - 输出：`"No new commits since Round-{round} review. Previous issues may still be open."`
    - 列出仍 `status: open` 的 findings（排除已标记 `resolution="acknowledged"` / `"wontfix"` 的），并区分 blocking 与 advisory
    - 输出【状态报告】（见 [Step 10](#step-10)），Status: `NO_NEW_COMMITS`；是否仍需 fix 由 open blocking findings 决定
    - 结束
  - 当前 SHA != `previous_head_sha` → **有新 commit**
    - 标记当前为 `Round = round + 1`
    - 提取 `previous_issues = issues`
    - 执行 [Step 0.2a](#step-0-2a)：读取并解析 committer 对上一轮 issues 的回应，更新 `previous_issues` 的 `resolution` 和 `committer_note` 字段
    - 进入【增量审查流程】（见 [delta-review.md](delta-review.md)），跳过 Step 2.5 与 Step 3–5
- 否 → 首次审查 → 走完整流程（Round = 1）；`metadata_state=empty`，Step 1 允许运行 trivial precheck

### 0.4 异常情况 {#step-0-4}

- **Metadata 字段部分损坏但能拿到 round**：以读到的 round 为底线，本轮取 `round + 1`，其余字段按 fallback 默认（如 `previous_head_sha=null`，`previous_issues=[]`），输出警告
- **Metadata 完全无法解析（连 round 都拿不到）**：报错并停止执行。**不再静默 fallback 到 Round-1**，因为对已存在 Round-N 历史的 PR 重置 round 会破坏外部调度器的状态机
- `gh pr view --json reviews` 失败 → 视为无 previous review，继续正常 Round-1 流程；但此时 metadata 状态未知（`unavailable`），Step 1 不得运行 trivial precheck，不得走 approved 快速路径

---

## Step 1: PR 资格审查 {#step-1}

### 1.0 确定性 trivial precheck（仅首轮，metadata_state=empty）

只有 Step 0 确认无 previous `agy-cr-meta`（`metadata_state=empty`）的首轮才运行本小节；`NO_NEW_COMMITS`、delta-review、metadata 状态未知（`unavailable`）分支不运行。

使用 `run_command` 执行（PR 引用必须带引号，`owner/repo#N` 未引用时 `#` 会被 shell 当作注释起点）：

```bash
set +e
python3 <skill-dir>/scripts/run_cr_script.py trivial_check.py "<PR>" --report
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
    # 脚本/API/分发器异常（exit 2），记录 stderr 后继续下方检查（fail-open）
    :
fi
```

`run_cr_script.py` 原样透传退出码 `0`/`1`/`2`（若分发器本身缺目录或参数非法也会返回 `2` 并在 stderr 以 `run_cr_script:` 开头提示）。trivial 判定权完全属于 `trivial_check.py`（v1 规则：OPEN + 非 draft + 完整文件列表 + 无 rename/copy + 全部变更文件以 `.md` 结尾）。LLM 不得自行宣布 trivial。

### 1.1 其余资格检查

使用 `run_command` 执行 `gh pr view <PR> --json state,isDraft,title,body` 检查 PR 状态。

检查以下任一条件：

- PR 是否已关闭（`state: CLOSED` 或 `MERGED`）
- PR 是否为草稿（`isDraft: true`）
- PR 是否是自动化 PR（PR 标题或描述包含 `"automated"`、`"bot"` 等标识）

如果上述任一条件为真，立即停止执行，向终端说明原因，不继续审查。

**为什么不检查"是否已有 bot 评论"**：与监听模式不同，非监听模式下同一 PR 会被外部调度器多次审查（首次 → 增量 → 增量...），这是预期行为。Step 0 会通过 metadata 和 SHA 对比自动判断是首次审查还是增量审查。

**为什么不跳过 AI 生成的 PR**：AI 生成的 PR 也可能存在规范违规或逻辑错误，因此不跳过。

---

## Step 2: 收集项目规范 {#step-2}

使用 `run_command` 执行 `gh pr diff <PR> --name-only` 获取变更文件列表。

根据变更文件路径，检查并读取以下规范文件（先用 `run_command` 的 `ls` / `test -f` 确认存在，再用 `read_file` 读取）：

- 根目录的 `CLAUDE.md`
- 根目录的 `AGENTS.md`
- 变更文件所在子目录及各级祖先目录的 `CLAUDE.md`
- 变更文件所在子目录及各级祖先目录的 `AGENTS.md`

例如，如果变更文件为 `src/utils/helpers.py`，则需要检查：

- `./CLAUDE.md`
- `./AGENTS.md`
- `./src/CLAUDE.md`
- `./src/AGENTS.md`
- `./src/utils/CLAUDE.md`
- `./src/utils/AGENTS.md`

将读取到的规范文件内容汇总为规范上下文，供后续审查视角使用。如果某目录下没有规范文件，则跳过。

**冲突处理**：子目录的规范文件优先于父目录。如果存在冲突，以最深目录的规范为准。

---

## Step 2.5: 合并形态探测 {#step-2-5}

在开始多视角审查之前先确定本仓库的 PR 落地形态（`squash` / `rebase` / `merge` / `unknown`）。元数据类规则（commit subject 格式、`(#N)` 尾号）是否成立完全取决于这个形态：squash 下分支 subject 被重写，rebase/merge 下原样落地。各审查角色不得自行猜测（见 [Step 4](#step-4) 输入边界）。

**执行范围**：Step 2.5 仅完整轮执行（Round-1 全量审查）；增量轮按 [Step 0](#step-0) 分支跳过 Step 2.5 与 Step 3–5。

使用 `run_command` 在本轮独占临时目录 `$TMP_DIR` 中执行：

```bash
python3 <skill-dir>/scripts/run_cr_script.py merge_strategy.py \
    --repo <owner>/<repo> --pr <PR> \
    --json-out "$TMP_DIR/merge-strategy.json"
```

stdout 恰一行：`merge_strategy=<strategy> basis=<basis>`；完整 payload（`evidence` / `policy`）写入 `$TMP_DIR/merge-strategy.json`，供 [Step 4](#step-4) / [Step 5](#step-5) 使用（**不重复探测**）。

**策略表**（脚本 `policy` 字段派生，按 `merge_strategy` 注入 checker）：

| strategy | 注入分支 commit subject | 校验 PR 标题 | 元数据类 finding 上限 |
|---|---|---|---|
| `squash` | 否（subject 被重写） | 是（只查 type token；`(#N)` 由 GitHub 自动追加） | `severity: low` |
| `rebase` | 是（subject 原样落地、无自动 `(#N)`） | 否 | `severity: low` |
| `merge` | 是 | 否 | `severity: low` |
| `unknown` | 否 | 是（只查 type token） | `severity: low` |

所有形态下元数据类 finding 都是 `severity: low`（advisory，不派生 blocking）；确需阻断时必须显式 `blocking: true` 并在 description 说明理由。

**失败不阻塞**：`gh` 未认证 / 离线 / payload 异常 → `strategy=unknown`、`basis=probe-failed`，脚本 exit 0，流程按 `unknown` 继续。

---

## Step 3: 获取 PR 摘要 {#step-3}

使用 `run_command` 获取 PR 标题、描述与 diff，按 [subagent-prompts.md#summarizer](subagent-prompts.md#summarizer) 契约直接生成一段不超过 300 字的中文变更摘要，帮助后续审查视角快速理解变更意图。

---

## Step 3.5: Diff 预处理 {#step-3-5}

在进入多视角审查之前，调用 `compress_diff.py` 执行源码优先重排（**源码 → tests → docs 殿后**）与长度兜底，避免文档类大 diff 挤占预算。

使用 `run_command` 按职责生成两份预处理 diff（写入 `$TMP_DIR`）：

- CLAUDE.md checker、AGENTS.md checker：接收**完整 diff**，预算 20K

```bash
gh pr diff <PR> | python3 <skill-dir>/scripts/run_cr_script.py compress_diff.py \
    --max-len 20000 --meta-file "$TMP_DIR/diff-meta-full.json" > "$TMP_DIR/diff-full.txt"
```

- Bug scanner、Logic analyzer：接收**过滤测试文件后的 diff**，预算 12K

```bash
gh pr diff <PR> | python3 <skill-dir>/scripts/run_cr_script.py compress_diff.py \
    --filter-tests --max-len 12000 --meta-file "$TMP_DIR/diff-meta-code.json" > "$TMP_DIR/diff-code.txt"
```

用 `read_file` 读取 `$TMP_DIR/diff-full.txt`、`$TMP_DIR/diff-code.txt` 与对应 `diff-meta-*.json`。若任一 meta 指示 `diff_truncated: true`，须把截断状态与覆盖文件数传入 [Step 10](#step-10) 的 `render_status_report.py`，显式披露部分覆盖。

---

## Step 4: 确定性 tool-layer + 4 视角审查 {#step-4}

### 4.1 确定性 tool-layer（必做，且必须限定变更文件交集）

在进入 LLM 视角审查之前，先使用 `run_command` 运行 `run_tool_layer.py`——按仓库 manifest 自动探测并执行 `ruff` / `mypy` / `tsc` / `eslint`（缺失则静默降级）。它用零误报工具吃掉“缺失导入 / 未解析引用 / 类型错误 / 语法错误”，产出 reason 为 `lint` / `typecheck` 的 issue，与下面 4 视角的结果一起进入 [Step 5](#step-5) / [Step 6](#step-6)。

**必须限定在 PR 变更文件交集内**（推荐用 stdin JSON，避免文件名含空格或空列表导致 `xargs` 异常）：

```bash
python3 -c '
import json, subprocess, sys
files = [ln for ln in subprocess.check_output(["gh", "pr", "diff", sys.argv[1], "--name-only"], text=True).splitlines() if ln.strip()]
print(json.dumps({"repo_root": ".", "changed_files": files}))
' "<PR>" | python3 <skill-dir>/scripts/run_cr_script.py run_tool_layer.py
```

### 4.2 准备规范检查的合并形态输入

读取 Step 2.5 产出的 `$TMP_DIR/merge-strategy.json`：
- 合并形态：`{merge_strategy}`（`basis={basis}`）
- PR 标题：`{pr_title}`
- 当 `policy.inject_branch_subjects == true`（`rebase` / `merge`）时，额外执行：

```bash
gh api repos/<owner>/<repo>/pulls/<PR>/commits --jq '.[].commit.message | split("\n")[0]'
```

结果作为「分支 commit subject 列表」注入两个规范检查视角；当 `inject_branch_subjects == false`（`squash` / `unknown`）时不注入，并注明形态结论。

### 4.3 执行 4 个审查视角

**默认形态（单会话顺序执行，推荐）**：在同一会话内，依次按 [subagent-prompts.md](references/subagent-prompts.md) 中四个角色的完整契约独立产出候选 findings，严禁合并省略任何视角：

1. [claude-compliance-checker](subagent-prompts.md#claude-compliance-checker)（单角色两阶段：阶段 1 显式规则 → 阶段 2 隐含约定/反模式；使用 `$TMP_DIR/diff-full.txt` + CLAUDE.md + 合并形态）
2. [agents-compliance-checker](subagent-prompts.md#agents-compliance-checker)（使用 `$TMP_DIR/diff-full.txt` + AGENTS.md + 合并形态）
3. [bug-scanner](subagent-prompts.md#bug-scanner)（使用 `$TMP_DIR/diff-code.txt`；不重复 tool-layer 覆盖的缺失导入/类型错误）
4. [logic-analyzer](subagent-prompts.md#logic-analyzer)（使用 `$TMP_DIR/diff-code.txt` + PR 摘要；聚焦资源泄漏、错误处理缺失、安全漏洞、竞态与边界）

**可选扩展（子代理派发）**：仅当调用方显式要求 fresh-context 隔离时，可通过只读 `invoke_subagent`（`TypeName: "research"`）分派上述 4 个角色；若子代理调用失败或超时，必须在主会话内补齐该视角审查，不得静默丢失覆盖度。

每个视角产出统一 JSON 结构：

```json
[
  {
    "description": "问题描述（1-2 句话）",
    "reason": "问题类别，如 'CLAUDE.md' / 'AGENTS.md' / 'bug' / 'logic' / 'security'",
    "file": "相对仓库根目录的文件路径",
    "lines": "行号范围，格式如 '45-52'",
    "suggestion": "可选的修复建议",
    "severity": "critical | high | medium | low"
  }
]
```

**severity 判定口径**：

| severity | 适用 |
| ---------- | ------ |
| `critical` | 数据损坏、安全漏洞、崩溃/不可恢复错误、阻塞主流程 |
| `high` | 资源泄漏、错误处理缺失、很可能触发的边界 bug |
| `medium` | 偶发边界、逻辑健壮性、规范硬性违规（非运行时文件仅限静默损毁数据、凭据泄露或主路径必然报错，常规防御性边角归 `low`） |
| `low` | 命名/风格类规范、轻微不一致、元数据类 finding、非运行时文件的罕见前提防御性边角 |

---

## Step 5: Issue 验证 {#step-5}

对 [Step 4](#step-4) 汇总出的每一条候选 issue，按 [subagent-prompts.md#issue-validator](references/subagent-prompts.md#issue-validator) 契约逐条核验（单会话下以独立批判视角逐条复核源码/diff 与规范原文，不因自己刚发现就放水；如启用了可选子代理模式，可用 `invoke_subagent` `TypeName: "research"` 验证）。

验证输入包括：单个 issue、PR diff、相关规范文件内容、Step 2.5 的 `{merge_strategy}` 与 `{basis}`。

输出 `{valid: boolean, explanation: string}`，只有 `valid: true` 的 issue 进入下一步：

- **`bug` / `logic` / `security`**：保持宽松（宁纵不枉），仅当明显误读代码、问题在变更前已存在且 PR 未触及、或完全假设性场景时标记 `valid: false`
- **`CLAUDE.md` / `AGENTS.md`**：收紧精度——必须能在规范文件中**定位到具体规则**（`explanation` 含 `rule_quote` 或 `rule_location`），无法定位具体规则的一律 `valid: false`
- **元数据类 finding 按合并形态分流**：
  - `squash` 且针对分支 commit subject → `valid: false`（`merge_strategy=squash: branch subjects are rewritten on squash merge`）；针对 PR 标题 type token 按既有规范规则校验
  - `unknown` → 保留，强制 `severity: low` + `blocking: false`
  - `rebase` / `merge` → 按既有规范类规则校验

---

## Step 6: 过滤与汇总 {#step-6}

对通过验证的 issue 进行后处理：

1. **丢弃无效 issue**：移除所有 `valid: false` 的 issue
2. **去重**：同一文件、同一行范围、相同 reason，或描述相似度 >80% 的合并为一条，保留描述更具体的一条
3. **排序优先级**：`build_review_body.py` 渲染时按 `severity` 降序（critical → high → medium → low），再按 reason 类别（CLAUDE.md → AGENTS.md → bug → logic / security）

**确定性 blocking 与收敛阻尼策略（#183 / #326）**：每个通过验证、去重后的 finding 均由共享脚本 `issue_policy.py` 规范化 `blocking`：
1. 显式 JSON boolean 优先（非 boolean override 被忽略）；
2. `severity=low` 或锚定到 `CLAUDE.md`/`AGENTS.md` 的元数据 finding → `blocking=false`；
3. **轮次阻尼与非运行时分层（#326）**：运行时代码在 **Round 3+** 新发现（`first_round >= 3`）的 `medium` 自动降为 `blocking=false`（仅 `critical`/`high` 阻塞）；非运行时文件（`*.md`/`docs/`/`tests/`/`*_test.*`/`test_*.*`/`*.spec.*`）在 **Round 2+** 新发现（`first_round >= 2`）的 `medium` 自动降为 `blocking=false`；早期未修复的 carried 阻塞项保活不变；
4. 缺失/非法 severity 按 `medium` 回退。

**advisory 降噪预算（#326）**：本轮新增 advisory 优先保留 **≤ 3 条最高价值建议**；`build_review_body.py` 也会在 Markdown 折叠区每组默认最多渲染前 **3 条**（`--max-advisories`，`0` 禁用截断），同时保持 `metadata issues[]` 与全量事实计数不变。

`status` 仅表示生命周期（`open` / `resolved`）。`metadata issues[]` 保留所有 findings；`total_issues` / `new_count` 保留全量事实计数，`blocking_open_count` / `blocking_new_count` 驱动 Status、fix 与收敛，`advisory_open_count` / `advisory_new_count` 只作披露。

**可选：跨 PR suppress（默认 off）**：检查目标仓库根目录是否存在 `.gemini/cr-suppressions.json`（若不存在，依次兼容回退检查 `.pi/cr-suppressions.json`、`.claude/cr-suppressions.json`）。只有文件存在时，才调用 `run_cr_script.py apply_suppressions.py` 过滤显式抑制条目；文件缺失或格式损坏时视为无抑制，正常审查。

---

## Step 7: 最终资格审查 {#step-7}

使用 `run_command` 执行 `gh pr view <PR> --json state --jq '.state'` 再次检查 PR 状态。

如果 PR 已关闭（`CLOSED`）或已合并（`MERGED`），立即停止执行，**不发布评论、不输出状态报告**。

---

## Step 8: 终端输出 {#step-8}

输出 Markdown 格式的审查报告到终端，直接使用 Step 9 由 `build_review_body.py` 生成的 Part B（Markdown 部分），确保终端报告与 PR 评论完全一致且自包含（含阻塞项主列表与折叠的 `Advisory / non-blocking findings` 小节）。完整样例见 [output-examples.md](references/output-examples.md)。

代码链接格式硬性要求（脚本已固化，输入必须提供完整 40 字符 `head_sha`、`repo_owner`、`repo_name`）：
- `https://github.com/owner/repo/blob/[40-char-sha]/path#L[start]-L[end]`
- 通过 `gh pr view <PR> --json headRefOid,headRepositoryOwner,headRepository` 获取精确值

---

## Step 9: 构建并发布 PR Review 评论 {#step-9}

### 9.1 构建评论 Body

将汇总后的 JSON 写入 `$TMP_DIR/review-input.json`（通过 `run_command` 的 heredoc / python，**禁止使用 `write_file`**），然后调用共享构建器：

```bash
python3 <skill-dir>/scripts/run_cr_script.py build_review_body.py \
    < "$TMP_DIR/review-input.json" > "$TMP_DIR/review-body.md"
```

输出由两部分组成：
- **Part A**：`<!-- agy-cr-meta\n{...}\n-->` 机器可读 HTML 注释 metadata
- **Part B**：Markdown 人类可读审查正文，末尾固定署名 `🤖 Generated with Antigravity`

### 9.2 发布 Review 评论

使用 `run_command` 执行：

```bash
gh pr review <PR> --comment --body-file "$TMP_DIR/review-body.md"
```

注意：
- 每轮审查都发布**新评论**，不编辑旧评论
- 只要资格审查通过（非 trivial 快速路径），无论是否发现问题，都必须发布评论
- 如果 `gh pr review` 失败，直接向终端报告错误详情，不重复尝试

---

## Step 10: 状态报告输出 {#step-10}

每次审查结束时（除 Step 7 拦截 PR 已关闭/合并外），必须调用 `render_status_report.py` 生成状态报告并**原样输出到终端**：

```bash
python3 <skill-dir>/scripts/run_cr_script.py render_status_report.py < "$TMP_DIR/status-input.json"
```

输出时机与 `Status:` 三态契约：
- Step 0 检测到无新 commit → `Status: NO_NEW_COMMITS`
- Step 6 过滤后 `blocking_open_count > 0` → `Status: NEEDS_FIX`
- Step 6 过滤后 `blocking_open_count == 0` → `Status: PASS`（若有 advisory findings，表述为 “no blocking issues”）

`render_status_report.py` 输出包含：
- `Status: <NEEDS_FIX|PASS|NO_NEW_COMMITS>`
- `Critical issues: <N>`
- `Verdict: <SKIP|BLOCK_MERGE|READY_TO_MERGE|MERGE_WITH_CAUTION>`
- （如发生截断）`Diff truncated: yes` 与 `Coverage: <covered>/<total> files`
- 分隔线 `================================` 之后的 `<zima-review><verdict>approved|needs_fix</verdict><summary>...</summary></zima-review>` XML trailer

收尾时清理本轮 `$TMP_DIR`，确保不在磁盘遗留中间文件。
