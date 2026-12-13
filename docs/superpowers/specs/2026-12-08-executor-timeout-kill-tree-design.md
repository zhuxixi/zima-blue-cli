Drafted: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-08T08:36:00+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-08T08:51:19+08:00
Revised: zai-coding-cn/glm-5.4 (selected) · zai-coding-cn/glm-5.4 (physical) @ 2026-12-08T09:12:00+08:00

# Spec：executor 超时真正生效 + 杀进程树 + 账本标注 partial（issue #244）

- **状态**：draft v3，两轮交叉复核已收敛（第 2 轮 0 真缺口 / 4 细化已处置），待用户批准
- **日期**：2026-12-08
- **父 issue**：#244 `fix(executor): 超时不杀子进程——账本变部分快照 + 孤儿进程写已删除目录`
- **路由**：bug → systematic-debugging（根因报告见 §3，修复设计见 §5–§8）
- **代码基线**：main@a90cf54（PR #243 合入提交）
- **调研留痕**：`~/.github-issue-driven/zhuxixi/zima-blue-cli/issue-244/research/round1-root-cause.md`、`round2-change-surface.md`
- **关联**：#213（账本引入方；其设计文档 `docs/superpowers/specs/2026-09-14-usage-ledger-design.md` 钉住的落盘/展示形状由本 spec 增量修订，见 §6.7）、#212（额度优化目标）、#202（failure guard——其 `invalid_timeout` 分支因本 bug 在常见跑飞形态下事实不可达）

---

## 1. 目标

让 PJob 的 `spec.execution.timeout` 对 agent 子进程**真正生效**：到点即终止**整棵**agent 进程树，然后在进程已死的前提下采集账本、清理临时目录，并把被 zima 主动终止的账本标注为 partial，不再被当成完整数据读。

**成功判据**：一个会持续输出（或静默挂起）的 agent 子进程，在 `timeout` 秒后 (a) 自身及其派生的子孙进程全部消失；(b) `ExecutionResult.status == TIMEOUT`、`returncode == 124`；(c) 账本 `usage.collected == True` 且 `usage.partial == True`、`partial_reason == "timeout"`；(d) 临时目录已删除，runtime-state 文件落 `status=timeout`。

## 2. 非目标

- 不改 `timeout` 的默认值（仍为 0 = 不限），不加 agent 级默认超时。
- 不改 `daemon_scheduler._kill_pjob`（作用于 background_runner，30s grace）与 `background_runner` 的 SIGTERM 安装逻辑；`pjob cancel` CLI 的外部 kill 流程不动。
- **不改外部 cancel 路径的状态语义**：`pjob cancel` / daemon kill → `executor.cancel()` → 子进程 rc=-15 → `status=FAILED` 保持现状；本 spec 只让该路径的账本也标 `partial`（见 D8）。
- 不改 failure_guard 的映射（timeout 仍按 #202 计为 countable failure）。
- 不改 `ExecutionStatus` / returncode 约定（TIMEOUT=124、CANCELLED=130 不变）。
- 不采集 kimi / claude 类型 agent 的用量（沿用 #213：仅 pi）。
- 不引入 `psutil`；不为 Windows 新增 CI（已有，见 §11）。
- 不改 `<zima-review>` 解析、postExec action 的触发条件。

## 3. 根因报告（systematic-debugging 四阶段结论）

### 3.1 症状 vs 根因

| 层级 | 事实 |
|---|---|
| 症状（issue 原文） | `except subprocess.TimeoutExpired` 不终止子进程，`finally` 在活进程下采账本 + `rmtree` |
| 根因 | `PJobExecutor._run_command`（`zima/execution/executor.py` L1101–1180）先用 `for line in process.stdout` / `process.stderr` 把两个管道**阻塞读到 EOF**，之后才 `process.wait(timeout=...)`。读管道阶段没有 deadline，`TimeoutExpired` 只在"进程已关闭 stdio 但自己还活着"这一窄情况下抛出 |

### 3.2 复现证据（直接调用真实 `_run_command`，`timeout=2`）

| 场景 | 结果 | 含义 |
|---|---|---|
| A 进程持续输出 6s | 6.0s 后正常返回 rc=0 | 超时未生效 |
| B 进程静默 `sleep 30` | 挂到被外层 guard 杀死 | 超时未触发 |
| C 进程关闭 stdio 后 `sleep 30` | 2.0s 抛 `TimeoutExpired`，孤儿存活 | 今天唯一能进 issue 所述分支的路径 |

同根缺陷：stdout/stderr **串行**读取，子进程 stderr 写入超过管道缓冲（Linux 64KB）即与父进程互锁。

### 3.3 历史与影响面

- 结构自 `executor.py` 首个提交 2182cee（#118）即存在；#213（a90cf54）在 `finally` 加账本采集，把后果从"孤儿进程"放大为"孤儿 + 部分快照 + 写已删除目录"。
- 本机 `*-pi-cr-job.yaml` 全配 `timeout: 1800`，实际从不生效；挂死的 CR 使 runtime-state 永久 `running`，`wait-cr.py` 等不到完成信号。
- failure_guard（#202）`status == "timeout" → invalid_timeout`（`failure_guard.py` L212）**仅在场景 C 这一罕见路径可达**；持续输出 / 静默挂起两种常见跑飞形态下事实不可达。修复后在全部超时形态下激活（原设计意图）。

### 3.4 仓内正确范例（Phase 2 对照）

`KeyboardInterrupt` 分支、`cancel()`、`daemon_scheduler._kill_pjob`、`pjob cancel` CLI 都是 terminate → wait → kill 链；差异点：前三者只杀**直接子进程**，`pjob cancel` 在 Windows 用 `taskkill /T` 杀树。

## 4. 术语

| 术语 | 含义 |
|---|---|
| 进程树 | agent 子进程及其派生的全部子孙进程（pi-subagents 派生的 child pi 就是孙进程） |
| pgid / `killpg` | POSIX 进程组 id；`Popen(start_new_session=True)` 使子进程 pgid == pid，`os.killpg` 一次信号整组；`os.killpg(pgid, 0)` 只探测不发信号，组内无进程时抛 `ProcessLookupError` |
| EOF | 管道写端全部关闭；`for line in stream` 只在 EOF 返回 |
| deadline | `time.monotonic() + timeout`；`timeout == 0` 时为 None（不限） |
| 账本 partial | agent 被 zima **主动终止**（超时、Ctrl+C、`cancel()`）后采集的账本：已持久化的 turn 全部计入，正在进行的 turn 可能缺失 |
| 读者线程 | `_pump_streams` 里只做 `readline` + 入队的 daemon 线程，stdout / stderr 各一 |
| 存活断言 | 一律用 `zima.execution.history._is_pid_alive(pid)`（Windows 走 ctypes `GetExitCodeProcess`，Unix 走 `os.kill(pid, 0)`）；测试与实现**禁止**直接写 `os.kill(pid, 0)`（Windows 上它会 TerminateProcess 目标） |

## 5. 已拍板的设计决策

| # | 决策 | 备选与否决理由 |
|---|---|---|
| D1 | deadline 覆盖**读管道阶段**：stdout/stderr 各一个读者线程入队，主线程 `queue.get(timeout=remaining)` 消费并写控制台 | `communicate(timeout=)` 否决：缓冲全部输出到结束，丢失实时日志 tail（CR 日志靠实时写）；`selectors` 否决：Windows 不支持管道 |
| D2 | 超时杀**整棵树**：`Popen(start_new_session=True)` + POSIX `os.killpg`；Windows `taskkill /T` → grace → `taskkill /F /T` | 只杀直接子进程否决：pi-subagents 的孙进程成为孤儿，正是 #212 的额度泄漏；`psutil` 否决：新依赖；`/proc` 遍历否决：竞态且 Linux-only |
| D3 | 终止链抽成**一个** helper `terminate_process()`，`KeyboardInterrupt` 分支、`cancel()`、超时路径三处共用；**三处调用前都做 `is not None` 守卫**（Ctrl+C 可落在 Popen 之前） | 维持三份重复否决：issue 要求复用，且三份已证明会漂移 |
| D4 | 账本加 `partial: bool`（所有 collected 记录都有）+ `partial_reason`（仅 partial 时），在 `collect_usage()` 边界添加，`merge_usage()` 保持纯函数，失败形态不变 | 只靠 `status == timeout` 推断否决：issue 明确要求账本自带标记；消费方按 usage 聚合时不一定 join status |
| D5 | 超时时保留已捕获输出：`TimeoutExpired(command, timeout, output=<stdout>, stderr=<stderr>)` → `result.stdout/stderr` | 丢弃否决：runtime-state 的 `stdout_preview` 在超时场景永远为空，排障无据 |
| D6 | grace 默认 5s（与现有分支/`cancel()` 一致）；`terminate_process(grace_seconds=None)` 在**调用时**解析模块常量，测试可 monkeypatch 缩短；超时总延迟：正常路径 ≤ timeout + 2×grace；组内残员阶段（SIGTERM 后组未退 / SIGKILL 后组未退 / §6.5 防御性收尾）各可能再加 ≤ 2×grace（与 §11 口径对齐） | 30s（daemon 对 background_runner 的 grace）否决：agent 不需要那么长；0s 否决：不给 agent 刷盘 session 的机会 |
| D7 | `_run_command` 返回契约 `(rc, stdout, stderr, pid)` 与抛 `TimeoutExpired` **不变**；新增不变量"返回或抛出时子进程树已死" | 改返回值否决：约 30 处 `patch.object(executor, "_run_command", return_value=(0,"","",12345))` 依赖该形状 |
| D8 | `partial_reason` 取值封闭集合 `{"timeout", "cancelled"}`：TIMEOUT 状态 → `"timeout"`；CANCELLED 状态**或** `cancel()` 被调用过（内部标记 `_cancel_requested`）→ `"cancelled"`——这样外部 cancel 路径（`pjob cancel` / daemon kill → rc=-15 → FAILED）的账本也被标注，而其 status 语义不变 | 只覆盖 KeyboardInterrupt 否决：外部 cancel 是更常见的 zima 主动终止路径，不标则 issue 核心危害只修一半 |
| D9 | `_pump_streams` 返回 `PumpHandle(timed_out, readers, queue)` 小状态对象，`drain_streams(handle, ...)` 消费它——两个契约可拼装 | 返回 bool 否决：`_run_command` 拿不到读者线程与队列，强杀后无法收尾已入队输出（R1-G1） |
| D10 | `terminate_process(tree=True)` 在 POSIX 下的"已退出"快捷返回，**仅在进程组已消失时**成立；直接子进程已退但组内仍有成员（孙进程持管道）→ 继续组信号，用 `_wait_group_gone` 轮询替代 `wait()` | 只看 `poll()` 否决：孙进程持管道正是读者线程不 EOF 的成因，快捷返回会漏杀（R1-D5） |

## 6. 组件契约

### 6.1 `zima/execution/process_control.py`（待新增）

```python
TERMINATE_GRACE_SECONDS: float = 5.0

def terminate_process(
    process: "subprocess.Popen",
    *,
    grace_seconds: Optional[float] = None,   # None → TERMINATE_GRACE_SECONDS（调用时解析）
    tree: bool = True,
) -> str: ...
```

- 返回 `"exited"`（无需发信号）/ `"terminated"`（优雅信号后退出）/ `"killed"`（需要强杀）。
- 决策顺序：
  1. `grace = TERMINATE_GRACE_SECONDS if grace_seconds is None else grace_seconds`。
  2. **Windows**（`sys.platform == "win32"`）：`child_alive = process.poll() is None`（`os.getpgid` 在 Windows 上不存在，先 poll 无碍）；`not child_alive` → `"exited"`（`taskkill /T` 依赖父子关系枚举，直接子进程已退则无法找到孙进程——见 §11 边界）。`tree=True` → `_windows_taskkill(pid, force=False)` → `process.wait(grace)` → 超时 `_windows_taskkill(pid, force=True)` → `process.wait(grace)`；`tree=False` → `process.terminate()` → `wait(grace)` → `process.kill()` → `wait(grace)`。沿用 `zima/commands/pjob.py` L955–975 的既有写法。
  3. **POSIX**：**先** `kind, target = _posix_target(pid, tree)`，**再** `child_alive = process.poll() is None`——`poll()` 会回收僵尸子进程，而被回收的 pid 不再应答 `os.getpgid`；若先 poll，「直接子进程已死但组内仍有存活孙进程」（正是 D10 要覆盖的场景）会退化为 pid-only 目标、什么也杀不到。僵尸子进程仍应答 `getpgid`；若 `getpgid` 抛 `ProcessLookupError`（pid 已被别处回收），在 `tree=True` 契约（`start_new_session=True` ⇒ pgid == pid）下回退 `("pgid", pid)`——但 `pid == os.getpgrp()` 时仍回退 `("pid", pid)`（绝不对自己所在的进程组发信号）。
     - `kind == "pgid"`：若 `not child_alive and _group_gone(target)` → `"exited"`。否则 `os.killpg(target, SIGTERM)`（`ProcessLookupError` → `"exited"`）；等待：`child_alive` → `process.wait(grace)`，否则 `_wait_group_gone(target, grace)`；超时 → `os.killpg(target, SIGKILL)` → 再等一次 → `"killed"`；否则 `"terminated"`。
     - `kind == "pid"`：`not child_alive` → `"exited"`；`os.kill(pid, SIGTERM)` → `wait(grace)` → 超时 `SIGKILL` → `wait(grace)`。
  4. 异常策略：只吞进程生命周期错误（`ProcessLookupError`/`LookupError`、`OSError`、`subprocess.TimeoutExpired`），折算成返回值；其他异常照常抛。
- 模块内私有 helper（均为待新增）：
  - `_posix_target(pid, tree) -> tuple[str, int]`：纯计算；`tree` 且 `os.getpgid(pid) != os.getpgrp()` → `("pgid", os.getpgid(pid))`，否则 `("pid", pid)`——**绝不对自己所在的进程组发信号**。`getpgid` 抛 `ProcessLookupError`（pid 已被回收）时，`tree=True` 下回退 `("pgid", pid)`（pgid == pid 契约，除非 pid 是我们自己组的 leader）；其他 `OSError` 仍回退 `("pid", pid)`。
  - `_group_gone(pgid) -> bool`：`os.killpg(pgid, 0)` 抛 `ProcessLookupError` → True；`PermissionError` 或成功 → False。
  - `_wait_group_gone(pgid, timeout) -> bool`：每 0.1s 轮询 `_group_gone`，超时返回 False。
  - `_windows_taskkill(pid, *, force: bool) -> None`：唯一 `subprocess.run` 调用点；argv 恰为 `["taskkill", "/T", "/PID", str(pid)]`（force 时在 `/T` 前插 `/F`）；`subprocess.run(..., timeout=10)`，`OSError` 与其 `TimeoutExpired` 均被吞掉。
  - **常量引用约束**：模块只 `import signal`，`signal.SIGTERM` / `signal.SIGKILL` 仅在 POSIX 分支内引用；**禁止**模块顶层 `from signal import SIGKILL`——Windows Python 无该属性，会在 import 期炸掉整个模块（含 Windows 分支与全部单测）。
- 副作用（信号 / 外部命令）只发生在 `terminate_process`、`_group_gone`、`_wait_group_gone`（signal 0 探测）与 `_windows_taskkill`。

### 6.2 `executor._pump_streams(process, emit, deadline) -> PumpHandle`（待新增，模块级）

```python
@dataclass(frozen=True)
class PumpHandle:
    timed_out: bool
    readers: tuple[threading.Thread, ...]
    queue: "queue.Queue[tuple[str, Optional[str]]]"   # line 为 None 表示该流 EOF
```

- 两个 daemon 读者线程各持一条管道，`for line in stream: q.put((tag, line))`，EOF 时 `q.put((tag, None))`。
- `emit(tag: str, line: str)` **只在调用方线程**执行（保持控制台/日志写入单线程，与今天一致）。
- `timed_out=False`：两条管道都 EOF；`True`：`deadline` 先到。`deadline is None` 时 `q.get(timeout=None)`。
- 到 deadline 时队列里可能还有未消费行：原样留在 `handle.queue`，由 `drain_streams` 收尾。
- 读者线程若因某个子孙进程仍持有管道而阻塞，按 daemon 线程放弃，不阻塞返回。

### 6.3 `executor.drain_streams(handle: PumpHandle, emit, *, settle_seconds: float = 1.0) -> None`（待新增）

- `terminate_process` 之后调用：对 `handle.readers` 各 `join(timeout=settle_seconds)`，再 `get_nowait` 清空 `handle.queue`，逐行 `emit`（跳过 None 哨兵）。保证强杀前已入队的输出不丢。

### 6.4 `executor._run_command` 改造（契约见 D7）

1. `Popen(..., start_new_session=True)`；`self._current_process = process`。
2. `deadline = time.monotonic() + timeout if timeout > 0 else None`。
3. `handle = _pump_streams(process, emit, deadline)`，`emit` 写 `sys.stdout`/`sys.stderr`（保留现有 `OSError/IOError` 防护）并追加到 `stdout_lines`/`stderr_lines`。
4. 未超时：`rc = process.wait(timeout=_remaining(deadline))`；抛 `TimeoutExpired` 则视为超时（覆盖场景 C：stdio 已关但进程存活）。`_remaining(deadline) -> Optional[float]`（待新增私有 helper）：`None if deadline is None else max(0.0, deadline - time.monotonic())`。
5. 超时：`terminate_process(process)` → `drain_streams(handle, emit)` → `raise subprocess.TimeoutExpired(command, timeout, output="".join(stdout_lines), stderr="".join(stderr_lines))`。
6. 否则返回 `(rc, "".join(stdout_lines), "".join(stderr_lines), process.pid)`。`finally` 关闭 `stdin_handle`（不变）。

### 6.5 `executor.execute()` / `cancel()` 改动

- `__init__`：新增 `self._cancel_requested: bool = False`；`execute()` 在置 `self._current_process = None` 处（L654）同时置 `self._cancel_requested = False`。
- `except subprocess.TimeoutExpired as exc`：`status=TIMEOUT`、`returncode=124`、`error_detail` 不变；**新增** `result.stdout = exc.stdout or ""`、`result.stderr = exc.stderr or "Execution timed out"`；**防御性** `if self._current_process is not None: terminate_process(self._current_process)`（幂等）：进程组已消失时立即返回 `"exited"`；若 SIGKILL 已发但组内仍有残员（§11 边界所述罕见情形），按 §6.1 顺序再收尾一次，最坏再花 2×grace——计入 §11 时延口径。
- `except KeyboardInterrupt`：`if self._current_process is not None: terminate_process(self._current_process)`；status/returncode 不变。
- `cancel()`：`if self._current_process is not None and self._current_process.poll() is None:` → `self._cancel_requested = True` → `terminate_process(self._current_process)` → `return True`；否则 `return False`。
- `_partial_reason(status: ExecutionStatus, cancelled: bool = False) -> Optional[str]`（待新增，纯函数）：`TIMEOUT → "timeout"`；`CANCELLED` 或 `cancelled` → `"cancelled"`；其余 `None`。
- `finally` 第 14 步：`collect_usage(session_dir, agent_type=..., partial_reason=_partial_reason(result.status, self._cancel_requested))`；fail-open 的 `try/except` 包装不变。

### 6.6 `zima/execution/usage_collector.py` 改动

- `collect_usage(session_dir, agent_type="pi", *, partial_reason: Optional[str] = None)`：keyword-only，现有两处调用不改也能跑。collected 形态追加 `"partial": partial_reason is not None`；partial 时追加 `"partial_reason": partial_reason`。失败形态（`{"collected": False, "reason": ...}`）**不加任何键**。
- `format_usage_line`：`usage.get("partial")` 为真时在行尾追加 `  ·  partial (<reason>)`，reason 缺失时回退 `"terminated"`；旧记录（无 `partial` 键）渲染不变。
- 落盘形状（新增键以 ★ 标注）：

```json
"usage": {
  "collected": true,
  "partial": true,              ★
  "partial_reason": "timeout",  ★
  "totals": {"...": "..."},
  "by_role": {"parent": {}, "children": {}},
  "by_model": [],
  "children_count": 0,
  "cost_note": "estimated"
}
```

### 6.7 文档

- `CLAUDE.md` **与** `AGENTS.md` 的「Daemon / Subprocess Patterns」小节（两份文件各自维护、已漂移约 200 行，该小节两份都有——只改一份会让读另一份的 agent 继续手写 terminate→wait→kill）**同步**追加同一条：agent 子进程以 `start_new_session=True` 启动，终止一律走 `zima.execution.process_control.terminate_process`（POSIX killpg / Windows `taskkill /T`），不要再手写 terminate→wait→kill；存活探测一律用 `history._is_pid_alive`。
- `docs/superpowers/specs/2026-09-14-usage-ledger-design.md`（#213 设计文档）：§5.2 落盘形状追加 `partial` / `partial_reason` 两键说明；§5.3 展示形状追加一行 `（被 zima 终止）  Usage:  …  ·  partial (timeout)`。

## 7. 数据流与触发时序

```
execute()  （_current_process=None, _cancel_requested=False）
 └─ _run_command(timeout=N)
     ├─ Popen(start_new_session=True)            t0：deadline = monotonic()+N
     ├─ _pump_streams → 读者线程 readline → 队列 → 主线程 emit（实时写日志）
     │     ├─ 两条 EOF → wait(_remaining(deadline)) ──超时──┐
     │     └─ deadline 先到 ─────────────────────────────────┤ timed_out
     ├─ timed_out: terminate_process（组 SIGTERM → grace → 组 SIGKILL）
     │             drain_streams（收尾已入队输出）
     │             raise TimeoutExpired(output, stderr)
     └─ 正常：return (rc, stdout, stderr, pid)
 execute() except：status=TIMEOUT → 防御性 terminate_process（幂等）
 execute() finally：postExec → collect_usage(partial_reason=_partial_reason(status, _cancel_requested)) → rmtree
                     ▲ 此时直接子进程已 wait() 回收、组内已发 SIGKILL，账本 = 被终止时的完整快照
```

触发时序核对：`result.status` 在 `except` 块内赋值，先于 `finally` 执行；`_cancel_requested` 由 `cancel()` 在主线程信号处理器中置位，早于 `_run_command` 返回（子进程被杀 → EOF → 返回 rc=-15），`finally` 读取时必然可得；`deadline` 在 `Popen` 之后立即计算，不含 Popen 启动耗时。

## 8. 可测性拆分设计（实现阶段硬约束）

| 单元 | 类型 | 副作用 | 测试边界 |
|---|---|---|---|
| `process_control._posix_target(pid, tree)` | 纯函数（读 `os.getpgid/getpgrp`） | 无 | monkeypatch 两个 os 函数，断言 `("pgid", g)` / `("pid", p)` / 同组退化 |
| `process_control._group_gone(pgid)` / `_wait_group_gone(pgid, timeout)` | 前者纯探测，后者轮询 | `os.killpg(pgid, 0)` | monkeypatch `os.killpg`：抛 `ProcessLookupError` → gone；成功/`PermissionError` → alive；轮询用 `monkeypatch.setattr(time, "sleep", lambda s: None)` |
| `process_control._windows_taskkill(pid, force)` | 过程 | `subprocess.run` | monkeypatch `subprocess.run`，断言 argv（force 时含 `/F`） |
| `process_control.terminate_process(process, ...)` | 过程 | 信号 | `FakeProcess`（记录 `poll/terminate/kill/wait` 调用序列，可编程返回）+ monkeypatch `sys.platform`/`os.killpg`/`os.kill`/`subprocess.run`/`TERMINATE_GRACE_SECONDS`；不改真实进程；**POSIX-only 属性一律 `raising=False`，在 windows-latest 上同样通过** |
| `executor.PumpHandle` | 数据类 | 无 | 构造即可 |
| `executor._pump_streams(process, emit, deadline)` | 过程（线程） | 读管道 | 真实微型子进程（命令一律 `[sys.executable, "-c", ...]`，跨平台），deadline 余量 ≥ 5×；断言 `timed_out`、`(tag, line)` 顺序、`handle.readers` 两个、无死锁 |
| `executor.drain_streams(handle, emit, ...)` | 过程 | 读队列 | 用 `queue.Queue` 预填数据（含 None 哨兵）+ 假线程对象，断言全部 emit 且哨兵被跳过 |
| `executor._remaining(deadline)` | 纯函数 | 无 | `None → None`；过去时刻 → 0.0；未来 → 正数 |
| `executor._run_command` | 过程 | 真实 Popen + 信号 | 真实微型子进程（`python -c`），断言：抛/返回契约、存活断言用 `_is_pid_alive`、`exc.stdout` 内容 |
| `executor._partial_reason(status, cancelled)` | 纯函数 | 无 | 五个 `ExecutionStatus` × `cancelled∈{F,T}` 逐一断言 |
| `collect_usage(..., partial_reason=)` | 纯函数（读 tmp 目录） | 读文件 | `tmp_path` 构造 session 文件；断言键存在/缺失、失败形态不变 |
| `format_usage_line` | 纯函数 | 无 | 断言字符串后缀与旧记录兼容 |
| E2E `execute()` | 过程 | 真实 Popen + 文件系统 | `mockCommand` 挂假 pi（`tests/fixtures/hanging_agent.py`，待新增），断言 §1 成功判据四项 |

凡 monkeypatch POSIX-only 属性（`os.getpgid` / `os.getpgrp` / `os.killpg` / `signal.SIGKILL`）一律传 `raising=False`——这些名字在 Windows Python 上不存在，默认的 `raising=True` 会让 `test_process_control.py` 在 windows-latest 上整文件报 AttributeError；`raising=False` 让 POSIX 语义行以纯 mock 形式在双平台运行，真实信号的用例只在 A3/A6 且已 `skipif win32`。

假 pi（`tests/fixtures/hanging_agent.py`）契约：**纯 Python、跨平台**；接受 `--provider --model --thinking --session-dir --mode` 与任意额外参数；读尽 stdin；在 `--session-dir` 写一份 JSONL（一条 `assistant` message 带 `usage`，使 `collect_usage` 得 `collected: True`）；**首行 stdout 输出 `FAKE_AGENT_PID <pid>`**——测试从 `result.stdout` 首行解析 pid（D5 保证超时时保留已捕获输出），**不**依赖 temp 目录里的文件（目录在 `execute()` 的 finally 里已被删，跑完再读不可构造）；按环境变量 `ZIMA_FAKE_AGENT_MODE`（`stream` / `silent` / `stream-stubborn`）持续输出或静默 `time.sleep`；`stream-stubborn` 在 `sys.platform != "win32"` 时 `signal.signal(SIGTERM, SIG_IGN)`，用于验证强杀路径（POSIX-only）。模式由测试 `monkeypatch.setenv` 注入——`_resolve_env` 以 `dict(os.environ)` 起步（`executor.py` L944），自然传入子进程。

## 9. 验收矩阵

CI 事实（以 `.github/workflows/integration-test.yml` 为准；AGENTS.md 的「3.10/3.13 矩阵」描述滞后）：fast 套件 `os: [ubuntu-latest, windows-latest]`（L93）跑 `pytest tests/ -m "not slow"`（L109）；full 套件另含 `macos-latest`（L133）。因此下列 A2/A3/A6 的真实子进程测试会在 **Windows CI 上真实执行 Windows 分支**（含真 `taskkill /T`），A1 的 POSIX 语义行则靠 `raising=False` 的纯 mock 在 Windows 上同样运行——这是资产，不是障碍；每项都声明了 Windows 行为。

| ID | 功能点 | 验收方式 | 具体验证 | 通过标准 |
|---|---|---|---|---|
| A1 | `terminate_process`：三种返回值；POSIX 组/pid 退化与同组守卫；**直接子进程已退但组仍存活 → 仍发组信号并轮询等待**；Windows taskkill 序列（grace→force）；吞生命周期异常；`grace_seconds=None` 调用时解析常量 | 自动化验证（unit） | `uv run pytest tests/unit/test_process_control.py -q` | 全部通过；全部用 `FakeProcess` + monkeypatch（POSIX-only 属性 `raising=False`），不起真实进程；**在 ubuntu 与 windows-latest 上都通过** |
| A2 | `_pump_streams` deadline/EOF/顺序；`drain_streams` 收尾含哨兵跳过；串行读取死锁回归 | 自动化验证（unit，跨平台） | `uv run pytest tests/unit/test_executor_pump.py -q` | 两 EOF → `timed_out=False` 且行序正确；stream/silent 到点 `timed_out=True`；200KB stderr 无死锁且全量捕获；命令一律 `python -c` |
| A3 | `_run_command` 契约与"返回/抛出时树已死"不变量 | 自动化验证（unit） | `uv run pytest tests/unit/test_executor_run_command.py -q` | 场景 A/B/C 均抛 `TimeoutExpired` 且 ≤ timeout+grace+2s；`exc.stdout` 非空（A）；直接子进程 `_is_pid_alive` 为 False（全平台）；孙进程 `sleep` 一并消失（POSIX-only，`skipif win32`）；`timeout=0` 正常返回；Windows 分支在 windows-latest 上真实跑 `taskkill /T` |
| A4 | `execute()` 超时/取消路径 + `cancel()` 复用 helper + `_partial_reason` 传递 + None 守卫 | 自动化验证（unit） | `uv run pytest tests/unit/test_executor_timeout.py -q` | TIMEOUT：rc 124、stdout 保留、stderr 回退文案、helper 被调、`collect_usage` 收到 `partial_reason="timeout"`；KeyboardInterrupt 且 `_current_process` 非 None：helper 被调、rc 130、`partial_reason="cancelled"`；KeyboardInterrupt 且 `_current_process is None`：不抛、rc 130；`cancel()` 后 `_run_command` 返回 rc=-15：status FAILED 且 `partial_reason="cancelled"`；`cancel()` 无进程返回 False |
| A5 | 账本 `partial` 标记与渲染 | 自动化验证（unit） | `uv run pytest tests/unit/test_usage_collector.py -q` | `partial_reason="timeout"` → `partial True` + reason；默认 → `partial False` 且无 reason 键；四种失败形态无 `partial` 键；`format_usage_line` 含 `partial (timeout)`；无 `partial` 键的旧记录渲染不变 |
| A6 | 全链路：假 pi 挂起 → 超时 → 树死 + partial 账本 + 临时目录清理 | 自动化验证（integration，跨平台） | `uv run pytest tests/integration/test_issue244_timeout_kill.py -q` | **stream / silent**（全平台）：`status==TIMEOUT`、`rc==124`、`result.stdout` 首行 `FAKE_AGENT_PID <pid>` 经 `_is_pid_alive` 为 False（轮询 ≤ 2s）、`usage.partial` 为真且 reason 为 timeout、`temp_dir` 为 None 且路径不存在；**stream-stubborn**（POSIX-only，`skipif win32`）：monkeypatch `TERMINATE_GRACE_SECONDS=0.5`，总时延 ≤ timeout+2×grace+2s 且返回值路径经强杀（`terminate_process` 被 mock 为记录 `"killed"`） |
| A7 | 仓级门禁 | 自动化验证（static/build） | `uv run ruff check zima/ tests/ scripts/`；`uv run black --check zima/ tests/ scripts/ --line-length 100`；`uv run lint-imports`；`uv run pytest tests/ -m "not slow" --cov=zima --cov-fail-under=60` | 四条命令退出码 0（前三条逐字对应 workflow L62/L65/L68，第四条对应 L109；新模块 `process_control.py` 只依赖 stdlib 与同层，预期满足 `.importlinter` layers 契约） |
| A8 | 文档同步 | 自动化验证（static） | `rg -n 'terminate_process' CLAUDE.md AGENTS.md`；`rg -n 'partial' docs/superpowers/specs/2026-09-14-usage-ledger-design.md` | 前者在两份文件各命中 ≥ 1 行且位于 Daemon / Subprocess Patterns 小节；后者在 §5.2 与 §5.3 各命中 ≥ 1 行 |
| U1 | 真实 pi 在新 session 下行为正常 + 超时路径真实生效 | 用户实测 | 见 §10 | 五项观察全部满足 |
| U2 | 真实 pi 的进程树在 `zima pjob cancel` 下整树消失，且账本标 `cancelled` | 用户实测 | 见 §10 | 三项观察全部满足 |
| U3 | Windows `taskkill /T` 真实树杀的人工复核（可选） | 用户实测 | 见 §10；可执行时机：有 Windows 主机时 | 无残留；CI windows-latest 已由 A3/A6 真实覆盖，本项可标 `pending` |

## 10. 用户实测步骤

**部署前置（U1/U2 共用）**：在 worktree 内 `uv sync`；用 `uv run --project <WT> python -c "import zima; print(zima.__file__)"` 确认指向 `<WT>/zima/__init__.py`；所有命令用 `uv run --project <WT> zima ...`（`pjob run` 的 background_runner 用同一 venv 的 `sys.executable`，自然加载 WT 代码）。可执行时机：plan 实现完成、A1–A8 通过之后，push 之前。

**PJob 构造（U1/U2 共用）**：**新建最小 PJob `timeout-probe`，不带任何 preExec / postExec actions**（不要复制 `*-pi-cr-job`——它们带 `scan_pr` 与 `add_label`，前者找不到可审 PR 会让执行 SKIPPED、超时路径根本不触发，后者在 failure 条件下会给真实 PR 打标签）。agent 复用现有 pi CR job 引用的 pi agent code；workflow 新建，模板为一句话：让 pi 用 bash 工具执行 `sleep 600` 后回复 done。

- **U1 超时路径**：`timeout-probe` 的 `spec.execution.timeout: 90`；`uv run --project <WT> zima pjob run timeout-probe --dedup-off`；等待 ≥ 110s（正常路径 90 + 5 + 5，残员情形再 ≤ 10）。
  观察：(1) `zima pjob history timeout-probe --detail <id>` 显示 status `timeout`，usage 行含 `partial (timeout)`；(2) `~/.zima/history/pjobs/timeout-probe/<id>.json` 的 `status == "timeout"` 且 `usage.partial == true`、`usage.partial_reason == "timeout"`——若 pi 在 90s 内尚未持久化任何 assistant message，账本会是 `{"collected": false, "reason": "empty"}`（无 `partial` 键），这不是本 spec 的缺陷，要观察 partial 请把 timeout 提到 180s 重跑；(3) `pgrep -af pi` 与运行前快照对比无该次运行残留（Linux 实测，POSIX 路径）；(4) `~/.zima/temp/pjobs/timeout-probe-<id>/` 不存在；(5) `~/.zima/logs/background/timeout-probe-<id>.log` 有运行期间的实时输出（证明 D1 没有把输出缓冲到结束）。
- **U2 取消路径**：同一 PJob 把 `timeout` 改回 1800；`uv run --project <WT> zima pjob run timeout-probe --dedup-off`，启动后 15s 执行 `uv run --project <WT> zima pjob cancel timeout-probe`（`--dedup-off` 防第二次运行被 #181 去重拦截）。观察：(1) cancel 命令退出 0；(2) 30s 内 `pgrep -af pi` 无该次运行残留；(3) `zima pjob history timeout-probe --detail <id>` 的 usage 行含 `partial (cancelled)`（status 允许是 failed 或 cancelled——两种写入者存在既有竞态，不在本 spec 范围）。
- **U3 Windows 人工复核（可选）**：Windows 主机上用 `mockCommand` 指向 `tests/fixtures/hanging_agent.py` 的 PJob，`timeout: 2`，`zima pjob run`。观察：≤ 10s 内无该脚本的 `python.exe` 残留，state 文件 `status=timeout`。

## 11. 风险、CI 事实与保证边界

**CI 事实**：fast 套件在 `ubuntu-latest` 与 `windows-latest` 上运行（`integration-test.yml` L93/L109），full 套件另含 `macos-latest`（L133）；lint 作用域含 `scripts/` 且含 `uv run lint-imports`（L62/L65/L68）。A2/A3/A6 的真实子进程测试因此会在 Windows 上真实执行 `taskkill /T` 路径；POSIX-only 的用例（孙进程树杀、stream-stubborn）用 `pytest.mark.skipif(sys.platform == "win32")` 显式声明，不静默跳过。

| 风险 | 缓解 |
|---|---|
| `start_new_session=True` 使 agent 子进程失去控制终端；print 模式的 pi/claude/kimi 预期无感，但 CI 无法用真实 agent 验证 | U1 用真实 pi 验；stdin 仍为管道/继承 fd、stdout/stderr 仍为管道，`isatty` 结果不变 |
| `start_new_session=True` 同时使 agent **脱离终端信号**：SIGHUP / 前台组信号不再送达（前台运行时关闭终端会留下孤儿 agent）；Ctrl+C 经 KeyboardInterrupt → `terminate_process` 处理 | 已知边界；PR 描述写明；Ctrl+C 路径由 KeyboardInterrupt 分支覆盖（review minor #2） |
| Windows 超时按设计多花约 grace + 两次 `taskkill` 启动时间：`taskkill /T` 不带 `/F` 对控制台应用会被拒绝，每个超时约 +5 s | 已知边界；测试时延预算放宽到 `timeout + 4×grace + 6`；`_windows_taskkill` 自身 10 s 超时并吞掉其 `TimeoutExpired`（review minor #3） |
| 读者线程在子孙进程持有管道时被放弃，其 `readline` 持有的 fd 直到该子孙退出才释放 | daemon 线程不阻塞解释器退出；主流程不等它们 |
| grace 让超时延迟：正常路径 ≤ timeout + 2×grace；组内残员阶段（SIGTERM 后组未退、SIGKILL 后组未退、§6.5 防御性收尾）各可能再加 ≤ 2×grace | 与现有 `cancel()`/KeyboardInterrupt 分支一致，可接受；测试可 monkeypatch 常量 |
| 超时真正生效后，原本"永久 running"的挂死 CR 变成 `timeout`，并按 #202 计入 failure guard 冷却 | 这是 #202 的原设计意图；PR 描述写明行为变化 |
| 外部 cancel 路径的 status 仍为 FAILED（rc=-15） | 已知边界（非目标）；其账本由 `_cancel_requested` 标 `partial`/`cancelled`；status 语义如需统一另开 issue |
| 强杀（SIGKILL）下 pi 可能来不及刷盘最后一个 turn | 账本标 `partial` 正是为此；D6 的 grace 给 SIGTERM 路径刷盘机会 |

**保证边界**：
- `_run_command` 返回或抛出时，**直接子进程已被 `wait()` 回收**。
- 子孙进程：POSIX 下若进程组在 grace 后仍有成员，**已向其进程组发出 SIGKILL**；**不保证**它们在 `_run_command` 返回前全部消失（内核异步投递），A3/A6 的断言用轮询 ≤ 2s。
- Windows 下依赖 `taskkill /T` 的父子关系枚举：直接子进程仍存活时可杀整树；**直接子进程已退出而孙进程仍存活时无法枚举，孙进程可能残留**（与 `pjob cancel` 同级限制）。
- 本 spec 不保证 pi-subagents 派生的孙进程不自行 `setsid` 脱离进程组（当前无证据表明它会）。

## 12. 实现备注

（Plannotator 批注留位）
