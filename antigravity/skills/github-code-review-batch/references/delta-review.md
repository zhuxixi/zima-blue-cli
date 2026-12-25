# Delta Review Flow (Antigravity / agy)

当 [Step 0](flow.md#step-0-3) 检测到 PR 有新的 commit（相对于上一轮 `agy-cr-meta` review）时，执行**增量审查**而非完整审查。本流程替代完整流程中的 [Step 2.5](flow.md#step-2-5) 与 [Step 3](flow.md#step-3)–[Step 5](flow.md#step-5)。

---

## 适用场景

- [Step 0](flow.md#step-0-3) 检测到 previous `agy-cr-meta` review metadata 且当前 head SHA != `previous_head_sha`

---

## 输入

> **输入边界（#253）**：增量轮不跑 Step 2.5，输入包里没有 `{merge_strategy}`，也没有分支 commit subject 列表。**不得**自行执行 `git log` / `gh pr view --json commits` 取 commit 元数据；commit/PR 元数据类规则（subject 格式、`(#N)` 尾号）不在增量审查范围内——只审代码 diff 与既有 issue 的解决状态。

- `previous_issues`：从上一轮 `agy-cr-meta` 提取的问题列表（含 `id`, `description`, `reason`, `file`, `lines`, `status`, `first_round`, `severity`, `blocking`；旧 metadata 缺少 `blocking` 时按 severity 派生）。列表还可能含 `resolution` 和 `committer_note`（由 [Step 0.2a](flow.md#step-0-2a) 填充）
- `previous_head_sha`：上一轮 review 时的 head SHA
- `current_head_sha`：当前 PR head SHA
- PR 完整 diff（`gh pr diff <PR>` 输出）
- 相关规范文件（CLAUDE.md / AGENTS.md，由 Step 2 通过 `read_file` 收集）

---

## 执行步骤

### Step Δ1: 获取完整 diff 与新增 hunk diff

使用 `run_command` 获取 PR 完整 diff（写入 `$TMP_DIR/pr-full.diff`），并获取自上一轮以来的增量 hunk diff（用于 Step Δ2a 回归扫描）：

```bash
gh pr diff <PR> > "$TMP_DIR/pr-full.diff"
git diff <previous_head_sha> <current_head_sha> \
    | python3 <skill-dir>/scripts/run_cr_script.py compress_diff.py \
        --filter-tests --max-len 12000 --meta-file "$TMP_DIR/delta-meta.json" \
    > "$TMP_DIR/delta-hunk.txt"
```

如果本地仓库尚未拉取对应 commit SHA 导致 `git diff` 失败，改用 `gh api repos/<owner>/<repo>/compare/<previous_head_sha>...<current_head_sha> -H "Accept: application/vnd.github.v3.diff"` 喂给 `compress_diff.py`。

### Step Δ2: 执行 delta-reviewer 视角

按 [subagent-prompts.md#delta-reviewer](subagent-prompts.md#delta-reviewer) 的契约，对照 PR 完整 diff、`previous_issues`（含 committer 回应）与相关规范文件，将旧 issues 归类为 `resolved_issues`、`acknowledged_issues`、`unresolved_issues`，并识别明显新问题写入 `new_issues`。

### Step Δ2a: 条件门控扫描新增 hunk（#326，防回归且控成本）

修复 commit 的运行时代码变更仍是回归高发区，但纯文档或小型补丁无需拉起重度深挖。读取 Step Δ1 产出的 `$TMP_DIR/delta-meta.json` 中的 `runtime_files` 与 `runtime_added_lines` 按以下确定性规则分流：
- **`runtime_files` 为空**（纯文档/Markdown/测试变更）：**跳过 Step Δ2a**，仅由 delta-reviewer 完成核对与明显回归检查；
- **`runtime_files` 非空且 `runtime_added_lines < 20`**（小型运行时修复或纯删除）：仅执行 [bug-scanner](subagent-prompts.md#bug-scanner) 视角，跳过 logic-analyzer；
- **`runtime_files` 非空且 `runtime_added_lines >= 20`**（实质运行时改动）：执行 [bug-scanner](subagent-prompts.md#bug-scanner) 与 [logic-analyzer](subagent-prompts.md#logic-analyzer) 两个视角（默认在单会话内顺序切换；若调用方显式要求隔离，可用只读 `invoke_subagent` `TypeName: "research"`）；在 **Round 3+** 时聚焦 `critical` / `high` 级真实回归。

### Step Δ3: 收集 delta-reviewer 结果

结果遵循统一 JSON 结构：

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

构建当前轮次的完整 `issues` 列表。所有 bucket 都保留原有 `severity` 与显式 boolean `blocking`；若旧 finding 没有 `blocking`，按 Step 6 的确定性规则派生（`low` → `false`，其余 → `true`；缺失/非法 severity 按 `medium`，因此为 `true`）：
- `resolved_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="resolved"`，`resolution="resolved"`
- `acknowledged_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="open"`，`resolution="acknowledged"`，保留 `committer_note`
- `unresolved_issues` → 保留原 `id` / `severity` / effective `blocking`，标记 `status="open"`，`resolution=null`
- `new_issues` → 合并 [Step Δ2a](#step-Δ2a) 的扫描结果（按 [Step 6](flow.md#step-6) 去重：相同 file+lines+reason 合并），统一生成新 `id`（如 `"issue-{max_id+1}"`），标记 `status="open"`，`first_round = current_round`，再交由 `issue_policy.py` 按 severity、轮次阻尼（Round 3+ 新 `medium` 降 advisory）、非运行时文件分层（Round 2+ 新 `medium` 降 advisory）与显式 override 规范化 `blocking`；本轮新增 advisory 优先保留 ≤ 3 条最高价值建议

全量 `new_count` 仍包含 advisory；`blocking_new_count` 只统计 effective `blocking=true` 的 new findings。`blocking_open_count` 只统计未 acknowledged/wontfix、`status="open"` 且 effective `blocking=true` 的 carried/new findings。

### Step Δ5: 继续至 Step 6

将汇总后的问题列表传入 [Step 6](flow.md#step-6)，继续执行 Step 6–10 的标准流程。

注意：[Step 10](flow.md#step-10) 输出状态报告时，`Status` 为 `PASS` 的条件是不存在未 acknowledged/wontfix、`status="open"` 且 effective `blocking=true` 的 finding。未 override 的 `low` finding 可以继续 `status="open"` 作为 advisory 而不阻塞 `PASS`。

---

## 与完整流程的区别

| 步骤 | 完整流程 | 增量流程 |
|------|---------|---------|
| Step 2.5 | 执行 `merge_strategy.py` 探测合并形态 | 跳过 |
| Step 3–4 | summarizer + tool-layer + 4 视角检查 | delta-reviewer（旧 issue 对比）+ Δ2a bug/logic 视角（新增 hunk） |
| Step 5 | 每个候选 issue 逐条验证 | 由 delta-reviewer 对比验证旧 issue，并对 Δ2a 新发现做快速验证 |
| 输出 | 全新问题列表 | resolved + acknowledged + new + unresolved 分类 |
