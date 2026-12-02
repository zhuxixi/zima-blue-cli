"""Contract gate for the automated `spec-cross-review` skill (issue #254).

These tests lock the *external contracts* of the dispatched cross-review loop:

  1. Profile — `pi/agents/spec-reviewer.md` frontmatter (fresh context, no
     write/edit tools, no model field).
  2. Package registration — `pi.subagents.agents` exposes the agent dir.
  3. Task template + JSON outputSchema — placeholders plus machine-readable
     schema fields.
  4. Skill orchestration — required sections + pinned literals.
  5. Report template — round-report / state-index fields, new Mode enum,
     verbatim JSON appendix.
  6. Edge cases — every failure branch the spec names.
  7. Step-4 wiring — auto-entry documented, markers ordered, Drafted kept.
  8. Portability — no hardcoded model literals or machine-private config.
  9. README registry — skill row updated, profile mentioned.

They assert *documentation and machine-readable schema contracts*; real-session
behavior is covered by the U1/U2 pilots (issue #254 acceptance matrix).
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_DIR = _REPO_ROOT / "pi" / "spec-cross-review"
AGENTS_DIR = _REPO_ROOT / "pi" / "agents"
FLOW = _REPO_ROOT / "pi" / "github-issue-driven" / "SKILL.md"
README = _REPO_ROOT / "pi" / "README.md"
PACKAGE_JSON = _REPO_ROOT / "package.json"

PROFILE = AGENTS_DIR / "spec-reviewer.md"
DISPATCH = SKILL_DIR / "references" / "dispatch-contract.md"
SCHEMA = SKILL_DIR / "references" / "output-schema.json"

BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn")

REQUIRED_SECTIONS = (
    "## 触发与前置",
    "## Preflight 门禁",
    "## 撞车改选",
    "## 每轮编排",
    "## 写入归属",
    "## 发现分级",
    "## 收敛与轮次上限",
    "## 降级",
    "## 失败处理",
    "## 留痕纪律",
    "## 保证边界",
    "## 部署前置",
)

DEGRADE_PROMPT = "[spec-cross-review] 当前模型 <provider>/<model> 与起草/修订记录相同（记录：<provider>/<model>）。"
DEGRADE_PROMPT_2 = "请切到异构模型后重新触发；若确定用当前模型降级复核，请明确回复「降级复核」。"

PROGRESS_LINE = "[spec-cross-review] 第 <k> 轮完成：复核者 <effective-model> (fresh)，真缺口 <N>、细化 <M>，报告 <绝对路径>。"
CONVERGED_LINE = (
    "[spec-cross-review] 收敛：第 <k> 轮无真缺口。待用户确认设计后进入步 5（worktree）。"
)
AUTO_PICK_LINE = (
    "[spec-cross-review] 自动改选：<provider/id>；costSum=<costSum>；costInput=<costInput>；"
    "costOutput=<costOutput>；Allow source=<allowSource>。"
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _walk_schema(node: object) -> Iterator[dict]:
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_schema(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_schema(item)


class TestProfileContract:
    """A1: the spec-reviewer agent profile carries the contracted frontmatter."""

    @pytest.fixture(scope="class")
    def profile(self) -> str:
        return _read(PROFILE)

    def test_profile_file_exists(self) -> None:
        assert PROFILE.is_file()

    def test_frontmatter_fields(self, profile: str) -> None:
        assert profile.startswith("---\n")
        head = profile.split("---", 2)[1]
        assert "name: spec-reviewer" in head
        assert "description:" in head
        assert "defaultContext: fresh" in head
        assert "inheritProjectContext: true" in head
        assert "inheritSkills: false" in head
        assert "systemPromptMode: replace" in head
        assert "thinking: max" in head

    def test_no_model_field(self, profile: str) -> None:
        head = profile.split("---", 2)[1]
        assert "model:" not in head

    def test_tools_have_no_write_or_edit(self, profile: str) -> None:
        head = profile.split("---", 2)[1]
        tools_line = next(line for line in head.splitlines() if line.startswith("tools:"))
        tools = {item.strip() for item in tools_line.split(":", 1)[1].split(",")}
        assert "write" not in tools
        assert "edit" not in tools
        assert "bash" in tools  # sha256 对账与只读 git/gh 查询需要


class TestPackageRegistration:
    """A2: package.json exposes the agent directory to pi-subagents."""

    def test_pi_subagents_agents(self) -> None:
        pkg = json.loads(_read(PACKAGE_JSON))
        agents = pkg["pi"]["subagents"]["agents"]
        assert "./pi/agents" in agents


class TestOutputSchema:
    """A1/A2: the JSON schema is structurally valid and semantically stable."""

    @pytest.fixture(scope="class")
    def schema(self) -> dict:
        value = json.loads(_read(SCHEMA))
        assert isinstance(value, dict)
        return value

    def test_schema_file_is_json_object(self) -> None:
        assert SCHEMA.is_file()
        value = json.loads(_read(SCHEMA))
        assert isinstance(value, dict)

    def test_required_keys_reference_properties(self, schema: dict) -> None:
        for node in _walk_schema(schema):
            if "properties" in node:
                assert isinstance(node["properties"], dict)
            if "required" in node:
                assert isinstance(node["required"], list)
                assert all(isinstance(key, str) for key in node["required"])
                assert "properties" in node
                assert set(node["required"]) <= set(node["properties"])

    def test_all_enum_nodes_have_string_type(self, schema: dict) -> None:
        enum_nodes = [node for node in _walk_schema(schema) if "enum" in node]
        assert enum_nodes
        for node in enum_nodes:
            assert node["type"] == "string"

    def test_root_contract(self, schema: dict) -> None:
        assert schema["type"] == "object"
        assert set(schema["required"]) == {
            "round",
            "reviewedSha256",
            "lenses",
            "findings",
            "counts",
            "convergence",
        }
        assert set(schema["properties"]) == set(schema["required"])
        assert "mode" not in schema["properties"]

    def test_nested_contract(self, schema: dict) -> None:
        root = schema["properties"]
        lenses = root["lenses"]
        assert lenses["type"] == "array"
        assert lenses["minItems"] == 5
        assert lenses["maxItems"] == 5
        lens_item = lenses["items"]
        assert set(lens_item["required"]) == {"lens", "verdict", "findingIds"}
        lens_props = lens_item["properties"]
        assert lens_props["findingIds"]["type"] == "array"
        assert lens_props["findingIds"]["items"] == {"type": "string"}
        assert lens_props["lens"]["type"] == "string"
        assert lens_props["verdict"] == {"type": "string", "enum": ["核对通过", "有发现"]}

        finding = root["findings"]["items"]
        assert set(finding["required"]) == {
            "id",
            "level",
            "location",
            "why",
            "suggestion",
            "costIfSkipped",
        }
        assert finding["properties"]["level"] == {
            "type": "string",
            "enum": ["真缺口", "细化", "核对通过"],
        }
        assert set(root["counts"]["required"]) == {"gaps", "details", "passes"}
        assert set(root["convergence"]["required"]) == {"converged", "summary"}

    def test_lens_enum_matches_checklist(self, schema: dict) -> None:
        checklist = _read(SKILL_DIR / "references" / "checklist.md")
        headings = [line for line in checklist.splitlines() if line.startswith("## ")]
        lens = schema["properties"]["lenses"]["items"]["properties"]["lens"]
        assert lens["type"] == "string"
        assert len(lens["enum"]) == 5
        for value in lens["enum"]:
            assert any(value in heading for heading in headings), value


class TestDispatchContract:
    """A4: dispatch contract pins task template, variables and outputSchema."""

    @pytest.fixture(scope="class")
    def doc(self) -> str:
        return _read(DISPATCH)

    def test_file_exists(self) -> None:
        assert DISPATCH.is_file()

    @pytest.mark.parametrize(
        "placeholder",
        (
            "<REPO_ABS_PATH>",
            "<ROUND_K>",
            "<ISSUE_N>",
            "<SPEC_ABS_PATH>",
            "<EXPECTED_SHA256>",
            "<PREV_OPEN_FINDINGS>",
            "<CHECKLIST_CONTENT>",
        ),
    )
    def test_task_template_placeholders(self, doc: str, placeholder: str) -> None:
        assert placeholder in doc

    def test_checklist_single_source(self, doc: str) -> None:
        # 五视角清单的单一定义源是 references/checklist.md，由父读盘后注入。
        assert "references/checklist.md" in doc

    def test_output_schema_json_single_source(self, doc: str) -> None:
        assert "references/output-schema.json" in doc
        assert "options.outputSchema" in doc
        assert "const outputSchema" not in doc

    def test_output_schema_failure_fails_closed(self, doc: str) -> None:
        assert "不可解析" in doc
        assert "结构契约测试失败" in doc
        assert "不手写兜底" in doc
        assert "不静默重" in doc


class TestSkillStructure:
    """A5: the rewritten SKILL.md carries the orchestration contract."""

    @pytest.fixture(scope="class")
    def skill(self) -> str:
        return _read(SKILL_DIR / "SKILL.md")

    def test_skill_file_exists(self) -> None:
        assert (SKILL_DIR / "SKILL.md").is_file()

    def test_frontmatter(self, skill: str) -> None:
        assert skill.startswith("---\n")
        head = skill.split("---", 2)[1]
        assert "name: spec-cross-review" in head
        assert "description:" in head

    @pytest.mark.parametrize("section", REQUIRED_SECTIONS)
    def test_required_sections(self, skill: str, section: str) -> None:
        assert section in skill

    def test_deploy_prerequisite_requires_max_thinking(self, skill: str) -> None:
        """A3: the reviewer model must declare support for the `max` level."""
        section = skill.split("## 部署前置", 1)[1].split("## ", 1)[0]
        assert "必须支持 `max`" in section
        assert "thinkingLevelMap" in section

    def test_output_schema_json_dispatch(self, skill: str) -> None:
        assert "references/output-schema.json" in skill
        assert "options.outputSchema" in skill

    def test_output_schema_failure_fails_closed(self, skill: str) -> None:
        assert "不可解析" in skill
        assert "结构契约测试失败" in skill
        assert "不手写兜底" in skill
        assert "不静默重派" in skill

    def test_skill_pins_auto_pick_triggers(self, skill: str) -> None:
        assert "PI_SPEC_REVIEW_AUTO_PICK" in skill
        assert "Gate: auto" in skill

    def test_candidate_pick_section_contract(self, skill: str) -> None:
        section = skill.split("## 撞车改选", 1)[1].split("\n## ", 1)[0]
        assert "pick_reviewer_model.py" in section
        assert "getAvailableOfType" in section
        assert "Override file" in section
        assert "成本升序" in section

    def test_frontmatter_description_mentions_collision(self, skill: str) -> None:
        head = skill.split("---", 2)[1]
        assert "撞车" in head or "候选确认" in head

    def test_skill_pins_b_tier_cost_line(self, skill: str) -> None:
        """B 档自动改选披露行逐字钉死：模型 + 三项成本 + allow 来源（#284 终局复核）。"""
        assert AUTO_PICK_LINE in skill

    def test_skill_pins_candidate_picked_modes(self, skill: str) -> None:
        """改选后的两个 Mode 值也必须出现在 SKILL.md，不只模板（#284 终局复核）。"""
        assert "`cross-model (candidate-picked, user-confirmed)`" in skill
        assert "`cross-model (candidate-picked, auto)`" in skill

    def test_guarantee_boundary_cost_disclosure_by_path(self, skill: str) -> None:
        """保证边界第 5 条按路径披露成本；旧的 preflight 一次性告知表述已删（#284 终局复核）。"""
        section = skill.split("## 保证边界", 1)[1].split("\n## ", 1)[0]
        for fragment in (
            "异构快路径不改选、不输出候选成本行",
            "候选表内披露单价",
            "自动改选披露行内载明 `costSum` 与单价",
            "每轮进度行保持不变",
        ):
            assert fragment in section, fragment
        assert "成本在 preflight 行一次性告知" not in section
        assert "不设中途停点" not in section


class TestPinnedLiterals:
    """A5 (continued): progress lines, degrade prompt and preflight markers."""

    @pytest.fixture(scope="class")
    def skill(self) -> str:
        return _read(SKILL_DIR / "SKILL.md")

    def test_progress_line_pinned(self, skill: str) -> None:
        assert PROGRESS_LINE in skill

    def test_converged_line_pinned(self, skill: str) -> None:
        assert CONVERGED_LINE in skill

    def test_degrade_prompt_pinned(self, skill: str) -> None:
        assert DEGRADE_PROMPT in skill
        assert DEGRADE_PROMPT_2 in skill

    def test_convergence_cap_is_four(self, skill: str) -> None:
        assert "默认上限 4 轮" in skill

    def test_preflight_markers(self, skill: str) -> None:
        assert "spec-reviewer" in skill
        assert "fail-closed" in skill
        assert "agentOverrides" in skill


class TestReportTemplate:
    """A6: the round-report / state-index template carries every field."""

    @pytest.fixture(scope="class")
    def template(self) -> str:
        return _read(SKILL_DIR / "references" / "report-template.md")

    def test_template_file_exists(self) -> None:
        assert (SKILL_DIR / "references" / "report-template.md").is_file()

    @pytest.mark.parametrize(
        "field",
        (
            "Round k",
            "Reviewer: spec-reviewer",
            "Drafter:",
            "Reviewed spec sha256:",
            "Mode:",
            "真缺口",
            "细化",
            "核对通过",
            "## 修订摘要",
            "当前状态",
            "Open findings",
            "已拒绝裁定",
            "Dispatched model:",
            "Pick:",
            "Pick cost:",
            "Allow source:",
        ),
    )
    def test_template_fields(self, template: str, field: str) -> None:
        assert field in template, field

    def test_template_pins_hash_command(self, template: str) -> None:
        assert "sha256sum" in template
        assert "不写回被计算的文件自身" in template

    def test_template_pins_mode_enum(self, template: str) -> None:
        assert "`cross-model (preflight verified)`" in template
        assert "`cross-model (post-hoc same-physical)`" in template
        assert "`degraded (same-model, user-confirmed)`" in template
        assert "`cross-model (candidate-picked, user-confirmed)`" in template
        assert "`cross-model (candidate-picked, auto)`" in template

    def test_template_pins_pick_cost_markers(self, template: str) -> None:
        """`Pick cost:` 载明三项成本与 (unknown)/(n/a) 口径，紧邻 `Pick:`（#284 终局复核）。"""
        assert "costSum=<costSum>" in template
        assert "costInput=<costInput>" in template
        assert "costOutput=<costOutput>" in template
        assert "`(unknown)`" in template
        assert "`(n/a)`" in template
        pick_at = template.index("- Pick:")
        cost_at = template.index("- Pick cost:")
        allow_at = template.index("- Allow source:")
        assert pick_at < cost_at < allow_at

    def test_template_has_verbatim_json_appendix(self, template: str) -> None:
        assert "verbatim" in template

    def test_template_pins_progress_lines(self, template: str) -> None:
        assert PROGRESS_LINE in template
        assert CONVERGED_LINE in template


class TestEdgeCaseCoverage:
    """A7: every failure branch the spec names must be documented."""

    def test_checklist_file_exists(self) -> None:
        assert (SKILL_DIR / "references" / "checklist.md").is_file()

    def test_edge_cases_file_exists(self) -> None:
        assert (SKILL_DIR / "references" / "edge-cases.md").is_file()

    @pytest.fixture(scope="class")
    def edge(self) -> str:
        return _read(SKILL_DIR / "references" / "edge-cases.md")

    @pytest.mark.parametrize(
        "marker",
        (
            "fail-closed",
            "未注册",
            "modelScope",
            "超时",
            "schema",
            "不手写兜底",
            "不可解析",
            "结构契约测试失败",
            "重建",
            "hash 不匹配",
            "Drafted:",
            "降级复核",
            "轮次上限",
            "复核零发现",
            "已收敛",
            "(unresolved)",
            "scoped",
            "Override file",
            "候选为空",
            "不自动换下一个候选重试",
            "scoped-pattern-unsupported",
        ),
    )
    def test_edge_case_documented(self, edge: str, marker: str) -> None:
        assert marker in edge, marker


class TestDispatchModelContract:
    """A8: the picked model is pinned per run and never re-picked mid-loop."""

    @pytest.fixture(scope="class")
    def doc(self) -> str:
        return _read(DISPATCH)

    def test_dispatch_model_placeholder(self, doc: str) -> None:
        assert "<DISPATCH_MODEL>" in doc

    def test_no_repick_between_rounds(self, doc: str) -> None:
        assert "不得轮间重挑" in doc


class TestFlowStep4:
    """A8: step 4 gates on the automated cross-review before the ⏸ pause."""

    @pytest.fixture(scope="class")
    def flow(self) -> str:
        return _read(FLOW)

    def test_required_sub_skill_marker(self, flow: str) -> None:
        assert "REQUIRED SUB-SKILL: Use spec-cross-review" in flow

    def test_marker_precedes_pause_sentence(self, flow: str) -> None:
        before = flow.index("REQUIRED SUB-SKILL: Use spec-cross-review")
        after = flow.index("收敛后才 ⏸ 暂停等待用户确认设计")
        assert before < after

    def test_drafted_header_requirement(self, flow: str) -> None:
        assert "Drafted:" in flow
        assert "Revised:" in flow

    def test_auto_entry_documented(self, flow: str) -> None:
        assert "自动进入" in flow


class TestNoHardcodedModels:
    """A3: skill docs and the agent profile must not name concrete models.

    Portable by design: a literal blacklist, no shape regex, and no
    machine-private config reference (same style as #250 R2-D3).
    """

    def _docs(self) -> list[tuple[str, str]]:
        docs: list[tuple[str, str]] = [("github-issue-driven/SKILL.md", _read(FLOW))]
        for path in sorted(SKILL_DIR.rglob("*.md")):
            docs.append((str(path.relative_to(_REPO_ROOT)), _read(path)))
        for path in sorted(AGENTS_DIR.rglob("*.md")):
            docs.append((str(path.relative_to(_REPO_ROOT)), _read(path)))
        return docs

    @pytest.mark.parametrize("literal", BANNED_LITERALS)
    def test_no_hardcoded_banned_literal(self, literal: str) -> None:
        for name, text in self._docs():
            assert literal not in text, f"{literal!r} found in {name}"

    def test_no_hardcoded_machine_private_config_reference(self) -> None:
        for name, text in self._docs():
            assert "~/.pi/" not in text, name


class TestReadmeTable:
    """A9: the pi package README registers the skill and mentions the profile."""

    @pytest.fixture(scope="class")
    def readme(self) -> str:
        return _read(README)

    @pytest.mark.parametrize("skill", ("spec-cross-review", "github-code-review-batch"))
    def test_skill_row_present(self, readme: str, skill: str) -> None:
        rows = [line for line in readme.splitlines() if line.startswith("|") and skill in line]
        assert rows, f"no table row for {skill}"
        cells = [cell.strip() for cell in rows[0].strip("|").split("|")]
        assert len(cells) >= 3
        assert all(cells[1:3]), f"empty role/step cell for {skill}"

    def test_spec_reviewer_profile_mentioned(self, readme: str) -> None:
        assert "spec-reviewer" in readme
