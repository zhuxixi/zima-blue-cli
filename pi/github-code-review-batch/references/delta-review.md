# Delta Review Flow

当 [Step 0](flow.md#step-0-3) 检测到 PR 有新的 commit（相对于上一轮 review）时，执行**增量审查**而非完整审查。本流程替代完整流程中的 [Step 3](flow.md#step-3) – [Step 5](flow.md#step-5)。

---

## 适用场景

- [Step 0](flow.md#step-0-3) 检测到 previous review metadata 且当前 head SHA != `previous_head_sha`

---

## 输入
> **输入边界（#253）**：增量轮不跑 Step 2.5，输入包里没有 `{merge_strategy}`，也没有分支
> commit subject 列表。**不得**自行执行 `git log` / `gh pr view --json commits` 取 commit 元数据；
> commit/PR 元数据类规则（subject 格式、`(#N)` 尾号）不在增量审查范围内——只审代码 diff 与
> 既有 issue 的解决状态。


- `previous_issues`：从上一轮 metadata 提取的问题列表（含 `id`, `description`, `reason`, `file`, `lines`, `status`, `first_round`, `severity`），新 metadata 含 boolean `blocking`；旧 metadata 缺少时按 severity 派生。列表还可能含 `resolution` 和 `committer_note` 字段（由 [Step 0.2a](flow.md#step-0-2a) 填充）
- `previous_head_sha`：上一轮 review 时的 head SHA
- `current_head_sha`：当前 PR head SHA
- PR 完整 diff（`gh pr diff` 输出）
- 相关规范文件（CLAUDE.md / AGENTS.md）

---

## 执行步骤

### Step Δ0: 模型分档 preflight（#224）

增量轮入口执行一次 preflight（流程同 [flow.md Step 4 模型分档 preflight](flow.md#step-4)），本文件所有 Round-2 派发复用同一结果：

- **delta-reviewer** 使用 strong profile（`PI_CR_STRONG_MODEL`）
- **Δ2a bug-scanner** 使用 fast profile（`PI_CR_FAST_MODEL`）
- **Δ2a logic-analyzer** 使用 strong profile（`PI_CR_STRONG_MODEL`）

档位判定与 fallback 语义以 [flow.md Step 4](flow.md#step-4) 为单一事实源；不因增量轮重新读取或猜测另一套模型。

### Step Δ1: 获取完整 diff

使用 `bash` 执行 `gh pr diff <PR>` 获取完整 diff。

### Step Δ2: 启动 delta-reviewer Agent

使用 `subagent` 启动 [delta-reviewer](subagent-prompts.md#delta-reviewer)（前台 1 个，`agent: "reviewer"`、`context: "fresh"`），输入：
- PR 完整 diff
- `previous_issues` 列表
- `previous_head_sha`
- `current_head_sha`
- 相关规范文件内容

delta-reviewer 使用 strong profile（`PI_CR_STRONG_MODEL`），复用 [Step Δ0](#step-Δ0) 的 preflight 结果。

### Step Δ2a: 条件门控扫描新增 hunk（#123 / #326，防回归且控成本）

delta-reviewer 专注旧 issues 的 resolved / acknowledged / unresolved 对比（需连贯上下文）；但**修复 commit 的运行时代码变更仍是回归高发区**。为避免纯文档或小修复也拉起重度扫描，本步先用 [Step 3.5](flow.md#step-3-5) 的 `compress_diff.py --filter-tests --meta-file /tmp/pi-cr-delta-meta.json` 预处理增量 diff（`previous_head_sha..current_head_sha`），并依据 `delta-meta.json` 里的 `runtime_files` 与 `runtime_added_lines` 确定性分流（#326）：

```bash
git -C <repo> diff <previous_head_sha> <current_head_sha> \
    | python scripts/compress_diff.py --filter-tests --max-len 12000 \
        --meta-file /tmp/pi-cr-delta-meta.json > /tmp/pi-cr-delta-diff.txt
# 若本地缺 commit，改用 gh api repos/{owner}/{repo}/compare/{previous}...{current} -H "Accept: application/vnd.github.v3.diff"
```

确定性门控规则：
- **`runtime_files` 为空**（纯文档/Markdown/测试变更或无新增文件）：**跳过 Step Δ2a**，仅由 delta-reviewer 完成核对与明显回归检查；
- **`runtime_files` 非空且 `runtime_added_lines < 20`**（小型运行时修复或纯删除）：仅派发 **bug-scanner**（fast profile：`PI_CR_FAST_MODEL`），跳过重型 logic-analyzer；
- **`runtime_files` 非空且 `runtime_added_lines >= 20`**（实质运行时改动）：并行派发 **bug-scanner**（fast profile：`PI_CR_FAST_MODEL`）与 **logic-analyzer**（strong profile：`PI_CR_STRONG_MODEL`）；在 **Round 3+** 时，两者聚焦 `critical` / `high` 级真实回归，不对细枝末节新开阻塞项。

派发项均复用 [Step Δ0](#step-Δ0) 的 preflight 结果；它们产出的 issue 与 delta-reviewer 自身的 `new_issues` 合并（见 [Step Δ4](#step-Δ4)）。

> delta-reviewer 仍保留"扫新问题"职责：它对比旧 issue 修复状态时本就读新代码，顺手报告明显新问题仍有价值；Δ2a 的门控扫描只在实质运行时改动上提供多视角防回归补充。

### Step Δ3: 收集 delta-reviewer 结果

delta-reviewer 输出 JSON：

```json
{
  "resolved_issues": [
    {
      "original_id": "issue-1",
      "description": "...",
      "reason": "bug",
      "file": "src/auth.ts",
      "lines": "67-72",
      "severity": "high",
      "blocking": true,
      "resolution_note": "Error handling added in new commit"
    }
  ],
  "acknowledged_issues": [
    {
      "original_id": "issue-2",
      "description": "...",
      "reason": "logic",
      "file": "src/server.py",
      "lines": "45-50",
      "severity": "medium",
      "blocking": true,
      "committer_note": "..."
    }
  ],
  "new_issues": [
    {
      "id": "issue-4",
      "description": "...",
      "reason": "logic",
      "file": "src/auth.ts",
      "lines": "100-105",
      "suggestion": "...",
      "severity": "low"
    }
  ],
  "unresolved_issues": [
    {
      "original_id": "issue-3",
      "description": "...",
      "reason": "bug",
      "file": "src/auth.ts",
      "lines": "88-95",
      "severity": "low",
      "blocking": false
    }
  ],
  "pass": true
}
```

### Step Δ4: 汇总问题列表

构建当前轮次的完整 issues 列表。所有 bucket 都保留原有 `severity` 与显式 boolean `blocking`；若旧 finding 没有 `blocking`，按 Step 6 的确定性规则派生（low → false，其余 → true；缺失/非法 severity 按 medium，因此为 true）：
- `resolved_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="resolved"`，`resolution="resolved"`
- `acknowledged_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="open"`，`resolution="acknowledged"`，保留 `committer_note`
- `unresolved_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="open"`，`resolution=null`
- `new_issues` → 合并 [Step Δ2a](#step-Δ2a) 的扫描结果（沿用 [Step 6](flow.md#step-6) 去重：相同 file+lines+reason 合并），统一生成新 `id`（如 `"issue-{max_id+1}"`），标记 `status="open"`，`first_round = current_round`，再交由 `issue_policy.py` 按 severity、轮次阻尼（Round 3+ 新 `medium` 降 advisory）、非运行时文件分层（Round 2+ 新 `medium` 降 advisory）与显式 override 规范化 `blocking`；本轮新增 advisory 优先保留 ≤ 3 条最高价值建议

全量 `new_count` 仍包含 advisory；`blocking_new_count` 只统计 effective `blocking=true` 的 new findings。`blocking_open_count` 只统计未 acknowledged/wontfix、`status="open"` 且 effective `blocking=true` 的 carried/new findings。

### Step Δ5: 继续至 Step 6

将汇总后的问题列表传入 [Step 6](flow.md#step-6)，继续执行 Step 6-9-10 的标准流程。

注意：[Step 10](flow.md#step-10) 输出状态报告时，`Status` 为 `PASS` 的条件是不存在未 acknowledged/wontfix、`status="open"` 且 effective `blocking=true` 的 finding。`pass` 也按此条件计算；未 override 的 low finding 可以继续 `status="open"` 作为 advisory 而不阻塞 PASS。

---

## 与完整流程的区别

| 步骤 | 完整流程 | 增量流程 |
|------|---------|---------|
| Step 3 | summarizer + 4 个审查 subagent | delta-reviewer 1 个 subagent |
| Step 4 | 4 个并行审查 subagent | delta-reviewer（旧 issue 对比）+ Δ2a 并行 bug/logic scanner（新 hunk，#123） |
| Step 5 | 每个 issue 单独验证 | 由 delta-reviewer 内部完成对比验证 |
| 输出 | 全新问题列表 | resolved + acknowledged + new + unresolved 分类 |

**为什么增量轮仍用多 agent（#123）**：旧 issues 的 resolved/acknowledged/unresolved 对比需要连贯上下文 → 仍由 delta-reviewer 单 agent 完成（它不可替代的部分）。但**修复 commit 是回归高发区**，单 agent 易因"确认偏误"漏报新引入的问题 → 对新增 hunk 额外并行 bug-scanner + logic-analyzer（[Step Δ2a](#step-Δ2a)）。这消除了"最高风险阶段反而审查最弱"的矛盾（原先增量轮从 5 agent 坍缩为 1）。
