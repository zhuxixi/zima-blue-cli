# Edge Cases, Troubleshooting, and Common False Positives (Antigravity / agy)

---

## 边界情况处理 {#边界情况}

| 情况 | 处理方式 |
|------|----------|
| PR 已关闭/已合并 | [Step 1](flow.md#step-1) 或 [Step 7](flow.md#step-7) 捕获，停止执行并向终端说明 |
| PR 是草稿 | [Step 1](flow.md#step-1) 捕获，停止执行并向终端说明 |
| PR 是 trivial（首轮、纯 `.md`） | Step 1 的 `run_cr_script.py trivial_check.py "<PR>" --report` 确定性判定，原样输出 PASS + approved 状态报告后结束，不发 PR 评论 |
| PR 是自动化 | [Step 1](flow.md#step-1) 现有检查捕获，停止执行并向终端说明 |
| 已有 bot 评论 | 正常审查，不跳过（非监听模式下多轮审查是预期行为） |
| PR 由 AI 生成 | 正常审查，不跳过 |
| 无 CLAUDE.md / AGENTS.md | 仅执行 bug-scanner 和 logic-analyzer 视角 |
| 大 PR（超过 50 个文件） | 经 `compress_diff.py` 源码优先重排与预算截断，并在状态报告显式披露 `Diff truncated` / `Coverage` |
| 所有 issue 验证为无效 | 输出 "No issues found" |
| 审查过程中 PR 关闭 | [Step 7](flow.md#step-7) 捕获，不发布评论、不输出状态报告 |
| `gh` 命令失败 | 向终端报告错误详情，停止执行（不调用 `ask_question`） |
| 当前分支无关联 PR | 向终端输出错误提示需提供 PR 编号，停止执行（不调用 `ask_question`） |
| 提取不到完整 SHA | 使用 `gh pr view <PR> --json headRefOid` 获取 head SHA，失败则报错 |
| diff 过大无法完整处理 | [Step 3.5](flow.md#step-3-5) 预处理：过滤测试文件 + 20K/12K 预算截断；截断经 `--meta-file` 输出覆盖 meta，并在状态报告 `Diff truncated` / `Coverage` 行显式提示 |
| 无新 commit（调度器轮询） | [Step 0](flow.md#step-0-3) 检测 → 输出状态报告（含仍 open 的 issues），Status: `NO_NEW_COMMITS` |
| Metadata 部分损坏（能拿到 round） | 以读到的 round 为底线，本轮 round+1，其余 fallback 默认值，输出警告 |
| Metadata 完全无法解析 | 报错并停止；**不再静默 fallback 到 Round-1**（避免破坏外部调度器状态机） |
| Round 编号溢出（>99） | 继续递增，无上限 |
| committer 评论中无明确信号 | 分类为 null，按原有流程处理 |
| committer 回应与代码实际不符 | delta-reviewer 结合 diff 判断，**以代码为准** |
| 所有 open issues 被标记 acknowledged | 输出状态报告，Status: `PASS`（无真正 open blocking issues） |
| `.gemini/cr-suppressions.json`（及 `.pi/`/`.claude/` 兼容路径）缺失或损坏 | 视为无抑制，正常审查（默认 off） |
| 共享脚本目录不可达 | `run_cr_script.py` 打印 `run_cr_script:` 错误提示（建议检查仓库检出或设置 `ZIMA_CR_SCRIPTS_DIR`）并以 exit 2 失败 |

---

## 故障排除 {#故障排除}

### 问题：无法获取 PR 信息

**原因**：`gh` 未安装、未认证、或当前工作目录不在 Git 仓库中。

**解决**：
1. 用 `run_command` 运行 `gh --version` 确认已安装
2. 运行 `gh auth status` 确认已认证
3. 运行 `git remote -v` 确认有 GitHub remote

### 问题：`run_cr_script.py` 报 `shared script not found`

**原因**：`antigravity/skills/github-code-review-batch` 被脱离仓库单独拷贝，导致向上定位 `pi/github-code-review-batch/scripts/` 失败。

**解决**：
- 推荐按 `antigravity/README.md` 在 `~/.gemini/config/skills.json` 中直接挂载仓库路径；
- 或在 PJob `env` 配置中设置 `ZIMA_CR_SCRIPTS_DIR=/path/to/pi/github-code-review-batch/scripts`。

### 问题：审查后没有发布评论

**原因**：
- PR 在审查过程中被关闭或合并（[Step 7](flow.md#step-7) 拦截）
- `gh pr review` 命令失败
- PR 命中了 Step 1.0 的 trivial 快速路径（预期不发 PR 评论，只输出状态报告）
- PR 未通过资格审查

### 问题：代码链接无法点击

**原因**：SHA 不完整、格式不正确、或行号计算错误。

**解决**：
- 确保使用 `gh pr view <PR> --json headRefOid --jq '.headRefOid'` 获取完整 40 字符 SHA
- 确保链接由 `run_cr_script.py build_review_body.py` 生成

---

## 常见误报类型 {#常见误报}

以下是审查视角容易产生误报的场景，[issue-validator](subagent-prompts.md#issue-validator) 应特别注意识别：

1. **原有问题**：问题在 PR 之前就已经存在，不是本次变更引入的
2. **误读逻辑**：误解了代码的执行路径或条件分支
3. **过度推断**：从代码中推导出了没有直接证据支持的结论
4. **假设性问题**：基于某种假设场景（如极端输入）提出的问题
5. **规范误用**：将不适用于当前代码类型的规范规则强加于此
6. **上下文缺失**：由于未读取完整上下文而做出的错误判断
7. **合并策略相关规则**：`(#N)` 尾号、单 commit 假设等规则依赖落地形态——squash 会重写分支 subject 并由 GitHub 自动追加 `(#N)`，分支 subject 本身并不落地；rebase/merge 下 subject 原样落地（rebase 无自动尾号）。父流程在 [Step 2.5](flow.md#step-2-5) 探测形态并注入，validator 按 `{merge_strategy}` 分流；脱离形态适用这两类规则的 finding 属于误报

### 有效 issue 示例

```json
{
  "description": "函数返回了未初始化的变量，在错误路径中可能导致未定义行为",
  "reason": "bug",
  "file": "src/api/handlers.py",
  "lines": "45-52",
  "suggestion": "在错误路径中为 result 设置默认值或提前返回"
}
```

### 无效 issue 示例（应被 validator 过滤）

```json
{
  "description": "这个函数名不够描述性",
  "reason": "CLAUDE.md",
  "file": "src/utils.py",
  "lines": "12-15",
  "suggestion": "改为更具描述性的名字"
}
```

过滤原因（#124）：CLAUDE.md 中并未明确规定函数命名的具体要求，issue-validator 无法定位到具体规则，按规范类收紧策略标记 `valid: false`。规范类 issue 必须可在 CLAUDE.md/AGENTS.md 中定位到具体规则（原文片段或章节），否则过滤。

---

## 审查覆盖原则 {#审查覆盖原则}

各视角共享的判断框架。

### 优先标记以下问题（高优先级）

- **编译/解析错误**：语法错误、无法通过编译的代码
- **缺失导入 / 未解析引用**：由确定性 tool-layer（`tsc` / `mypy` / `ruff` 等，#121）零误报覆盖；LLM 视角不再重复报告
- **确定性逻辑错误**：代码逻辑明显错误，不依赖外部输入即可判定
- **规范违规**：`CLAUDE.md` 或 `AGENTS.md` 中的规则违反（尽量引用规则原文；对于逻辑/安全问题，无需强制引用规范）
- **资源泄漏与安全漏洞**：未关闭的文件句柄、未释放的连接、明显的注入风险、竞态条件

### 同样值得关注的问题（中优先级）

- **错误处理缺失**：关键路径缺少异常处理、错误码被静默吞掉
- **边界条件问题**：空值、空列表、零除等未处理的边界情况
- **文档与代码不一致**：PR 描述或文档声称做了某事，但代码实际未做到（如声称更新了某文件但 diff 中不存在）
- **潜在的逻辑缺陷**：条件判断明显不合理、循环/递归终止条件有问题

### 不标记以下问题

- **代码风格问题**：缩进、命名风格、括号位置等纯格式问题
- **一般代码质量问题**：函数过长、圈复杂度高等（除非导致明确错误）
- **主观性建议**："这里可以优化..."、"建议换一种写法..." 等没有明确对错的意见
- **PR 未修改的原有代码中的问题**：只审查变更内容
- **Linter / TypeChecker 可以捕获的问题**：如果静态分析工具已经能发现，不重复报告
- **已被 lint-ignore 注释忽略的规则**：代码中明确有 `eslint-disable`、`type: ignore` 等注释的，尊重开发者意图
