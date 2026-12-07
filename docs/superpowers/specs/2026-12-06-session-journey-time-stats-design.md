# 根因报告 + 修复设计：session_journey 时长统计与本地时区（issue #282）

Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T17:06:00+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T17:26:00+08:00（R1 修订：G1、D1–D5 全部接受）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T17:34:00+08:00（R2 收敛轮修订：D1、D2 全部接受）
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-06T18:19:30+08:00（实现期按终审 CR 调整：D8 local 由固定偏移改为逐时间点 astimezone(None) 以修正 DST 跨越；§3.3 回退测试拓扑加链外记录 X 使断言能区分全量/链上统计）

仓：`zhuxixi/zima-blue-cli`（HEAD `4ecc51d`，main）· 路由：bug → systematic-debugging · 调研：`research/01–03`

## 0. 问题陈述

`pi/session-finalize/scripts/session_journey.py` 的 `meta` 只输出两个 UTC 原始时间戳（`first_ts` / `last_ts`），
不算时长、不做本地时区转换；而 `pi/session-finalize/SKILL.md:41` 的模板要求写「跨 <时长>」。于是模型只能自己拿两个
时间戳相减：算出的是墙钟跨度（把离开电脑的空档也算进去），而且原文是 UTC，容易被念成凌晨。实证（issue 正文 +
`research/02`）：墙钟 4h45m（复现文件后续追加后为 4h50m26s）、最大空档 4h0m19s、真实活跃约 48 分钟，模型报成
「跨约 4 小时 43 分」。

## 1. 根因（systematic-debugging Phase 1–3）

### 1.1 复现（确定性）

复现文件 `~/.pi/agent/agent-board/sessions/view_c45c92948d.jsonl` 仍在（268 条记录，v3）。`research/02` 按三种取材
实测：全部记录 → 最大空档 4h0m19s / 活跃 50m；仅 `type=message` → 4h1m25s / 48m；仅 user+assistant → 4h1m25s / 48m。
本会话文件同样可复现 `first_ts` 落在 `model_change` 上（比首条用户消息早 3.7 秒）。

### 1.2 数据流追踪

```
records（entry.timestamp = ISO 8601 UTC，官方钉死）
  → select_active_branch（现有，不改）
  → main L262–271：timestamps = 活动分支里所有带 timestamp 的记录 → meta.first_ts / last_ts（原文）
  → render_markdown L208–211 原样打印 / --json 原样输出
  → 模型读 JSON，模板要「时长」却没有任何字段给 → 模型自行相减 → 墙钟口径 + UTC 误读
```

坏值的产生点在最后一步（模型算术），但**使能点**在脚本：模板消费的统计量脚本不提供，且模板未定义「时长」语义。

### 1.3 根因陈述

脚本 `session_journey.py` 只暴露 UTC 原始时间戳，不提供模板所需的墙钟跨度 / 活跃时长 / 本地时间；SKILL.md 模板
要求「跨 <时长>」却未定义口径。两者叠加把统计推给了模型，模型默认按墙钟相减并把 UTC 原文当本地时间。
**这是设计缺口（#279 spec 未覆盖时间统计），不是实现错误**——脚本按其 spec 正确工作。

### 1.4 假设与最小验证

假设：脚本直接提供 `duration_*` / `active_*` / `*_display` 字段，模板改为引用这些字段并禁止自行相减后，模型不再计算，
报出的时长与脚本一致。最小验证 = 单测钉死纯函数（A1–A6）+ 对复现文件跑脚本对账数字（U1）+ 真实会话端到端（U2）。

## 2. 设计决策

| # | 决策 | 依据 |
|---|---|---|
| D1 | **活动事件集合** = 活动分支中 `type == "message"` 的记录（role 不限：user / assistant / toolResult / system）；排除 `custom` / `session_info` / `model_change` / `thinking_level_change` / `usage` / `compaction` / `context_edit` | `research/02` §3：`custom` 由扩展按需写入，时点不受用户/agent 活动约束（复现文件 `auto-rename-state` / `pi-recap:state` 落在空档边缘把 4h1m 削成 4h0m）；若扩展周期性写 `custom`，空档会被切碎 |
| D2 | **空闲口径**：相邻活动事件间隔 `gap > idle_threshold` → 整段计空闲；`gap ≤ idle_threshold` → 整段计活跃。`active_seconds = Σ{gap ≤ thr}` | 复用 `min(gap, thr)` 会给每个空档白送阈值秒数，多个中等空档时虚高；整段判定保守、可解释 |
| D3 | **墙钟口径** = 活动分支中**全部**带可解析 timestamp 记录的 `max − min`，即与现行 `first_ts` / `last_ts` 同一集合；`first_ts` / `last_ts` 语义与值**不变**（仍为 UTC 原文） | 向后兼容：这两个字段是现有 `--json` 契约的一部分，改动面最小 |
| D4 | 新增 `first_user_ts` / `last_user_ts`：首/末条 `type == "message"` 且 `message.role == "user"` 且 timestamp 可解析的记录的**原文** | issue 期望 3；保留原文与 `first_ts` 口径一致，机器可对账 |
| D5 | **时间戳解析**：`str` 且非空 → 末尾 `Z` 替换为 `+00:00` 后 `datetime.fromisoformat`；成功且 naive → 视为 UTC；非 `str` / 空 / 解析失败 → `None`，该记录不参与统计并计入 `unparsed_timestamps`（仅统计 timestamp 字段非空却解析失败的记录） | `requires-python >= 3.10`，CI 含 3.10：`fromisoformat` 直接吃 `Z` 要 3.11+（`research/01` §3）；容错与 `render_markdown` 现有哨兵测试一致 |
| D6 | `humanize_seconds(seconds) -> str`：`h = s//3600, m = (s%3600)//60, sec = s%60`；有 h → `f"{h}h{m:02d}m{sec:02d}s"`；无 h 有 m → `f"{m}m{sec:02d}s"`；否则 `f"{sec}s"`；负数钳到 0 | 确定性、可单测；`4h50m26s` / `48m57s` / `1m05s` / `5s` / `0s` |
| D7 | **显示格式** `format_display(dt, tzinfo)` = `dt.astimezone(tzinfo).strftime("%Y-%m-%d %H:%M:%S%z")`，例 `2026-11-27 08:17:36+0800`；作为独立字段 `first_ts_display` / `last_ts_display` 输出，不覆盖 `first_ts` / `last_ts` | 带偏移量，读者一眼知道时区；去掉毫秒利于人读；机器字段不动 |
| D8 | **resolve_tz(name)**：`"utc"` → `timezone.utc`；`"local"` → `None`，`format_display` 对 `None` 调 `dt.astimezone(None)`（逐时间点按系统本地规则转换，含 DST；不取"现在"的固定偏移） | 仓内 10 处本地时间用无参 `astimezone()`（`research/03` §1）；固定偏移在 DST 时区跨切换点会错 1 小时（终审 R-F1）；不支持命名时区（非目标） |
| D9 | **CLI**：`--idle-threshold <int>`（秒，默认 600，`≤ 0` → `parser.error`）；`--tz {local,utc}`（argparse `choices`，默认 `local`）。两者非法时 argparse 以 **`SystemExit(2)`** 退出（不是返回值），`main` 不捕获，进程退出码 2。`--file` / `--json` / `--max-stages` 不变 | issue 期望 2/4；沿用 `pi/*/scripts/*.py` 的 stdlib argparse 约定；R1-D1 实测 `parser.error` / `choices` 均抛 `SystemExit(2)` |
| D10 | **渲染首行**（`render_markdown` 文本模式 与 SKILL.md 模板同步）：`本会话共 <N> 轮、跨 <duration_human>（活跃 <active_human>），<first_ts_display> → <last_ts_display>，改动 <M> 个文件。` 缺字段回退：`duration_human`→`?`、`active_human`→`?`、`*_display`→对应原文 `first_ts` / `last_ts`→`?` | 模板与脚本输出同一形态，模型照抄即可；回退保证旧 meta（含哨兵 `"a"`/`"b"`）不抛异常 |
| D11 | **SKILL.md 第 1 段纪律**新增三条：① 时长与时间直接取 `meta.duration_human` / `meta.active_human` / `meta.first_ts_display` / `meta.last_ts_display`，**不要**用 `first_ts` / `last_ts` 自行相减或换算（它们是 UTC 原文，仅供对账）；② 「活跃」口径 = 相邻消息记录间隔 ≤ 600 秒计活跃、超过的整段计空闲，`--idle-threshold` 可调，墙钟跨度包含空闲；③ 可选参数 `--idle-threshold <秒>`、`--tz local|utc`（默认 `local`） | 把口径写进编排文档，模型不再自造定义 |
| D12 | **文档注册**：`CHANGELOG.md` `[Unreleased]` 新增 `### Fixes` 条目（`skill (session-finalize)` … (#282)）；`pi/README.md` 技能表已有该行，不改；新增契约测试锁 SKILL.md 模板字段与 CHANGELOG 登记 | `research/03` §3；CHANGELOG 全文 `### Fixes` ×15 为修复类先例 |

## 3. 组件契约（可测性拆分设计）

文件：`pi/session-finalize/scripts/session_journey.py`。保持「只有 `load_records` 与 `main` 碰文件系统」的三层分离；
新增全部为纯函数（`resolve_tz` 除外，见下）。类型标注齐全（AGENTS.md：PEP 8 + type hints）。

### 3.1 新增纯函数

| 函数（待新增） | 签名 | 输入 → 输出 | 副作用 |
|---|---|---|---|
| `parse_timestamp` | `(value: Any) -> datetime \| None` | ISO 字符串（含 `Z` / naive）→ aware datetime；非法 → `None` | 无 |
| `activity_events` | `(records: Iterable[dict]) -> list[datetime]` | 记录 → `type=="message"` 且 timestamp 可解析的时间点，升序 | 无 |
| `user_message_bounds` | `(records: Iterable[dict]) -> tuple[str, str]` | 记录 → (`first_user_ts`, `last_user_ts`) 原文；无用户消息 → `("", "")` | 无 |
| `compute_time_stats` | `(records: list[dict], idle_threshold: int) -> dict` | 活动分支记录 + 阈值 → §4 的 `duration_*` / `active_*` / `max_gap_*` / `activity_events` / `unparsed_timestamps` / `first_user_ts` / `last_user_ts` / `first_ts` / `last_ts` | 无 |
| `humanize_seconds` | `(seconds: int) -> str` | 整数秒 → D6 字串 | 无 |
| `format_display` | `(dt: datetime, tz: tzinfo \| None) -> str` | aware datetime + 目标时区 → D7 字串 | 无 |
| `display_timestamp` | `(raw: str, tz: tzinfo \| None) -> str` | 原文 → 显示字串；解析失败 / 空 → **原样返回** | 无 |
| `resolve_tz` | `(name: str) -> tzinfo \| None` | `"local"` / `"utc"` → tzinfo | 无（`"local"` 返回 `None` 哨兵） |

### 3.2 修改点

| 位置 | 改动 |
|---|---|
| `main` | 新增两个 argparse 参数与校验（D9）；`meta` 改为先由 `compute_time_stats(branch, args.idle_threshold)` 产出，再补 `file` / `records` / `skipped_lines` / `branch_fallback`（现有键不变）；`tzinfo = resolve_tz(args.tz)`；补 `first_ts_display` / `last_ts_display` / `tz` / `idle_threshold_seconds` |
| `render_markdown` | 首行改 D10 形态；其余逻辑不动 |
| `build_journey` / `load_turns` / `segment_stages` / `stage_summary` / `select_active_branch` / `load_records` | **不动** |

### 3.3 测试边界（`tests/unit/test_session_finalize_scripts.py` 扩展，复用 `_message(..., ts=)` helper）

| 测试（待新增，函数名即验收选择器） | 构造 | 断言 |
|---|---|---|
| `test_parse_timestamp_accepts_z_naive_and_rejects_garbage` | `"...Z"` / naive / `123` / `"garbage"` / `""` | aware UTC；naive→UTC；其余 `None` |
| `test_humanize_seconds_format_rules` | 参数化 `(0,"0s") (5,"5s") (65,"1m05s") (3600,"1h00m00s") (17426,"4h50m26s") (2937,"48m57s") (-3,"0s")` | 逐项相等 |
| `test_compute_time_stats_wall_active_user_bounds_and_custom_excluded` | model_change@T0、user@T0+4、assistant@T0+10、toolResult@T0+30、custom@T0+100、user@T0+3600、assistant@T0+3610；thr=600 | duration=3610；active=6+20+10=36；max_gap=3570；activity_events=5；first_user_ts=T0+4 原文、last_user_ts=T0+3600 原文；first_ts=T0 原文（含 model_change） |
| `test_compute_time_stats_threshold_boundary` | gap=600 / gap=601 | 600 计活跃、601 计空闲 |
| `test_compute_time_stats_single_message_and_empty` | 单条 user；空列表 | 单条：duration 0、active 0、max_gap 0、events 1、first==last；空：全 0 / `""` |
| `test_compute_time_stats_cross_day_and_unparseable_counted` | 跨午夜两条 + `"not-a-date"` + `123` 两条 message | 跨日 duration 正确；`unparsed_timestamps == 2`；不抛异常；这两条不进 activity_events |
| `test_format_display_fixed_offset_and_utc` | `datetime(2026,11,27,0,17,36,tzinfo=utc)` | `timezone(timedelta(hours=8))` → `2026-11-27 08:17:36+0800`；`utc` → `2026-11-27 00:17:36+0000` |
| `test_local_display_follows_tz_dst_rules` | `monkeypatch.setenv("TZ", "EST5EDT,M3.2.0/2,M11.1.0/2")` + `time.tzset()`，`finally` 恢复并再次 `tzset()`；`skipif(not hasattr(time, "tzset"))` | `resolve_tz("local") is None`；`format_display` 冬季 `2026-01-15 07:00:00-0500`、夏季 `2026-07-15 08:00:00-0400`；`resolve_tz("utc") is timezone.utc` |
| `test_display_timestamp_tolerates_unparseable` | `"a"` / `""` | 原样返回 |
| `test_render_markdown_first_line_uses_human_durations_and_display` | 新 meta 全字段 | 首行含 `跨 4h50m26s（活跃 48m57s）` 与两个 display 字串 |
| `test_render_markdown_accepts_legacy_meta` | 旧 meta（`first_ts="a"`, `last_ts="b"`，无新键） | 不抛异常；首行含 `a → b` 与 `跨 ?` |
| `test_main_json_meta_time_fields_default_local` | tmp JSONL 固定时间戳；`main(["--file",p,"--json"])` | `meta.duration_seconds` 等数值正确；`meta.tz == "local"`；`idle_threshold_seconds == 600`；旧键 `first_ts` 原文不变 |
| `test_main_tz_utc_and_idle_threshold_flags` | 同上 + `--tz utc` / `--idle-threshold 3600` | display 后缀 `+0000`；`--idle-threshold 3600` 下 `active_seconds == 3610`（3600s 空档被计入活跃，区别于默认阈值下的 10） |
| `test_main_rejects_invalid_idle_threshold_and_tz` | `--idle-threshold 0` / `--idle-threshold -5` / `--tz mars` | `pytest.raises(SystemExit) as exc`，`exc.value.code == 2`（argparse 不返回值，R1-D1） |
| `test_main_branch_fallback_stats_use_full_records` | tmp JSONL，文件顺序 `[X(root 链外, ts 最早), o(parentId="missing"), A(parentId=o), B(parentId=A)]`：由**末记录 B 的父链** B→A→o→`"missing"` 触发回退（`select_active_branch` 只在末记录父链走到缺失 id 时回退，游离在链外的孤儿不触发），`--json` | `meta.branch_fallback is True`；`activity_events == 4`；`duration_seconds == 4800`；`first_ts == X 原文`（链上统计会是 3 / 1200 / o 原文） |

**边界说明**：除 `test_local_display_follows_tz_dst_rules` 外，所有测试不依赖机器时区（固定偏移 `timezone(timedelta(hours=8))`
注入）；不读真实 `$PI_SESSION_FILE`（现有测试文件 docstring 纪律不变）。测试文件需新增 `import pytest`（`pytest.raises`）与 `import time`（`tzset`）。

## 4. `--json` 的 `meta` 契约（新增字段；旧键全部保留）

| 键 | 类型 | 定义 |
|---|---|---|
| `duration_seconds` / `duration_human` | int / str | D3 墙钟跨度 |
| `active_seconds` / `active_human` | int / str | D2 活跃时长 |
| `max_gap_seconds` / `max_gap_human` | int / str | 相邻活动事件的最大间隔（< 2 个事件 → 0）；用于向用户解释墙钟与活跃之差 |
| `activity_events` | int | 参与活跃统计的 message 记录数 |
| `unparsed_timestamps` | int | timestamp 非空却解析失败的记录数（活动分支内） |
| `idle_threshold_seconds` | int | 回显 |
| `first_user_ts` / `last_user_ts` | str | D4，原文 |
| `first_ts_display` / `last_ts_display` | str | D7；原文为空 / 不可解析时等于原文 |
| `tz` | str | `"local"` / `"utc"`，回显 |
| `first_ts` / `last_ts` | str | **不变**（UTC 原文，活动分支全部记录） |

## 5. 验收矩阵

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|---|---|---|---|---|
| A1 | 时间戳解析（`Z` / naive / 非法），3.10 兼容 | 自动化验证（unit） | `uv run pytest tests/unit/test_session_finalize_scripts.py -k parse_timestamp -q` | 收集 1 个且通过 |
| A2 | `humanize_seconds` 格式规则 | 自动化验证（unit） | `… -k humanize -q` | **收集 7 个**（同一函数 7 组参数化，pytest 逐例计数）且通过 |
| A3 | 墙钟 / 活跃 / 空档 / 用户消息边界 / 阈值边界 / 跨日 / 不可解析 / 单条 / 空 / `custom` 排除 | 自动化验证（unit） | `… -k time_stats -q` | **收集 4 个**（4 个 `test_compute_time_stats_*`）且通过（分支回退归 A6，R2-D1） |
| A4 | 显示格式 / 本地时区 DST 规则 / 不可解析容错 | 自动化验证（unit） | `… -k "display or resolve_tz" -q` | 收集 ≥ 3 个且通过 |
| A5 | `render_markdown` 首行 + 旧 meta 容错 | 自动化验证（unit） | `… -k render_markdown -q` | 收集 ≥ 3 个（含既有 1 个）且通过 |
| A6 | CLI：`--json` 新字段、`--tz`、`--idle-threshold`、非法值 exit 2、**分支回退下统计基于全量记录** | 自动化验证（unit） | `… -k main -q` | **收集 6 个**（既有 2 个 + 新增 4 个，含 `test_main_branch_fallback_stats_use_full_records`）且通过 |
| A7 | SKILL.md 第 1 段模板引用 `duration_human` / `active_human`、不再含「跨 <时长>」；CHANGELOG 登记 #282；既有 8 个契约不破 | 自动化验证（static） | `uv run pytest tests/unit/test_session_finalize_contracts.py -q` | 收集 ≥ 10 个且通过 |
| A8 | 失败分支（缺失 / 空 / 无 message → exit 2）不变；全仓回归 + lint + 格式 | 自动化验证（build） | `uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60`；`uv run ruff check zima/ tests/`；`uv run black --check zima/ tests/ --line-length 100` | 全绿，覆盖率 ≥ 60% |
| U1 | 复现文件数字对账 | 用户实测 | 在 worktree 内直接跑脚本（纯 python3，不经 pi 加载路径）：`python3 <WT>/pi/session-finalize/scripts/session_journey.py --file ~/.pi/agent/agent-board/sessions/view_c45c92948d.jsonl --json`，再跑一次加 `--tz utc` | `duration_human` ≈ `4h50m26s`（文件若再追加允许更大）；`active_human` 在 `48m`–`50m`；`max_gap_human` ≈ `4h1m25s`；`first_user_ts == 2026-11-27T00:17:40.553Z`；`first_ts_display` 为 `+0800` 的 `08:17:36`；`--tz utc` 下为 `00:17:36+0000` |
| U2 | 真实 skill 端到端 | 用户实测 | **可执行时机：PR 合并后**。前置（缺一不可）：① 在主 checkout 执行 `git checkout main && git pull`，并用 `git log -1 --oneline` 确认 main 已含该 PR 的合并 commit（pi 经 `~/.pi/agent/settings.json` 从主 checkout 本地路径加载 `pi/` 技能包，不拉取会跑在旧 SKILL.md / 脚本上）；② 从主 checkout **发起新会话**（SKILL.md 在会话启动时读取）。然后在长会话（含 ≥ 10 分钟空档）末尾触发 `session-finalize` | 旅程首行同时给出「跨 <墙钟>（活跃 <活跃>）」与本地时间范围；模型未自行用 `first_ts` / `last_ts` 相减；用户看到的本地时间与墙钟一致 |

## 6. 边界与降级

| 情形 | 行为 | 验收 |
|---|---|---|
| 记录为空 / 无 message / 文件缺失 | `main` exit 2（现状不变） | A6 既有 + A8 |
| 活动事件 < 2 个 | `active_seconds = 0`、`max_gap_seconds = 0`；`duration` 仍按全部记录算 | A3 |
| 无用户消息 | `first_user_ts = last_user_ts = ""` | A3 |
| timestamp 非法 / 非 str | 跳过并计入 `unparsed_timestamps`，不抛异常 | A3、A4 |
| naive timestamp | 视为 UTC | A1 |
| 分支回退（`branch_fallback = true`） | 统计基于回退后的全量记录（与 `first_ts` 现状一致） | A6 `test_main_branch_fallback_stats_use_full_records`（拓扑见 §3.3）；既有 `test_select_active_branch_*` 不变 |
| `resolve_tz("local")` 在系统时区不可解析时 | 本地时区按 `astimezone(None)` 逐时间点解析；系统无 tz 规则时 Python 回退为固定偏移；不额外处理 | 保证边界 §8 第 3 条 |
| 旧消费者只读 `first_ts` / `last_ts` | 值不变 | A6 |

## 7. 非目标

- 不支持命名时区（`Asia/Shanghai` 等），不引入 `zoneinfo`。
- 不改 `first_ts` / `last_ts` 的语义与值；不改阶段切分 / 分支选择 / 工具统计。
- 不做每阶段时长（per-stage timing）；不改 `jfox-session-to-permanent` / `jfox-session-summary` / jfox CLI。
- 不把「活跃」写进 jfox summary 的 frontmatter（U2 只看旅程首行）。
- 不处理 `message.timestamp`（epoch ms 嵌套字段）——与 entry 级重复，不用。

## 8. 保证边界

1. 「活跃时长」是**口径定义**，不是真实注意力的测量：阈值内的小空档算活跃、阈值外的整段算空闲，与实际可有数分钟偏差；
   `max_gap_human` 用于解释差异，不保证穷尽所有空档。
2. 活动事件排除 `custom` 等扩展记录是保守选择：若未来某扩展把真实用户活动只写在 `custom` 里（不经 message），本统计会漏算——
   以 pi 官方 session-format 为准，当前不存在此类记录。
3. `--tz local` 取的是**运行脚本那台机器**的系统时区规则，按每个时间点各自解析（含 DST）；远程 / 容器里跑脚本会得到容器时区。
4. 本设计只保证脚本输出正确、模板指引明确；模型是否照抄仍受 SKILL.md 契约约束（U2 兜底），不能机制强制。
5. 单测不读真实会话文件；真实文件的数字对账由 U1 承担。

## 9. 与既有契约的对账

| 既有契约 | 影响 |
|---|---|
| `test_session_finalize_contracts.py` 8 个（章节标题 / 降级 token / 禁硬编码模型与机器路径 / README+CHANGELOG 登记 / 脚本存在） | 不破；新增 2 个锁模板字段与 #282 登记（A7）。SKILL.md 新增文本不含 banned 字面量 |
| `test_session_finalize_scripts.py` 16 个（`uv run pytest --collect-only -q` 实测；`def test` 亦 16） | 不破：`render_markdown` 哨兵测试靠 D10 回退；`build_journey` / `main --json` 测试只断言旧键 |
| `pi/README.md` 技能表 | 不改 |
| 官方 `docs/session-format.md`：entry timestamp ISO 8601，嵌套 message.timestamp epoch ms | 只用 entry 级；解析规则 D5 |
| AGENTS.md：PEP 8、type hints、`uv`；skill 命名 ≤5500 词 | 遵守；不新增 skill / 目录 / 脚本文件 |
| CLAUDE.md「pi skill scripts have contract tests」 | 延续：契约测试加锁 |

## 10. 开放项（⏸ 时一并拍板）

1. 首行是否带时间范围 `<first_ts_display> → <last_ts_display>`（默认：带；不带则首行更短但失去「几点到几点」）。
2. `--idle-threshold` 默认 600 秒（issue 建议；默认采纳）。
3. 是否输出 `max_gap_human`（默认：是；否则模型解释墙钟/活跃差异时无依据）。
