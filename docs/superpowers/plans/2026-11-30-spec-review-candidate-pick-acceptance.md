# spec-cross-review 撞车改选 — 验收对账（issue #284）

> 逐项执行 spec §5 验收矩阵（`docs/superpowers/specs/2026-11-30-spec-review-candidate-pick-design.md`），
> 记录**实际执行命令与结果**。执行环境：worktree `issue-284-spec-review-candidate-pick`，
> Python 3.13.5、pytest 9.0.3（ruff / black 经 `uv run`）。U1/U2 为用户实测项——撞车前提是
> 主会话当前模型 == 复核者钉的模型，需用户在 TUI 切换，且真实派发需要真实 provider 凭证与
> 计费，测试进程无法代跑，一律标 `pending`（执行时机与通过标准见文末）。
>
> 2026-12-01 终局复核修正后重跑：矩阵 A1/A2/A4/A7 命令已按修正后口径同步（A4/A7 改用精确
> node ID，避免 `-k` 子串漂移），本轮对账与 spec §5 字面一致。
>
> 2026-12-01 CR 第 1 轮修正后重跑：`glob_match_scoped` 已按 pi `model-resolver.js:268-269`
> 改为大小写不敏感（`nocase: true`），`resolve_scoped_ids` 改为双臂（full id **或**叶子 id）
> 命中（spec §3.3.6 已同步）；A1/A2 计数随新增回归用例同步，A9 全量计数 2136 passed，
> U1/U2 仍 pending。

## 验收对账表

| ID | 功能点 | 实际执行命令 | 结果 | 证据位置 |
|---|---|---|---|---|
| A1 | allow 解析与保留字面量展开 | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k "allow or scoped or expand or unenforced or agent_gate" -v` | passed | 30 passed / 61 deselected；`TestAllow`（enforce 开关、agent 双闸、项目级替换、`scoped` 空集退化——含终局复核新增的 agent 侧回归 `test_agent_scoped_empty_degrades_to_inherit`、parent 缺失；含 CR 第 1 轮新增回归 `test_resolve_scoped_case_insensitive` / `test_resolve_scoped_dual_arm_bare_pattern_hits_slashy_leaf` / `test_resolve_scoped_qualified_pattern_still_hits_full_id`）+ `test_allow_source_*` / `test_scoped_*` / `test_unenforced_scope_uses_whole_registry` / `test_agent_gate_independent_of_global_enforce` + `test_glob_match_scoped`（含 "scoped" 关键字被选中） |
| A2 | glob 匹配口径（不归一化） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k "glob or strips_thinking_suffix" -v` | passed | 27 passed / 64 deselected；`TestGlob`（`test_glob_match_scope` / `test_glob_match_scoped`——5 参数化用例含 CR 第 1 轮新增的大小写不敏感回归（`prov/model` vs `prov/MODEL`、`PROV/*`） / `test_unsupported_minimatch_meta`）+ `test_resolve_scoped_strips_thinking_suffix`（思考档后缀剥离已入选择器） |
| A3 | 异构判定（provider + id 双条件、归一化、日期戳） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k heterogen -v` | passed | 6 passed / 81 deselected；`TestHeterogeneity` 5 条 + `TestCli::test_no_heterogeneous_candidate` |
| A4 | `max` 档过滤 | `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestMaxSupport tests/unit/test_spec_review_candidate_pick.py::TestEndToEnd::test_no_max_support_excluded -v` | passed | 7 passed；`TestMaxSupport::test_supports_max` 6 参数化用例（null / 空串 / 缺失 / 空 map）+ `TestEndToEnd::test_no_max_support_excluded`（精确 node ID，不受 `-k` 子串漂移影响） |
| A5 | 成本升序排序与 limit | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k rank -v` | passed | 3 passed / 84 deselected；`TestRank`（升序、同价字典序、缺失排后、limit 截断） |
| A6 | CLI 三态与原因码 | `uv run pytest tests/unit/test_spec_review_candidate_pick.py -k cli -v` | passed | 13 passed / 74 deselected；`TestCli`（9 个原因码各一例 + 参数错误非 0 退出 + 3 条 `allowSource`） |
| A7 | 端到端候选计算（夹具） | `uv run pytest tests/unit/test_spec_review_candidate_pick.py::TestEndToEnd -v` | passed | 6 passed；`TestEndToEnd` 类整体选中（精确 node ID），含夹具核心断言 `test_collision_three_candidates_cost_order`（3 候选按成本升序、首项 `costSum == 0`）与 agent 侧 scoped 退化回归 `test_agent_scoped_empty_degrades_to_inherit` |
| A8 | 文档契约（新增 + 不回归） | `uv run pytest tests/unit/test_spec_cross_review_contracts.py -v` | passed | 107 passed；`tests/unit/test_spec_cross_review_contracts.py`（新增 Mode/字段/小节/marker 断言 + 终局复核补钉：B 档成本披露行逐字、`Pick cost:` 三成本标记与 `(unknown)`/`(n/a)` 口径、SKILL.md 侧 candidate-picked Mode 值、保证边界按路径措辞；原有禁字面量断言全数保留） |
| A9 | 全量单测不回归 | `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60` | passed | 2136 passed, 1 skipped；覆盖率 75.68%（≥ 60，阈值未下调；CR 第 1 轮新增 4 条回归后重跑） |
| A10 | lint / format | `uv run ruff check zima/ tests/ scripts/ pi/` 与 `uv run black --check zima/ tests/ scripts/ pi/ --line-length 100` | passed | ruff：`All checks passed!`；black：`172 files would be left unchanged` |
| A11 | 相邻文档锚点契约同步 | `uv run pytest tests/unit/test_issue_driven_contracts.py -v` | passed | 31 passed；`tests/unit/test_issue_driven_contracts.py`（`assert_precedence_clause` 内容锚、删锚变异测试、`test_precedence_citations_are_anchored_by_content` 三个钉锚测试均已同步且全绿） |
| U1 | 真实撞车下 A 档改选并派发成功 | —（用户实测，本环境不可执行） | pending | 见「U1/U2 执行时机与通过标准」 |
| U2 | 真实撞车下 B 档自动改选 | —（用户实测，本环境不可执行） | pending | 见「U1/U2 执行时机与通过标准」 |

## U1/U2 执行时机与通过标准

两项均为用户实测，**不能在本工作环境执行**：撞车的前提是「主会话当前模型 == 复核者钉的模型」，
主会话模型由用户在 TUI 里切换（Ctrl+P 循环或 `/model`），测试进程无法改变自己所在会话的模型；
真实派发还需要真实 provider 凭证与计费。候选过滤链本身已由 A1–A7 用脱敏夹具在 unit 层证明，
U1/U2 只覆盖「真实会话 + 真实派发」这一段。

**可执行时机（U1/U2 相同）**：

1. 本 PR 合并进 main 后，在主 checkout `git pull`（确认 `pi/spec-cross-review/SKILL.md` 已含
   `## 撞车改选（候选计算与披露）` 小节）；
2. 新开 pi 会话或执行 `/reload`（pi 在启动时把 skill 写入 system prompt）；
3. 确认 codemode 已启用（`defaultTools` 含 `+codemode`），否则取数必返回
   `registry-unavailable` 并 fail-closed。

**U1（A 档）通过标准**：

- preflight 输出候选表（≤3 行，含 model / 价格 / ctx / max）并停在一行确认——不再直接 fail-closed；
- 回复选定序号后 child 启动，第一轮报告落盘；
- run artifact 的 `steps[0].model` == 选定模型；
- 报告头含 `Dispatched model` / `Pick: user-confirmed` / `Allow source`，
  且 `Mode: cross-model (candidate-picked, user-confirmed)`。

**U2（B 档）通过标准**：

- 自动档开启，二选一：启动 pi 的 shell 里 `export PI_SPEC_REVIEW_AUTO_PICK=1` 后再启动 pi
  （进程启动前设置，TUI 会话中途无法给父进程补 env），或把本 issue 的 `authorization.md`
  置 `Gate: auto`；
- preflight 输出披露行后**不停顿**，直接进第 1 轮；
- run artifact `steps[0].model` == 候选排序第一（成本最低的合格候选）；
- 报告头 `Pick: auto (cost-ascending)`、`Mode: cross-model (candidate-picked, auto)`；
- **child 实际思考档为 `max`、未被静默钳位**（不支持的档位会被下游静默钳到低档而非报错，
  必须从 run 产物 / 子会话记录读到实际档位；「child 启动成功」不能替代此项核对）。

## 汇总

- 自动化验收 A1–A11：**11/11 passed**；命令与 spec §5 修正后矩阵字面一致（A4/A7 为精确
  node ID，A1/A2 关键字已补齐覆盖面），无字面差异需要另注。
- 用户实测 U1/U2：**pending**，执行时机与通过标准如上。
