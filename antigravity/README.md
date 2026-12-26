# Zima Blue Antigravity Skills

面向 **Google Antigravity** 的轻量 GitHub issue-driven 研发闭环配置说明。

本目录采用**零复制 + 精准筛选**方式复用仓库中跨宿主通用的核心技能，避免把 Pi 专属的重脚手架（`spec-cross-review`、`plannotator`、`superpowers`、`codemode`）带入 Antigravity 上下文。

## 技能组成（共 6 个）

以下 6 个技能覆盖 6 步研发闭环、无头 PR 批量代码审查与跨会话接力，其中 4 个直接复用 `pi/` 下的跨宿主单一事实源：

| 技能 | 来源目录 | 职责 |
| :--- | :--- | :--- |
| `github-issue-driven` | `antigravity/skills/github-issue-driven/` | Antigravity 原生 6 步轻量主流程（含 `references/spec-template.md`） |
| `github-code-review-batch` | `antigravity/skills/github-code-review-batch/` | 无头 / 调度式 GitHub PR 批量 CR（`agy-cr-meta`，经 `run_cr_script.py` 复用 `pi/` 共享脚本） |
| `issue-research` | `pi/issue-research/`（跨宿主复用） | 步 2：JFox KB + git + 过往 issue/PR 调研与留痕 |
| `zima-pr-monitor` | `pi/zima-pr-monitor/`（跨宿主复用） | 步 5（可选）：监听 Zima CR（支持 `pi-cr-meta` / `cc-cr-meta` / `agy-cr-meta`），Antigravity 下走后台 `run_command` 异步唤醒 |
| `session-finalize` | `pi/session-finalize/`（跨宿主复用） | 步 6：解析 Antigravity `transcript.jsonl` 回放旅程 + JFox 永久/会话笔记沉淀 |
| `session-relay` | `pi/session-relay/`（跨宿主复用） | 独立入口：默认纯只读输出 4 反引号一键复制接力 Prompt，支持按需落盘 `handoff.md`（不耦合 `session-finalize`） |

## 前置依赖

- `gh` CLI（已登录 GitHub）
- `jfox` CLI 及 JFox 技能包（需包含 `jfox-session-to-permanent` 与 `jfox-session-summary`，且已含 `zhuxixi/jfox#639` 的跨宿主解耦改动）
- Python 3.10+（运行 `session_journey.py` 与 `wait-cr.py`）

## 挂载方式（推荐：`~/.gemini/config/skills.json`）

在 `~/.gemini/config/skills.json` 中注册本仓库的 `antigravity/skills` 目录，并用 `include_only` 从 `pi/` 仅引入 4 个跨宿主技能（将 `<path-to-zima-blue-cli>` 与 `<path-to-jfox>` 替换为本机绝对路径）：

```json
{
  "entries": [
    {
      "path": "<path-to-jfox>/skills-recommend/pi"
    },
    {
      "path": "<path-to-zima-blue-cli>/antigravity/skills"
    },
    {
      "path": "<path-to-zima-blue-cli>/pi",
      "include_only": [
        "issue-research",
        "zima-pr-monitor",
        "session-finalize",
        "session-relay"
      ]
    }
  ]
}
```

### 为什么用 `include_only` 而不是整目录挂载 `pi/`？

1. **避免同名冲突**：`pi/` 下存在 Pi 专属版 `github-issue-driven` 与 `github-code-review-batch`，`include_only` 确保 Antigravity 只加载 `antigravity/skills/` 下的原生适配版本（整目录挂载 `antigravity/skills` 会自动发现两者）。
2. **避免上下文污染**：不加载仅适用于 Pi 的 `spec-cross-review` 与 Pi 版 `github-code-review-batch`。
3. **单一事实源与共存策略**：`issue-research`、`zima-pr-monitor`、`session-finalize`、`session-relay` 保持单一源码共用；`github-code-review-batch` 的 10 个确定性 Python 脚本以 `pi/github-code-review-batch/scripts/` 为单一事实源，Antigravity 侧通过 `scripts/run_cr_script.py` 转发并自动注入 `--meta-prefix agy-cr-meta --bot-marker "Generated with Antigravity"`，与 Pi 版（`pi-cr-meta`）和 Claude Code 版（`cc-cr-meta`）评论严格隔离、互不干扰。

## 与 Pi 版的核心差异

- **设计评审**：使用 Antigravity 原生 Artifact（`RequestFeedback: true`）替代 `plannotator` 扩展；通过 `references/spec-template.md` 统一不同模型的 Spec 可读性。
- **Spec 复核**：取消强制跨厂商多轮 `spec-cross-review`，默认直接交付人工审阅；仅高风险 / 跨模块契约改动时按需派发 1 次只读 `research` subagent 单轮核查。
- **实现阶段**：不强制依赖 `superpowers` 外部包，使用 `.worktrees/issue-<N>-<shortslug>` 隔离开发与原生 `update_steps` 推进。
- **PR 等待**：`zima-pr-monitor` 在 Antigravity 下通过后台 `run_command` + `NotificationTimeoutSeconds` 异步唤醒，不再前台阻塞。
- **会话收尾**：`session_journey.py` 自动识别 Antigravity 的 `transcript.jsonl`，`session-finalize` 原生调用 `ask_question` 并以 `--agent antigravity` 写入 JFox。
