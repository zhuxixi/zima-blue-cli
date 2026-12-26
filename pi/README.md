# Zima Blue Pi Skills

zima-blue-cli 仓库的 pi 技能包：GitHub issue-driven 研发闭环（issue → 调研 → 设计 → 实现 → Zima 单 Bot CR → 合并）。

## 技能列表

| 技能 | 角色 | 对应流程步 |
| ------ | ------ | ----------- |
| `github-issue-driven` | 10 步闭环主流程 | 全部 |
| `issue-research` | 调研（JFox KB + git + 过往 issue/PR） | 步 3 |
| `zima-pr-monitor` | PR 监听（单 bot 收敛判定，按 `cc-cr-meta` / `pi-cr-meta` 前缀区分 + 合并） | 步 8-9 |
| `spec-cross-review` | 设计文档交叉复核（派发 spec-reviewer + 全自动循环，收敛后才交用户确认） | 步 4 |
| `github-code-review-batch` | 批量/调度式代码审查（CR 执行，多 Agent 并行 + issue 验证） | 步 8-9 |
| `session-finalize` | 会话收尾编排（旅程回放 → 置信度驱动主线判定 → jfox 沉淀 + 总结与事后审计） | 独立入口（任意长会话末尾触发，支持显式全手动逃生口） |
| `session-relay` | 独立会话接力（默认只读输出 4 反引号一键复制接力 Prompt，支持显式按需落盘 `handoff.md`，不耦合 `session-finalize`） | 独立入口（上下文见顶 / 切仓 / 跨宿主续做时触发） |

## 安装

本地路径（开发期，改仓库即时生效，同 jfox 模式）：

```json
// ~/.pi/agent/settings.json
{ "packages": ["/home/elling/git-repo/github/zima-blue-cli"] }
```

或 `pi install /home/elling/git-repo/github/zima-blue-cli`。

发布后可按 git tag 安装：`pi install git:github.com/zhuxixi/zima-blue-cli@vX.Y.Z`。

## 前置依赖

- `gh` CLI（已登录）
- `jfox` CLI（调研中枢，JFox 知识库）
- jfox pi 技能包（提供 `jfox-session-to-permanent` / `jfox-session-summary`）
- `question` 工具（pi 本地扩展；缺失时 `session-finalize` 的主线 gate 与 permanent 审阅降级为文本提问）
- superpowers pi package（提供 `brainstorming` / `systematic-debugging` / `writing-plans` / `subagent-driven-development` / `requesting-code-review` 技能）
- 部署前置：`subagents.agentOverrides.spec-reviewer.model` 设为与常用起草模型异构的模型
  （`pi/agents/spec-reviewer.md` 故意不带 model 字段；详见 `pi/spec-cross-review/SKILL.md` 部署前置节）
- `npm:@plannotator/pi-extension`（Pi ≥ 0.79.1；步 4 设计评审用）——Pi 宿主默认关闭 agent 工具，需在
  `~/.plannotator/config.json` 设 `"agentTool": true`（或环境变量 `PLANNOTATOR_AGENT_TOOL=1`）；缺失或
  非交互 session 时步 4 降级为纯文本确认

## 注意

- 若全局 `~/.agents/skills/`（或 `~/.pi/agent/skills/`）下还有同名旧技能，pi 会优先加载全局版、本包版本被遮蔽——迁移完成后应移除旧版，让本包成为唯一来源。
- worktree 路径约定为 `<repo>/.pi/worktrees/`（已加入本仓库 .gitignore；其他仓库需自行 ignore）。
- 留档目录默认 `~/.github-issue-driven/`（可用 `GITHUB_ISSUE_DRIVEN_HOME` 覆盖；迁移用 `scripts/migrate_issue_driven_home.py`）。
