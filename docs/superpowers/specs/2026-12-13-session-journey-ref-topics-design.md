# 设计 spec：session-finalize 旅程回放补全引用主题（issue #295）

Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-13T18:46:30+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-13T19:03:00+08:00（R1 修订：R1-G1、R1-D1–D4 全部接受）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-13T19:15:15+08:00（R2 修订：R2-G1、R2-D1 全部接受）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-13T19:27:00+08:00（R3 收敛轮修订：R3-D1、R3-D2 全部接受）

仓：`zhuxixi/zima-blue-cli`（HEAD `e9ebe63`，main）· 路由：新需求 / 设计缺口 → brainstorming · 调研：`research/01`、`research/02`

## 0. 问题陈述

使用 `session-finalize` 生成第 1 段旅程回放时，如果用户原话只给了编号（如 `#244 帮我看一下这个GitHub issue`），
回放里的阶段标题与「诉求」只保留裸编号，读者看不到这个 topic 实际在解决什么问题。复现文件
`~/.pi/agent/agent-board/sessions/view_d96eba6714.jsonl`（#244 的 9 轮会话）中，#244 的完整标题
（`fix(executor): 超时不杀子进程——账本变部分快照 + 孤儿进程写已删除目录`）已完整保存在同一阶段的
`toolResult`（`gh issue view 244 --json ...`）里，但 `session_journey.py` 从不读 `toolResult`，`SKILL.md`
也没有要求还原话题实质。连带导致第 3 段 `jfox-session-summary` 的总结输入缺少可检索的问题关键词。

## 1. 根因（设计缺口，非实现错误）

| 层 | 现状（`e9ebe63`） | 缺口 |
|---|---|---|
| 脚本 `pi/session-finalize/scripts/session_journey.py` | `load_turns()`（L279–303）仅保留 `role in ("user", "assistant")`，丢弃全部 `toolResult`；`stage_summary()`（L324–343）仅输出 `user_request`（截断 120 字）与 `last_assistant_text`（截断 120 字）；`ToolCall.target` 截断 120 字 | 无任何面向「引用编号 + 对应标题」的结构化字段；`render_markdown()` 标题行不含主题 |
| 文档 `pi/session-finalize/SKILL.md` 第 1 段 | 模板 `### 阶段 N — <一句话诉求>` / `- 诉求：<用户原话摘要>`；纪律仅写「只呈现用户在推动什么、做了什么、落到哪里」 | 未禁止裸编号 / 模糊指代，未约定优先读取脚本抽取的引用标题及缺标题时的兜底步骤 |

**复现实证（`research/02` §1）**：对 `view_d96eba6714.jsonl` 运行当前脚本，`Stage 2` 输出 `user_request="#244 帮我看一下这个GitHub issue"`、`last_assistant_text` 在 120 字处截断于 `## Issue 基本信息` 之前；而同一阶段的 `toolResult`（`call_9208701a37a14413aa39b2a9`）为混合输出 `exit=0\n---\n{...}`，通过 `json.JSONDecoder().raw_decode` 即可离线解出 `number=244` 与完整 `title`。

## 2. 设计决策

| # | 决策 | 依据 | 验收 |
|---|---|---|---|
| D1 | **保持三层分离与既有数据结构向后兼容**：仅 `load_records` 与 `main` 碰 IO，新增全部为纯函数、仅用标准库、Python 3.10+ 兼容，不联网、不调用 `gh`、不起子进程。`load_turns()` 仍只返回 `user`/`assistant` `Turn`（不混入 `toolResult`），`ToolCall` 结构不变；`Turn` 仅追加带默认值的 `record_id: str = ""`；`Stage` 仅追加带默认值的 `refs: tuple[dict[str, Any], ...] = ()`；`stage_summary()` 返回字典新增 `"refs"` 键，其余键与签名不变 | 锁住既有测试红线：`test_load_turns_keeps_only_user_and_assistant_text_and_calls` 断言 `Turn.role` 仅 `user/assistant` 与 `ToolCall` 相等；直接构造 `Stage(index, user_text, turns)` 不破（`research/01` §2） | A7, A9, A11 |
| D2 | **引用发现与标题词典解耦**：`extract_title_index(records)` 从活动分支内 `toolCall`↔`toolResult`（按 `toolCall.id == toolResult.toolCallId` 关联）离线构建标题词典；`extract_stage_refs(stage_records, title_index)` 仅从高信噪比来源发现本阶段引用，再查词典补全标题 | `research/02` §3–4：`gh issue/pr list` 返回大量无关条目、`gh issue view` 的 `body` 含历史编号（如 #244 正文提 #213/#243/#212），只能由 list/view 充当标题词典，不能全文扫 `#N` | A4, A5, A6 |
| D3 | **剥离 `<skill>` 注入块**：从用户消息中抽取引用前，先用 `strip_skill_blocks(text)` 跨行（`re.S` / DOTALL）去除 `<skill\b[^>]*>.*?</skill\s*>`（含跨行未闭合 `<skill\b[^>]*>.*\Z` 容错），避免误抽技能文档中的示例编号（如 `github-issue-driven` 的 `#309`）。**不修改**既有 `user_request` 的生成规则 | `research/02` §3.1 + 复现文件实测：Stage 3 剥离后恰好剩余 `#244 按照这个issue driven的工作流处理这个GitHub issue`，消除 `#309` 噪音 | A1, U1 |
| D4 | **轻量化仓库提示（`repo` 短名）**：仅从显式证据提取小写仓库短名（不碰 git/文件系统）：GitHub URL `/<owner>/<repo>/(issues\|pull)/<N>` 的 `<repo>`、`owner/repo#N` 的 `<repo>`、`gh` 命令中的 `-R <o/r>` / `--repo <o/r>` / `--repo=<o/r>` 的 `<repo>`、以及紧邻 `gh` 之前的纯路径 `cd <path>`（仅当 `<path>` 匹配 `^[~A-Za-z0-9_./-]+$`，排除含 `$` / 引号的变量路径）的末段 basename；若 `cd` 路径包含 `.pi/worktrees/`（如 `<repo>/.pi/worktrees/issue-295-...`），取 `.pi/worktrees` 前一级目录名为仓库短名（若前面为空如相对路径 `cd .pi/worktrees/...` 则返回 `None`）；其余为 `None` | `research/02` 语料含跨仓会话（`zima-blue-cli` / `vocabo-desktop` / `boktionary`）及 `.pi/worktrees/<name>` 路径；用显式短名防跨仓同号张冠李戴，同时避免 `cd "$WT"` 或 worktree 目录名污染词典键 | A3, A5, A6 |
| D5 | **标题词典 4 层离线解析 + 有界扫描**：仅当对应 `toolCall` 是 `bash` 且命令含 `gh (issue\|pr\|api)` 或 GitHub issue/pull URL，且 `toolResult` 的 `isError` 不为 `True` 时才扫描其文本（文本上限 200_000 字符、JSON 解码尝试上限 2_000 次）。按顺序解析：① 嵌套 JSON 扫描（`json.JSONDecoder().raw_decode` 跳过已解码跨度 + 递归遍历 dict/list，支持单对象、数组、`gh api` 嵌套、缺 `number` 字段时从同 `toolCall` 命令补齐）；② `gh issue/pr view` 默认文本行首 `^title:\t(.+)$`（编号取自命令）；③ `gh issue/pr list` 默认 TSV 表格（issue list `^(\d+)\t(OPEN\|CLOSED\|MERGED)\t([^\t]+)`，pr list `^(\d+)\t([^\t]+)\t[^\t]+\t(OPEN\|CLOSED\|MERGED\|DRAFT)\b`）；④ 截断 JSON 正则兜底（仅对 ① 未捕获的编号，在 `"number"\s*:\s*(\d+)` 到下一 `"number"` 之间提取未转义且闭合的 `"title"\s*:\s*"((?:[^"\\]\|\\.)*)"` 并用 `json.loads` 反转义） | `research/02` §1–2 实证 4 种真实 `gh` 输出形态；复现文件 `call_9208701a37a14413aa39b2a9` 为 `exit=0\n---\n{...}` 混合文本，`raw_decode` 实测成功；`isError=True` 不污染词典 | A4, A5 |
| D6 | **标题词典合并与查表规则**：词典按 `(repo, number)` 建键，记录 `{"title": str, "kind": "issue"\|"pr", "repo": str\|None}`。同键多条记录时以**最新记录**为准，并在与最新标题前缀兼容（去末尾 `…`/`...` 和首尾空白后互为前缀）的同键历史里保留**最长**标题（兼顾重命名与截断补全），`kind` 取最新明确值。查表顺序：① 若引用带显式 `repo`，先查 `(ref.repo, number)`；② 再查 `(None, number)`；③ **仅当引用原 `repo` 为 `None` 时启用**：汇总全词典中所有键为 `(*, number)` 的条目，仅当非空且全部标题两两前缀兼容时取最长者（等长取最新一条）并带回该条目的 `repo`，否则返回 `None`（歧义 fail-closed，宁缺毋错）。带显式 `repo` 的引用在 ①② 均未命中时直接返回 `None`，不跨仓借用他仓标题 | 避免截断短标题覆盖完整标题，同时彻底杜绝显式 X 仓引用误借 Y 仓标题或在跨仓同号冲突时张冠李戴 | A5, A6 |
| D7 | **阶段引用发现优先级、噪音过滤与上限**：从阶段对应的原始记录按三层优先级收集引用（按 `number` 去重，保留高优先级来源，总上限 `MAX_REFS = 5`）：① 剥离 `<skill>` 后的用户消息文本中的 GitHub issue/PR URL、`owner/repo#N`、独立 `#N`（采用 ASCII 边界正则 `(?<![A-Za-z0-9_&])#(\d+)(?![A-Za-z0-9_])`，天然排除 `###`、十六进制颜色码 `#0969DA`/`#fff`、`foo#123`、HTML 实体 `&#123;`、URL 锚点 `#issuecomment-123` / `#L107`，同时允许中文紧贴编号如 `看#244` / `#244帮`）；② 阶段内 `toolCall` 完整参数（`bash.command` 与 `url`/`urls`）中的 GitHub URL 及 `gh` 显式单号子命令（`issue`: `view\|edit\|comment\|close\|reopen\|develop\|pin\|unpin\|lock\|unlock\|transfer`，`pr`: `view\|edit\|comment\|close\|reopen\|merge\|checkout\|checks\|diff\|ready\|review`，排除 `list` 与 heredoc 里的裸 `#N`）；③ 助手 `text` 块（不读 `thinking`）中的 GitHub URL，以及在同一阶段助手文本中出现 **≥ 2 次** 的 `#N`（按出现频次降序、首次出现升序，助手层最多贡献 3 条）。`kind` 归一为 `"issue"` 或 `"pr"`：显式 `/pull/` 或 `gh pr` → `"pr"`；否则若词典有明确 `kind` 取词典；否则默认 `"issue"` | 兼顾召回（如第 9 轮 `session-finalize`，按默认 `max_stages=8` 合并后落 Stage 8，无 user/gh 编号但助手总结多次提 `#244`）与抗噪（单次提及的历史 `#213`/`#243` 不淹没主线）；全量命令文本避免 `ToolCall.target` 120 字截断漏号 | A2, A3, A6, U1 |
| D8 | **原始记录到合并阶段的精确映射**：`load_turns()` 为每个 `Turn` 记录 `record_id`（优先 `record["id"]` 非空 str，否则 `f"ts:{record.get('timestamp') or ''}"`）；新增 `group_records_by_stage(records)` 按与 `load_turns`/`segment_stages` 完全一致的「非空文本 user 记录」边界将活动分支记录分桶（首个 user 记录前的记录归入桶 `""`）；新增 `build_stages(records, max_stages)` 调用 `load_turns` + `segment_stages` + `extract_title_index` + `group_records_by_stage`，按每个合并后 `Stage` 包含的用户 `Turn.record_id` 列表（若全会话首条 turn 非 user 且 `stage.index == 1` 则并入桶 `""`）汇总对应原始记录并算出 `refs`，通过 `dataclasses.replace(stage, refs=tuple(refs))` 附加。`build_journey()` 与 `main()` 文本模式共用 `build_stages()` | `segment_stages()` 超过 8 轮会合并最短相邻对，通过 `Turn.record_id` 映射零复制合并逻辑，确保 `--json` 与文本模式 `refs` 完全一致 | A7, A9 |
| D9 | **`render_markdown()` 标题行呈现与既有 3-bullet 契约兼容**：保持每阶段恰好 3 条 `- ` bullet（`- 诉求：` / `- 动作：` / `- 结论：`）且每条 ≤ 130 字符不变；将带标题的 `refs` 附加到阶段标题行末尾：`### 阶段 {index} — {request}（{item1}；{item2}）`。最多显示 2 条带非空 `title` 的引用，每条标题截断到 `MAX_REF_TITLE = 60` 字符；仅消费 §4 公开字段，前缀规则统一为：`repo` 为 `None` 时显示 `#N`（`kind == "pr"` 时为 `PR #N`），`repo` 非空时（无论来自 URL/slug/命令自带还是 D6 ③ 跨仓兜底带回）统一显示 `{repo}#N`（`kind == "pr"` 时为 `{repo} PR #N`）。无带标题 `refs` 时标题行与现行完全一致 | 严格保留 `test_render_markdown_has_three_bullets_and_truncates` 契约，不依赖隐藏标记字段，且在多仓场景下让 URL/slug 与兜底引用都能清晰区分所属仓库 | A8, A9 |
| D10 | **更新 `pi/session-finalize/SKILL.md` 第 1 段模板与纪律**：模板标题改为 `### 阶段 1 — <一句话诉求>（<话题：引用编号 + 要解决的问题>）`；新增「话题必须可读」纪律：① 禁止阶段标题只留裸编号、裸 URL 或「这个问题」等无实质指代；② 优先读取脚本输出的 `stages[i].refs`（含 `ref`/`kind`/`number`/`repo`/`title`/`source`），有 `title` 时直接写出「编号 + 要解决的问题」（标题过长可压缩为一句话，不得改变原意）；③ 该阶段无带标题的 `refs` 但指向具体 issue/PR 时，先从当前会话上下文提炼问题主题；上下文已压缩丢失原文时，仅做一次只读核对（`gh issue view <N> --json title` 或 `gh pr view <N> --json title`），仍取不到则如实写 `#N（标题未取到）`；④ **不得编造标题**；`title` 为 `null` 的 `refs` 只是线索（可能是枚举 `#1` 等噪音），由上下文判断是否采纳 | 与 #282 同构：脚本喂确定字段，文档锁消费纪律与无标题兜底，防止模型偷懒或编造 | A10, U2 |
| D11 | **文档注册与契约测试**：`CHANGELOG.md` `[Unreleased]` → `### Fixes` 新增 `#295` 条目（`**skill (session-finalize)**`）；`pi/README.md` 技能表已有该行不改；`tests/unit/test_session_finalize_contracts.py` 新增 2 个断言锁住 SKILL.md 话题条款与 `#295` CHANGELOG 登记 | 对齐 #282 的 `test_journey_template_reads_script_duration_fields` 与 `test_changelog_registers_issue_282_fix` | A10 |

## 3. 组件契约（可测性拆分设计）

文件：`pi/session-finalize/scripts/session_journey.py`。维持「仅 `load_records` 与 `main` 触碰文件系统」的三层架构，新增逻辑全部拆成独立纯函数，每层职责单一、可独立用 plain dict / str 单测，不引入任何 IO/子进程/第三方依赖。

### 3.1 新增常量与纯函数（待新增）

| 符号（待新增） | 签名 | 输入 → 输出 | 副作用 |
|---|---|---|---|
| `MAX_REFS` / `MAX_ASSISTANT_REFS` / `MAX_HEADING_REFS` / `MAX_REF_TITLE` / `MAX_SCAN_CHARS` / `MAX_JSON_DECODES` | 整数常量：`5` / `3` / `2` / `60` / `200_000` / `2_000` | 阶段引用上限、助手层上限、标题渲染上限、标题截断上限、扫描边界 | 无 |
| `strip_skill_blocks` | `(text: str) -> str` | 剥离 `<skill ...>...</skill>`（含未闭合尾部）后的文本 | 无 |
| `extract_text_refs` | `(text: str) -> list[dict[str, Any]]` | 文本 → 原始引用项列表 `{"ref", "kind", "number", "repo"}`（按出现顺序，含 URL / `owner/repo#N` / 独立 `#N`，已过滤 `###`/颜色码/`&#123;`/锚点） | 无 |
| `parse_gh_command` | `(command: str) -> dict[str, Any]` | bash 命令 → `{"is_gh_query": bool, "repo": str \| None, "kind": str \| None, "refs": list[dict[str, Any]]}`（提取 `cd`/`-R`/`--repo`/URL 仓库短名 + 显式单号子命令引用，排除 `list` 与 heredoc 裸 `#N`） | 无 |
| `parse_gh_titles` | `(text: str, cmd_info: dict[str, Any]) -> list[dict[str, Any]]` | 单个 `toolResult` 文本 + 命令上下文 → 候选标题记录 `{"number": int, "title": str, "kind": str, "repo": str \| None}`（实现 D5 四层解析 + 有界扫描） | 无 |
| `extract_title_index` | `(records: Iterable[dict]) -> dict[tuple[str \| None, int], dict[str, Any]]` | 活动分支记录 → 按 `(repo, number)` 归并的标题词典（实现 D5 `toolCallId` 关联 + `isError` 跳过 + D6 最新/最长前缀兼容合并） | 无 |
| `lookup_title` | `(title_index: dict[tuple[str \| None, int], dict[str, Any]], number: int, repo: str \| None) -> dict[str, Any] \| None` | 查表返回命中条目或 `None`（实现 D6 三级查表：③ 仅当 `repo is None` 时启用，显式 `repo` 未命中 ①② 直接返回 `None`） | 无 |
| `group_records_by_stage` | `(records: Iterable[dict]) -> dict[str, list[dict]]` | 活动分支记录 → `{stage_key: [record, ...]}`（`""` 为首个非空 user 前的前置桶，其余为非空 user 记录的 `record_id`） | 无 |
| `extract_stage_refs` | `(stage_records: Iterable[dict], title_index: dict[tuple[str \| None, int], dict[str, Any]]) -> list[dict[str, Any]]` | 单阶段原始记录 + 词典 → 规范化 `refs` 列表（实现 D7 三级优先级、助手 ≥2 频次门槛、去重、上限 5 与 D6 查表） | 无 |
| `build_stages` | `(records: Iterable[dict], max_stages: int = MAX_STAGES) -> list[Stage]` | 活动分支记录 → 附加好 `refs` 的 `Stage` 列表（实现 D8） | 无 |

### 3.2 既有符号修改点

| 位置 | 改动 |
|---|---|
| `Turn`（L34） | 末尾追加默认字段 `record_id: str = ""` |
| `Stage`（L42） | 末尾追加默认字段 `refs: tuple[dict[str, Any], ...] = ()` |
| `load_turns`（L279） | 构造 `Turn` 时写入 `record_id`（非空 `record["id"]` 否则 `f"ts:{ts}"`）；过滤规则不变 |
| `stage_summary`（L324） | 返回字典追加 `"refs": [dict(item) for item in stage.refs]`；其余键不变 |
| `render_markdown`（L346） | 阶段标题行按 D9 附加最多 2 条带标题的 `refs`；首行与 3 条 bullet 逻辑不变 |
| `build_journey`（L377） | 内部调用 `build_stages(records_list, max_stages=max_stages)`，同时基于 `records_list` 统计 `user_turns` / `changed_files`；签名与旧键不变 |
| `main`（L390） | 文本模式改用 `build_stages(branch, args.max_stages)` 传给 `render_markdown()`，保证与 `--json` 共享同一套 `refs`；CLI 参数与退出码不变 |
| `load_records` / `select_active_branch` / `compute_time_stats` / `segment_stages` | **不动** |

### 3.3 测试边界（`tests/unit/test_session_finalize_scripts.py` 扩展）

所有新增脚本单测均纯内存构造 dict / str（除 CLI 测试使用 `tmp_path`），不读真实 `$PI_SESSION_FILE`、不调外部 `gh`、不依赖网络。

| 测试（待新增，函数名即验收选择器） | 构造 | 断言 |
|---|---|---|
| `test_strip_skill_blocks_removes_closed_unclosed_and_keeps_plain` | 单行闭合 `<skill ...>#309</skill>\n#244`；**多行闭合** `<skill name="x">line1\n#309\nline2</skill>\n#244`；多块；**多行未闭合** `<skill name="x">line1\n#309`；无 skill 普通文本 | 单行与多行闭合后均仅剩 `#244`（无 `#309`）；多行未闭合截去尾部；普通文本原样返回 |
| `test_extract_text_refs_handles_urls_slugs_and_filters_noise` | `#244`、`看#245`、`#246帮`、`#2–#10`、`zhuxixi/zima-blue-cli#295`、`https://github.com/o/r/pull/294`、`https://github.com/o/r/issues/306#issuecomment-75` + 噪音 `### 标题`、`#0969DA`、`#fff`、`foo#123`、`&#123;`、`#L107-L109` | 精准抽出 8 条真引用（含中文紧贴 `#245`/`#246`，`/pull/294` 为 `pr`，URL/slug 带 `repo`）；0 条噪音命中 |
| `test_parse_gh_command_extracts_repo_kind_and_skips_list_or_heredoc` | `cd /a/zima-blue-cli && gh issue view 244 --json title`、`cd /a/zima-blue-cli/.pi/worktrees/issue-295-slug && gh pr view 294`、`cd .pi/worktrees/issue-295-slug && gh pr view 294`、`gh -R o/r pr merge 294 --squash`、`gh pr view 323 --repo=o/r`、`cd "$WT" && gh issue comment 244 --body-file - <<'EOF'\n#213\nEOF`、`gh issue list --limit 20`、`echo hello` | 前 6 条正确识别 `is_gh_query`/`repo`/`kind`/单号（绝对 worktree 路径取 `zima-blue-cli`，相对 worktree 路径与 `cd "$WT"` 均得 `repo=None`，heredoc `#213` 不入 `refs`）；`list` 得 `is_gh_query=True` 且 `refs=[]`；`echo` 得 `is_gh_query=False` |
| `test_parse_gh_titles_json_single_array_nested_and_missing_number` | 混合前缀 `exit=0\n---\n{"number":244,"title":"fix..."}`；无 `number` 的 `gh pr view 323 --json title` 配合 `cmd_info`；JSON 数组 `[{"number":282,"title":"..."}]`；`gh api` 嵌套 dict（带 `html_url` `/pull/11`） | 4 种全部解出精确 `(number, title, kind)` |
| `test_parse_gh_titles_plain_view_tsv_list_and_truncated_json` | `gh issue view 2` 纯文本 `title:\t[A3] ...`；`gh issue list` TSV `10\tOPEN\t[C4] ...\tenhancement`；`gh pr list` TSV `11\tfeat: ...\tbranch\tMERGED\t...`；被 `head` 截断的 JSON `{"body":"a \"title\":\"fake\"","number":244,"state":"OPEN","title":"real title","tail":` | 4 种全部解出精确标题且截断 JSON 不误命中 body 内转义 `"title"` |
| `test_extract_title_index_merges_longest_skips_errors_and_bounds_scan` | 关联 `toolCallId` 的成功/失败（`isError=True`）记录；同键截断前缀+完整版；同键重命名；两仓同号隔离；非 `gh` 命令的 `toolResult`；250KB 超长无 JSON 文本 | `isError=True` 与非 `gh` 跳过；截断与完整版取最长；重命名取最新；两仓同号互不覆盖；超长文本安全返回且有界 |
| `test_lookup_title_priority_and_cross_repo_ambiguity` | 词典含 `(None, 1)`、`("a", 2)`、`("a", 3)` 与 `("b", 3)`（不同标题）、`("a", 4)` 与 `("b", 4)`（前缀兼容标题） | 精确命中优先 → `(None, N)` → `repo=None` 时唯一/兼容兜底并带回条目 `repo`；`("a",3)`/`("b",3)` 歧义返回 `None`；显式 `lookup_title(idx, 2, repo="c")`（词典仅含 `("a",2)`）直接返回 `None`，不跨仓借用 |
| `test_extract_stage_refs_priority_assistant_threshold_and_caps` | 用户 `#244` + 命令 `gh pr view 294` + 助手提 `#213` 一次、`#282` 两次、URL 一次 + 构造 7 个引用测上限 + 含 `thinking` 块 `#999` | 优先级 user > command > assistant；`#213`（1 次）与 `thinking` `#999` 被过滤；`#282`（2 次）与 URL 入选；去重保序；总数 ≤ 5 |
| `test_build_journey_populates_stage_refs_across_merges_and_leading_turns` | ① 含前置无 user 助手轮 + 多轮 + `toolResult` 查 #244 后在后续轮引用 #244；② 10 轮触发 `max_stages=8` 合并后验证被合并两轮的 `refs` 并集；③ 无引用阶段返回 `refs == []` | 跨阶段查表命中 #244 标题；合并阶段不丢引用；无引用为 `[]`；`Turn.record_id` 填充且既有键不变 |
| `test_render_markdown_renders_resolved_refs_in_heading_only` | ① 1 条无 `repo` issue 标题；② 3 条带标题引用（含 PR 与超 60 字长标题）；③ URL/slug 自带 `repo` 且有标题（issue + PR）；④ 跨仓兜底带回 `repo` 引用；⑤ 仅 `title=None` 引用；⑥ 既有无 `refs` 旧 `Stage` | 标题行分别含 `（#244 ...）`、最多 2 条且 `PR #294` + 60 字截断、`{repo}#N` / `{repo} PR #N`、不追加括号、原样输出；所有情况均严格保持 3 条 `- ` bullet 且单条 ≤ 130 字符 |
| `test_main_json_and_text_include_resolved_refs` | `tmp_path` JSONL 含 user `#244` + `gh issue view 244 --json ...` 混合 `toolResult` + `<skill>#309</skill>` 用户消息；分别跑 `--json` 与默认文本模式 | `--json` 的 `stages[i]["refs"]` 含 `#244` 完整标题且无 `#309`；文本模式标题行含该标题；既有 exit 2 失败分支不变 |

## 4. `--json` 的 `stages[i].refs` 契约（新增字段；旧键全部保留）

| 键 | 类型 | 定义 |
|---|---|---|
| `stages[i].refs` | `list[dict]` | 本阶段识别到的引用列表，无引用时为空列表 `[]`，最多 5 条 |
| `refs[j].ref` | `str` | 展示用编号：裸/命令引用为 `#244`；URL 或 slug 归一化为 `owner/repo#244` |
| `refs[j].kind` | `str` | `"issue"` 或 `"pr"`（显式 `/pull/` / `gh pr` → `"pr"`；否则取词典 `kind`；缺省 `"issue"`） |
| `refs[j].number` | `int` | 正整数编号 |
| `refs[j].repo` | `str \| None` | 小写仓库短名：引用自带优先（来自 URL/slug/命令）；仅当引用原 `repo` 为 `None` 且命中 D6 ③ 跨仓兜底时带回命中条目的 `repo`；其余为 `None` |
| `refs[j].title` | `str \| None` | 离线从词典查得的标题原文（单行规范化空白）；未查到或跨仓歧义时为 `None` |
| `refs[j].source` | `str` | 发现来源：`"user"` / `"command"` / `"assistant"` |

既有 `meta` 全部键与 `stages[i]` 的 `index` / `user_request` / `tool_counts` / `written_files` / `last_assistant_text` 全部保留不变。

## 5. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|---|---|---|---|---|
| A1 | `<skill>` 注入块剥离（闭合 / 多块 / 未闭合 / 普通文本） | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k strip_skill_blocks -q` | 收集 1 个且通过 |
| A2 | 文本引用提取（`#N` / slug / URL）与噪音过滤（`###` / 颜色码 / `&#123;` / 锚点 / `foo#123`） | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k extract_text_refs -q` | 收集 1 个且通过 |
| A3 | `gh` 命令解析（`cd`/`-R`/`--repo`/URL 仓库提示、子命令单号、`list` 与 heredoc 排除、变量 `cd` 跳过） | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k parse_gh_command -q` | 收集 1 个且通过 |
| A4 | `toolResult` 标题解析（JSON 单对象混合前缀 / 缺 `number` / 数组 / 嵌套 + 纯文本 `title:\t` / TSV / 截断 JSON） | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k parse_gh_titles -q` | 收集 2 个且通过 |
| A5 | 标题词典构建与查表（`isError` 跳过、非 `gh` 跳过、最长前缀兼容 / 重命名合并、跨仓隔离与歧义返回 `None`、有界扫描） | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k "extract_title_index or lookup_title" -q` | 收集 2 个且通过 |
| A6 | 阶段引用发现优先级、助手 ≥2 频次门槛、`thinking` 排除、上限 5、去重保序 | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k extract_stage_refs -q` | 收集 1 个且通过 |
| A7 | `build_journey` 跨阶段复用、合并阶段并集、前置无 user 轮、无引用 `[]` | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k build_journey -q` | 收集 3 个（既有 2 + 新增 1）且通过 |
| A8 | `render_markdown` 标题行呈现（最多 2 条 / 60 字截断 / `PR #N` / 带 `repo`（含 URL/slug 自带与跨仓兜底）显示 `{repo}#N` 或 `{repo} PR #N` / 无标题不加括号）与 3-bullet ≤130 契约不变 | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k render_markdown -q` | 收集 4 个（既有 3 + 新增 1）且通过 |
| A9 | CLI `--json` 与文本模式端到端输出 `refs` + 既有失败分支（exit 2 / 畸形行 / 非法参数）不变 | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k main -q` | 收集 7 个（既有 6 + 新增 1）且通过 |
| A10 | SKILL.md 第 1 段话题条款（`stages[i].refs` / 禁裸编号 / 禁编造 / `标题未取到`）+ CHANGELOG `#295` 登记 + 既有 10 个契约不变 | 自动化验证（static） | `uv run pytest tests/unit/test_session_finalize_contracts.py -q` | 收集 12 个（既有 10 + 新增 2）且通过 |
| A11 | 全脚本单测（既有 37 + 新增 11 = 48）+ 全仓回归 + CI 全部 lint/format/arch 门禁（外加对 `pi/session-finalize/scripts/session_journey.py` 做 ruff/black 检查） | 自动化验证（build） | `uv run pytest tests/unit/test_session_finalize_scripts.py -q`；`uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60`；`uv run ruff check zima/ tests/ scripts/ pi/session-finalize/scripts/session_journey.py`；`uv run black --check zima/ tests/ scripts/ pi/session-finalize/scripts/session_journey.py --line-length 100`；`uv run lint-imports` | 全绿，覆盖率 ≥ 60% |
| U1 | 复现文件离线对账（worktree 内裸 `python3`，不依赖 pi 包加载路径） | 用户实测 | **可执行时机：实现完成后、push/合入前**。执行 `python3 <WT>/pi/session-finalize/scripts/session_journey.py --file ~/.pi/agent/agent-board/sessions/view_d96eba6714.jsonl --json` 与不带 `--json` 的文本模式各一次 | Stage 2 `refs` 含 `#244` 且 `title == "fix(executor): 超时不杀子进程——账本变部分快照 + 孤儿进程写已删除目录"`；文本模式 Stage 2 标题行含该标题（60 字内）；全文件所有阶段 `refs` 不含 `#309`；所有非空 `title` 均为真实标题而非噪音；耗时 < 2s |
| U2 | 真实 skill 端到端验证 | 用户实测 | **可执行时机：PR 合并后**。前置（缺一不可）：① 在主 checkout（`~/.pi/agent/settings.json` `packages` 指向 `../../git-repo/github/zima-blue-cli`）执行 `git checkout main && git pull`，确认 `git log -1 --oneline` 包含本次合并 commit；② **新开一个 pi 会话**（SKILL.md 在会话启动时载入）；③ 在会话中仅凭编号查看任一 GitHub issue（如「#295 帮我看一下」），再触发 `/skill:session-finalize` | 第 1 段旅程回放的阶段标题同时呈现编号与它要解决的具体问题（不再只显示「看 issue #N」），且未编造标题 |

*注：无法自动化 U1/U2 的原因——U1 依赖本机私有会话日志路径（单测纪律禁止读真实 `$PI_SESSION_FILE`）；U2 依赖真实 LLM 遵循 SKILL.md 生成中文旅程的端到端行为。*

## 6. 边界与降级

| 情形 | 行为 | 验收 |
|---|---|---|
| 文件缺失 / 空文件 / 0 条 message / 非法 CLI 参数 | 保持 `main` 返回 2 / `SystemExit(2)` 不变 | A9, A11 |
| `toolResult` 中 `isError=True` 或来自非 `gh` 命令 | 跳过标题解析，不污染词典 | A5 |
| `gh` 输出被 `head` / 50KB 截断或混有 `echo` 前缀 | `raw_decode` 扫描 + 截断 JSON 兜底；仍解析不出则跳过，不抛异常 | A4 |
| 会话中提了 `#N` 但从未查过标题 | `refs` 中该项 `title: None`，文本模式标题行不附加空括号；SKILL.md 指导模型从上下文提炼或做一次只读 `gh` 核对，仍无则写 `#N（标题未取到）` | A6, A8, A10 |
| 跨仓同号冲突或显式他仓未命中（如仓 A `#3` 与仓 B `#3` 标题不兼容，或显式 `repo=X` 但词典仅含 `(Y, N)`） | 查表返回 `None`（fail-closed，不猜、不跨仓借用） | A5 |
| 缺少 `record["id"]` 的异常记录 | `record_id` 回退到 `f"ts:{timestamp}"`，映射不崩溃 | A7 |
| 超大 `toolResult`（>200KB 或密集 `{`） | 按 `MAX_SCAN_CHARS` / `MAX_JSON_DECODES` 截断扫描，防止 O(n²) 卡顿 | A5 |
| 既有调用方直接构造无 `refs` 的 `Stage` 或只读旧 JSON 键 | `Stage.refs` 默认 `()`；旧键名与值均不变 | A7, A8 |

## 7. 非目标

- 不在 `session_journey.py` 中联网调用 `gh` 或启动任何子进程（方案 C）；如需演进可在现有 `refs` 结构上追加可选 `--resolve-refs`。
- 不修改 `user_request` 的生成规则（不改变现有 `user_request` 字段值，仅在引用发现阶段剥离 `<skill>`）。
- 不修改 `jfox-session-summary` / `jfox-session-to-permanent` 技能或 jfox CLI。
- 不从文件路径（如 `issue-244/spec.md`）或普通 commit message（`git commit -m "(#244)"`）反推引用，避免引入项目特定路径耦合。
- 不改变阶段切分算法（`segment_stages`）、活跃时长口径（#282）或分支选择（`select_active_branch`）。

## 8. 保证边界

1. **离线能力边界**：脚本只能提取在当前会话活动分支 `toolResult` 中**实际出现过**的 `gh` 标题；若整场会话只口头提到 `#244` 而从未执行过 `gh issue/pr view/list`，脚本侧 `title` 必为 `None`，此时依赖 SKILL.md 规则由模型从上下文或一次只读 `gh` 核对补全（U2 兜底）。
2. **多仓启发式边界**：当两个不同仓库的相同编号**均**在无 `cd` / 无 `-R` 的裸 `gh` 命令下被查看（两者的 `repo` 提示均为 `None`）时，词典无法区分仓库归属，会按 D6 保留最新一条；只有带有显式仓库提示（URL / `-R` / 纯路径 `cd`）才能完全隔离。
3. **助手文本启发式边界**：助手回复中的 `#N` 采用「同阶段出现 ≥ 2 次」门槛过滤偶发历史编号；若某阶段无用户/命令编号且助手回复仅提过一次 `#N`，脚本不会收录该 `#N`，仍需模型按 SKILL.md 纪律结合上下文补全。
4. **文档纪律不可机制强制**：SKILL.md 的「不得只留裸编号 / 不得编造标题」属于提示词契约，依赖模型遵守与 U2 实测兜底。
5. **非 GitHub 话题**：对于不含任何 issue/PR 编号的模糊指代（如「帮我修上面那个报错」），脚本不生成 `refs`，由 SKILL.md 的「阶段标题写清要解决的问题」规则覆盖。

## 9. 与既有契约的对账

| 既有契约 | 影响 |
|---|---|
| `tests/unit/test_session_finalize_contracts.py`（现有 10 个） | 全部保持绿灯；新增 2 个断言（SKILL.md 话题条款 + CHANGELOG `#295` 登记）。SKILL.md 新增文本不含 `BANNED_LITERALS`（`deepseek-v4` / `zai-coding-cn` / `/home/elling`） |
| `tests/unit/test_session_finalize_scripts.py`（现有 37 个，pytest `--collect-only` 实测） | 全部保持绿灯：`load_turns` 只出 `user`/`assistant`、`ToolCall` 相等、`render_markdown` 3 条 bullet 且单条 ≤ 130 字符、旧 `Stage`/旧 `meta` 均不破；新增 11 个单测 |
| `pi/README.md` 技能表 | 已有 `session-finalize` 条目，不改 |
| `CHANGELOG.md` `[Unreleased]` | 在 `### Fixes` 下新增一条 `#295` 登记（沿用 `#282` 格式） |
| `.github/workflows/integration-test.yml` | A11 命令逐条对齐 CI 的 `lint`（`ruff` / `black` / `lint-imports`）与 `test-fast`（`pytest --cov=zima --cov-fail-under=60`），并额外覆盖 `pi/session-finalize/scripts/session_journey.py` |
| AGENTS.md / CLAUDE.md | 遵守 PEP 8、type hints、black 100 列、Python 3.10+、不新增 skill 目录、pi 技能脚本带契约测试 |

## 10. 开放项（⏸ 时一并拍板）

1. `render_markdown()` 阶段标题行默认附加最多 2 条带标题的引用、每条标题截断 60 字符（默认采纳；若偏好只显示 1 条或更短长度可调）。
2. 当脚本产出 `title: None` 且会话上下文因压缩丢失原文时，允许模型在旅程回放前做一次只读 `gh issue/pr view <N> --json title` 核对（默认采纳；如希望绝对离线不触发任何额外命令可改为直接写 `#N（标题未取到）`）。
