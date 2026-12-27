"""Contract gate for the `session-finalize` skill (issue #279).

Locks the documentation contracts: frontmatter, four-phase orchestration,
ordering of the two jfox skills, idempotency, failure branches, degradation
prompts, and registry entries. Runtime behaviour is covered by U1–U5.
"""

from __future__ import annotations

from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL = _REPO_ROOT / "pi" / "session-finalize" / "SKILL.md"
SCRIPT = _REPO_ROOT / "pi" / "session-finalize" / "scripts" / "session_journey.py"
README = _REPO_ROOT / "pi" / "README.md"
CHANGELOG = _REPO_ROOT / "CHANGELOG.md"

BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn", "/home/elling")

REQUIRED_SECTIONS = (
    "## 何时使用",
    "## 前置检查（第 0 段）",
    "## 第 1 段：会话旅程（Session Travel）",
    "## 第 2 段：主线判定",
    "## 第 3 段：执行沉淀",
    "## 第 4 段：收尾展示",
    "## 幂等与重复触发",
    "## 失败与降级",
)


def _text(path: Path) -> str:
    assert path.is_file(), f"missing contract document: {path}"
    return path.read_text(encoding="utf-8")


def test_frontmatter_declares_name_and_description():
    text = _text(SKILL)
    assert text.startswith("---\n")
    head = text.split("---\n", 2)[1]
    assert "name: session-finalize" in head
    assert "description:" in head
    assert "finalize" in head and "会话收尾" in head


def test_required_sections_present():
    text = _text(SKILL)
    for section in REQUIRED_SECTIONS:
        assert section in text, f"missing section: {section}"


def test_jfox_skills_are_named_in_order():
    text = _text(SKILL)
    permanent = text.find("jfox-session-to-permanent")
    summary = text.find("jfox-session-summary")
    assert permanent != -1 and summary != -1
    permanent_section = text.find("### 3.2 permanent")
    summary_section = text.find("### 3.3 summary")
    assert permanent_section != -1 and summary_section != -1
    assert permanent_section < summary_section


def test_state_and_degradation_tokens():
    text = _text(SKILL)
    for token in (
        "PI_SESSION_FILE",
        "session_file",
        "--include-archived",
        "--session-path",
        "question",
        "--limit 200",
    ):
        assert token in text
    assert "旅程回放降级：未找到会话文件" in text


def test_failure_branches_are_documented():
    text = _text(SKILL)
    assert "permanent 任一写入失败" in text and "不写 summary" in text
    assert "全部跳过" in text and "不等于失败" in text
    assert "不重试" in text and "不静默" in text


def test_no_hardcoded_models_or_machine_paths():
    text = _text(SKILL)
    for banned in BANNED_LITERALS:
        assert banned not in text


def test_readme_and_changelog_register_the_skill():
    assert "`session-finalize`" in _text(README)
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    assert "session-finalize" in unreleased


def test_script_exists():
    assert SCRIPT.is_file()


def test_journey_template_reads_script_duration_fields():
    text = _text(SKILL)
    section = text.split("## 第 1 段：会话旅程（Session Travel）", 1)[1].split(
        "## 第 2 段：主线判定", 1
    )[0]
    assert "跨 <时长>" not in section
    assert "<duration_human>" in section
    assert "<active_human>" in section
    assert "<first_ts_display>" in section
    assert "<last_ts_display>" in section
    assert "自行相减" in section and "不要" in section
    assert "--idle-threshold" in section
    assert "--tz" in section


def test_changelog_registers_issue_282_fix():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    fixes = unreleased.split("### Fixes", 1)[1]
    assert "#282" in fixes
    assert "session-finalize" in fixes


def test_journey_template_requires_readable_ref_topics():
    text = _text(SKILL)
    section = text.split("## 第 1 段：会话旅程（Session Travel）", 1)[1].split(
        "## 第 2 段：主线判定", 1
    )[0]
    assert "stages[i].refs" in section
    assert "裸编号" in section
    assert "不得编造" in section
    assert "标题未取到" in section
    assert "### 阶段 1 — <一句话诉求>（<话题：引用编号 + 要解决的问题>）" in section


def test_changelog_registers_issue_295_fix():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    fixes = unreleased.split("### Fixes", 1)[1]
    assert "#295" in fixes
    assert "session-finalize" in fixes


def test_confidence_driven_mode_and_manual_escape_hatch():
    text = _text(SKILL)
    frontmatter = text.split("---\n", 2)[1]
    assert "置信度驱动" in frontmatter
    stage0 = text.split("## 前置检查（第 0 段）", 1)[1].split(
        "## 第 1 段：会话旅程（Session Travel）", 1
    )[0]
    assert "默认模式（置信度驱动自动收尾）" in stage0
    assert "显式全手动模式" in stage0
    assert "手动收尾" in stage0 and "逐条审阅" in stage0


def test_stage2_auto_proceeds_on_high_confidence_and_pauses_on_low():
    text = _text(SKILL)
    stage2 = text.split("## 第 2 段：主线判定", 1)[1].split("## 第 3 段：执行沉淀", 1)[0]
    assert "高置信度已结束" in stage2
    assert "不弹窗" in stage2
    assert "git status --short" in stage2
    assert "fail-closed" in stage2
    assert "显式全手动模式" in stage2


def test_stage31_auto_updates_active_session_and_prompts_on_archived():
    text = _text(SKILL)
    stage31 = text.split("### 3.1 幂等检查", 1)[1].split("### 3.2 permanent", 1)[0]
    assert "高置信度自动更新" in stage31
    assert "jfox edit <existing_id> --content-file" in stage31
    assert "不传 `--tag`" in stage31
    assert "已归档" in stage31 and "绝不静默覆写" in stage31
    assert "200 条上限" in stage31


def test_stage32_links_downstream_default_auto_gate():
    text = _text(SKILL)
    stage32 = text.split("### 3.2 permanent", 1)[1].split("### 3.3 summary", 1)[0]
    assert "默认开启的高确信度自动放行" in stage32
    assert "跨批连续推进" in stage32
    assert "逐条审阅" in stage32


def test_stage4_audit_panel_and_reversible_rollback_guidance():
    text = _text(SKILL)
    stage4 = text.split("## 第 4 段：收尾展示", 1)[1].split("## 幂等与重复触发", 1)[0]
    assert "事后审计面板" in stage4
    assert "| 类型 | 动作 | 标题 | ID | 目标库 | 方式 | 依据摘要 |" in stage4
    assert "jfox archive <ID> --kb <target_kb>" in stage4
    assert "jfox unarchive <ID> --kb <target_kb>" in stage4
    assert "jfox moc remove-member <MOC_ID> <ID> --kb <target_kb>" in stage4
    assert "jfox delete <ID> --kb <target_kb> --force" in stage4


def test_changelog_registers_issue_343_feature():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    features = unreleased.split("### Features", 1)[1].split("### ", 1)[0]
    assert "#343" in features
    assert "session-finalize" in features


def test_stage2_explicitly_handles_non_user_auto_invocation():
    text = _text(SKILL)
    stage2 = text.split("## 第 2 段：主线判定", 1)[1].split("## 第 3 段：执行沉淀", 1)[0]
    low_row = next(line for line in stage2.splitlines() if "低置信度" in line and "|" in line)
    assert "非用户主动触发" in low_row
    assert "上游技能自动调用" in low_row
    assert "fail-closed 暂停" in low_row


def test_stage31_title_unique_hit_without_session_file_prompts():
    text = _text(SKILL)
    stage31 = text.split("### 3.1 幂等检查", 1)[1].split("### 3.2 permanent", 1)[0]
    title_row = next(
        line for line in stage31.splitlines() if 'jfox search "Session: <topic>"' in line
    )
    assert "无 `session_file`" in title_row
    assert "仅凭标题唯一命中老笔记" in title_row
    assert "仍属低置信度" in title_row
    assert "绝不静默覆写" in title_row
    assert "弹窗三选一" in title_row
    assert "命中多条" in stage31


def test_stage31_window_coverage_prevents_mature_kb_false_positive():
    text = _text(SKILL)
    stage31 = text.split("### 3.1 幂等检查", 1)[1].split("### 3.2 permanent", 1)[0]
    for token in (
        "窗口覆盖判定",
        "按 `created` 降序",
        "统一至本地时区",
        "meta.first_ts_display",
        "严格早于",
        "晚于或等于",
        "窗口完整覆盖",
        "扫描窗口未覆盖本会话起点",
        "fail-closed",
    ):
        assert token in stage31, f"missing window-coverage token in 3.1: {token}"

    idempotency = text.split("## 幂等与重复触发", 1)[1].split("## 失败与降级", 1)[0]
    assert "窗口完整覆盖本会话起点" in idempotency
    assert "严格早于本会话本地起始时间" in idempotency


def test_changelog_registers_issue_346_fix():
    unreleased = _text(CHANGELOG).split("## [Unreleased]", 1)[1].split("## [", 1)[0]
    fixes = unreleased.split("### Fixes", 1)[1]
    assert "#346" in fixes
    assert "session-finalize" in fixes
