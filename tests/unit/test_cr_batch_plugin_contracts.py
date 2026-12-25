"""Contract gate for the Claude Code plugin copy of `github-code-review-batch`.

Issue #221 synced the plugin skill under `plugins/pr-automation/skills/` from
the pi version. These tests lock the plugin-side external contracts:

  1. Trigger phrases — zima daemon invokes the skill by literal phrase.
  2. Status report 3-state `Status:` enum as documented in SKILL.md.
  3. `<zima-review>` XML trailer requirement — the zima executor postExec
     path parses it (claude-type agents exit 0 regardless of verdict).
  4. `cc-cr-meta` round-trip: metadata written by build_review_body must
     parse back via parse_metadata, with zero pi-side literal residue.
  5. `gh` CLI path — SKILL.md still prescribes it.

Scripts are exercised as subprocess black boxes — the same way the skill
invokes them — mirroring the pi-side contract test's pattern without sharing
code with it. Python adds the script's own directory to ``sys.path``, so the
``issue_policy`` sibling import resolves when run as a subprocess.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]  # tests/unit/<this> -> repo root
PLUGIN_ROOT = _REPO_ROOT / "plugins" / "pr-automation" / "skills" / "github-code-review-batch"
SCRIPTS = PLUGIN_ROOT / "scripts"

HEAD_SHA_A = "a" * 40


def _script(name: str) -> Path:
    return SCRIPTS / name


def _run(script: Path, stdin: str, *args: str) -> subprocess.CompletedProcess:
    """Run a plugin skill script, feeding `stdin`, returning the completed process."""
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_json(script: Path, obj, *args: str) -> str:
    return _run(script, json.dumps(obj), *args).stdout


# A minimal Round-1 payload with one open blocking issue. Fields follow the
# issue_policy normalization contract: severity high -> blocking true.
ROUND1_INPUT = {
    "round": 1,
    "pr_number": 123,
    "head_sha": HEAD_SHA_A,
    "previous_head_sha": None,
    "repo_owner": "owner",
    "repo_name": "repo",
    "timestamp": "2026-09-04T08:00:00Z",
    "issues": [
        {
            "id": "issue-1",
            "description": "Missing error handling for OAuth callback",
            "reason": "bug",
            "file": "src/auth.ts",
            "lines": "67-72",
            "status": "open",
            "first_round": 1,
            "severity": "high",
        }
    ],
}


class TestCcPluginContracts:
    """External-contract gate for the pr-automation plugin skill (issue #221)."""

    @pytest.fixture(scope="class")
    def skill_md(self) -> str:
        return (PLUGIN_ROOT / "SKILL.md").read_text(encoding="utf-8")

    # -- Contract 1: trigger phrases (literal external contract) --------------

    @pytest.mark.parametrize(
        "phrase", ["batch review pr", "review pr batch", "scheduled review pr"]
    )
    def test_trigger_phrase_present(self, skill_md, phrase):
        assert phrase in skill_md, f"trigger phrase {phrase!r} vanished from plugin SKILL.md"

    # -- Contract 2: status report 3-state enum -------------------------------

    @pytest.mark.parametrize("status", ["NEEDS_FIX", "PASS", "NO_NEW_COMMITS"])
    def test_status_enum_documented(self, skill_md, status):
        assert status in skill_md, f"Status enum value {status!r} missing from plugin SKILL.md"

    # -- Contract 3: <zima-review> XML trailer requirement --------------------

    def test_zima_review_trailer_documented(self, skill_md):
        assert "<zima-review>" in skill_md, (
            "plugin SKILL.md must document the <zima-review> XML trailer — "
            "the zima executor postExec path parses it for label transitions"
        )

    # -- Contract 5: gh CLI path -----------------------------------------------

    def test_skill_md_prescribes_gh_cli(self, skill_md):
        assert "gh pr" in skill_md, "plugin SKILL.md must still prescribe the gh CLI path"

    # -- Contract 4: cc-cr-meta round-trip -------------------------------------

    def test_build_emits_cc_markers_and_no_pi_residue(self):
        body = _run_json(_script("build_review_body.py"), ROUND1_INPUT)
        assert "<!-- cc-cr-meta" in body
        assert "Generated with Claude Code" in body
        # The sync task's core risk is leftover pi-side literals — none may
        # survive in emitted artifacts.
        assert "pi-cr-meta" not in body
        assert "pi-coding-agent" not in body

    def test_build_then_parse_round_trip(self):
        body = _run_json(_script("build_review_body.py"), ROUND1_INPUT)
        reviews = {"reviews": [{"body": body, "submittedAt": "2026-09-04T08:01:00Z"}]}
        parsed = json.loads(_run_json(_script("parse_metadata.py"), reviews))

        assert parsed.get("round") == 1
        assert parsed.get("pr_number") == 123
        assert parsed.get("head_sha") == HEAD_SHA_A
        assert parsed.get("total_issues") == 1
        assert parsed.get("new_count") == 1
        # One open high-severity finding normalizes to one blocking finding.
        assert parsed.get("blocking_open_count") == 1
        assert parsed.get("blocking_new_count") == 1
        assert parsed.get("advisory_open_count") == 0
        assert parsed.get("advisory_new_count") == 0
        issues = parsed.get("issues", [])
        assert isinstance(issues, list) and len(issues) == 1
        assert issues[0]["id"] == "issue-1"
        assert issues[0]["blocking"] is True

    def test_parse_ignores_pi_and_kimi_history(self):
        """Only Claude-Code-signed cc-cr-meta comments are consumed (#221 flip)."""
        pi_body = (
            f"<!-- pi-cr-meta\n{json.dumps({'round': 9, 'head_sha': HEAD_SHA_A})}\n-->\n"
            "🤖 Generated with pi-coding-agent\n"
        )
        kimi_body = "<!-- kimi-cr-meta\n{}\n-->\nGenerated with Kimi\n"
        cc_body = _run_json(_script("build_review_body.py"), ROUND1_INPUT)
        # Foreign comments are NEWEST on purpose: parse_metadata sorts candidates
        # latest-first, so a filter regression (accepting pi/kimi history) must
        # surface as round 9 — with older foreign timestamps the cc comment would
        # win on ordering alone and the test could not fail. Mirrors the pi-side
        # precedent in tests/unit/test_cr_batch_parse_metadata.py.
        reviews = {
            "reviews": [
                {"body": cc_body, "submittedAt": "2026-09-04T08:00:00Z"},
                {"body": kimi_body, "submittedAt": "2026-09-04T08:01:00Z"},
                {"body": pi_body, "submittedAt": "2026-09-04T08:02:00Z"},
            ]
        }
        parsed = json.loads(_run_json(_script("parse_metadata.py"), reviews))
        assert parsed.get("round") == 1
        assert parsed.get("pr_number") == 123

    def test_parse_empty_reviews_returns_empty_object(self):
        parsed = json.loads(_run_json(_script("parse_metadata.py"), {"reviews": []}))
        assert parsed == {}

    # -- run_tool_layer --files smoke (#174 changed-file scoping) -------------

    def test_run_tool_layer_files_smoke(self):
        """`--files` scoping (#174) must be accepted: exit 0 + JSON on stdout.

        The tool layer degrades gracefully (missing binaries contribute no
        issues), so the contract is exit code + parseable JSON — never the
        issue count. `pyproject.toml` always exists at the repo root.
        """
        payload = {"repo_root": str(_REPO_ROOT), "changed_files": ["pyproject.toml"]}
        proc = _run(_script("run_tool_layer.py"), json.dumps(payload), "--files", "pyproject.toml")
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, list)


class TestCcCheckerMergeDocs:
    """Issue #225: the cc plugin copy mirrors the pi two-phase merge.

    The plugin keeps its Agent-tool dispatch shape (no pi workflowScript or
    model tiering) but must carry the same single two-phase checker prompt.
    """

    LEGACY_TOKENS = (
        "启动两次",
        "claude-checker-1",
        "claude-checker-2",
        "CLAUDE.md checker ×2",
    )

    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        docs = {
            "skill": (PLUGIN_ROOT / "SKILL.md").read_text(encoding="utf-8"),
            "flow": (PLUGIN_ROOT / "references" / "flow.md").read_text(encoding="utf-8"),
            "delta": (PLUGIN_ROOT / "references" / "delta-review.md").read_text(encoding="utf-8"),
            "prompts": (PLUGIN_ROOT / "references" / "subagent-prompts.md").read_text(
                encoding="utf-8"
            ),
        }
        for md_path in sorted(PLUGIN_ROOT.rglob("*.md")):
            docs.setdefault(
                str(md_path.relative_to(PLUGIN_ROOT)),
                md_path.read_text(encoding="utf-8"),
            )
        return docs

    @staticmethod
    def _section(text: str, start: str, end: str) -> str:
        return text.split(start, 1)[1].split(end, 1)[0]

    def _cc_dispatch_section(self, flow_text: str) -> str:
        return self._section(flow_text, "派发结构：", "task 的 prompt 模板见")

    @staticmethod
    def _checker_section(prompts_text: str, name: str = "claude-compliance-checker") -> str:
        if name == "claude-compliance-checker":
            return prompts_text.split("## claude-compliance-checker", 1)[1].split(
                "## agents-compliance-checker", 1
            )[0]
        return prompts_text.split("## agents-compliance-checker", 1)[1].split("## bug-scanner", 1)[
            0
        ]

    # --- A3: four agents in the cc Agent-tool dispatch list ---

    def test_cc_step4_dispatch_has_four_agents(self, texts):
        section = self._cc_dispatch_section(texts["flow"])
        keys = re.findall(r"`(claude-checker|agents-checker|bug-scanner|logic-analyzer)`", section)
        assert keys == [
            "claude-checker",
            "agents-checker",
            "bug-scanner",
            "logic-analyzer",
        ], f"cc Step 4 dispatch list must name exactly these 4 agents: {keys}"
        for token in ("runs.all", "FAST_OVERRIDE", "PI_CR_FAST_MODEL"):
            assert token not in section, f"pi-only dispatch token {token!r} leaked into cc flow.md"

    def test_cc_round1_agent_count_docs_are_consistent(self, texts):
        assert "4 个并行审查 Agent" in texts["skill"]
        assert "4 个并行审查 Agent" in texts["flow"]
        assert "4 个并行审查 sub-agent" in texts["delta"]

    # --- A4: cc checker prompt carries the same two-phase contract ---

    def test_cc_checker_prompt_matches_two_phase_contract(self, texts):
        section = self._checker_section(texts["prompts"])
        for token in ("阶段 1", "阶段 2", "切换视角", "一个扁平 JSON 数组"):
            assert token in section, f"cc checker prompt missing {token!r}"

    # --- A6: no legacy dual-checker execution text in the plugin copy ---

    def test_cc_no_legacy_dual_checker_execution_text(self, texts):
        for name, text in texts.items():
            for token in self.LEGACY_TOKENS:
                assert (
                    token not in text
                ), f"legacy dual-checker token {token!r} remains in cc {name}"

    # --- Sync guard: pi and cc checker sections stay byte-identical ---

    def test_pi_and_cc_checker_prompt_sections_are_identical(self):
        pi_prompts = (
            _REPO_ROOT / "pi" / "github-code-review-batch" / "references" / "subagent-prompts.md"
        ).read_text(encoding="utf-8")
        cc_prompts = (PLUGIN_ROOT / "references" / "subagent-prompts.md").read_text(
            encoding="utf-8"
        )
        assert self._checker_section(pi_prompts) == self._checker_section(cc_prompts), (
            "pi and cc checker sections must be byte-identical "
            "(dispatch headers live outside the section)"
        )


class TestCcMergeStrategyMirror:
    """Issue #253: the plugin copy mirrors the pi merge-strategy contract.

    Scripts are copied verbatim (no harness literals inside, so the two copies
    stay byte-identical), while the docs keep cc wording — `cc-cr` temp paths
    and Agent-tool prose — except the checker prompt sections, which stay
    byte-identical to the pi copy (locked by
    ``TestCcCheckerMergeDocs::test_pi_and_cc_checker_prompt_sections_are_identical``).
    """

    CHECKER_NAMES = ("claude-compliance-checker", "agents-compliance-checker")
    PI_ROOT = _REPO_ROOT / "pi" / "github-code-review-batch"

    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        references = PLUGIN_ROOT / "references"
        return {
            "skill": (PLUGIN_ROOT / "SKILL.md").read_text(encoding="utf-8"),
            "flow": (references / "flow.md").read_text(encoding="utf-8"),
            "prompts": (references / "subagent-prompts.md").read_text(encoding="utf-8"),
            "edge": (references / "edge-cases.md").read_text(encoding="utf-8"),
        }

    @staticmethod
    def _section(text: str, start: str, end: str) -> str:
        assert start in text, f"missing section start {start!r}"
        return text.split(start, 1)[1].split(end, 1)[0]

    @staticmethod
    def _named_section(text: str, name: str) -> str:
        match = re.search(rf"^## {re.escape(name)}\b.*?(?=^## |\Z)", text, re.DOTALL | re.MULTILINE)
        assert match is not None, f"missing section for {name!r}"
        return match.group(0)

    def _probe_section(self, flow_text: str) -> str:
        return self._section(flow_text, "## Step 2.5", "## Step 3")

    # --- Script parity (verbatim copy, no harness literals) ---

    @pytest.mark.parametrize(
        "script_name", ("merge_strategy.py", "issue_policy.py", "compress_diff.py")
    )
    def test_shared_scripts_are_byte_identical(self, script_name):
        pi_script = self.PI_ROOT / "scripts" / script_name
        cc_script = _script(script_name)
        assert cc_script.is_file(), f"plugin copy must ship scripts/{script_name}"
        assert (
            cc_script.read_bytes() == pi_script.read_bytes()
        ), f"{script_name} is copied verbatim — no pi-cr/cc-cr literals inside"

    @staticmethod
    def _checker_section(prompts_text: str, name: str) -> str:
        if name == "claude-compliance-checker":
            return prompts_text.split("## claude-compliance-checker", 1)[1].split(
                "## agents-compliance-checker", 1
            )[0]
        return prompts_text.split("## agents-compliance-checker", 1)[1].split("## bug-scanner", 1)[
            0
        ]

    def test_cc_delta_rounds_carry_the_input_boundary(self):
        delta_doc = (PLUGIN_ROOT / "references" / "delta-review.md").read_text(encoding="utf-8")
        assert "输入边界（#253）" in delta_doc
        assert "元数据" in delta_doc

    def test_both_checker_sections_are_byte_identical(self):
        pi_prompts = (self.PI_ROOT / "references" / "subagent-prompts.md").read_text(
            encoding="utf-8"
        )
        cc_prompts = (PLUGIN_ROOT / "references" / "subagent-prompts.md").read_text(
            encoding="utf-8"
        )
        for name in ("claude-compliance-checker", "agents-compliance-checker"):
            assert self._checker_section(pi_prompts, name) == self._checker_section(
                cc_prompts, name
            ), f"{name} section drifted between pi and cc"

    # --- Step 2.5 probe section (cc temp path, same classification rules) ---

    def test_cc_flow_has_step_2_5_probe(self, texts):
        probe = self._probe_section(texts["flow"])
        assert "merge_strategy.py" in probe
        assert "--json-out /tmp/cc-cr-merge-strategy.json" in probe

    def test_cc_step_2_5_reads_message_first_line(self, texts):
        """Classification uses the merge commit message first line, never the
        truncated GraphQL headline field."""
        probe = self._probe_section(texts["flow"])
        assert re.search(r"mergeCommit\{\s*message\s*\}", probe)
        assert "messageHeadline" not in probe

    def test_cc_step_2_5_threshold_and_round_scope(self, texts):
        probe = self._probe_section(texts["flow"])
        assert "ceil(0.8" in probe
        assert "仅完整轮执行" in probe

    # --- Checker contract (both checkers, pi-identical wording) ---

    @pytest.mark.parametrize("name", CHECKER_NAMES)
    def test_cc_checker_sections_carry_merge_form_contract(self, texts, name):
        section = self._named_section(texts["prompts"], name)
        for token in ("输入边界", "不得自行", "severity=low", "blocking: true", "{pr_title}"):
            assert token in section, f"cc {name} section missing {token!r}"

    # --- Validator branch ---

    def test_cc_validator_section_branches_on_merge_strategy(self, texts):
        section = self._named_section(texts["prompts"], "issue-validator")
        assert "merge_strategy" in section

    # --- Edge-cases class 7 + SKILL.md wiring ---

    def test_cc_edge_cases_gains_seventh_false_positive_class(self, texts):
        section = self._section(texts["edge"], "## 常见误报类型", "### 有效 issue 示例")
        items = re.findall(r"^\d+\. .+$", section, re.MULTILINE)
        assert len(items) == 7, f"expected 7 false-positive classes: {items}"
        assert "合并策略" in items[-1]

    def test_cc_skill_overview_lists_step_2_5(self, texts):
        assert "| Step 2.5 |" in texts["skill"]
        assert "references/flow.md#step-2-5" in texts["skill"]

    def test_cc_convergence_policy_and_delta_gate_parity(self, texts):
        delta_doc = (PLUGIN_ROOT / "references" / "delta-review.md").read_text(encoding="utf-8")
        assert "runtime_files" in delta_doc
        assert "runtime_added_lines" in delta_doc
        assert "< 20" in delta_doc
        assert "PI_CR_FAST_MODEL" not in delta_doc
        assert "Round 3+" in texts["flow"]
        assert "Round 2+" in texts["flow"]

        payload = {
            "round": 3,
            "pr_number": 326,
            "head_sha": HEAD_SHA_A,
            "previous_head_sha": "b" * 40,
            "repo_owner": "owner",
            "repo_name": "repo",
            "timestamp": "2026-12-25T16:00:00Z",
            "issues": [
                {
                    "id": f"i-{i}",
                    "description": f"Round-3 medium {i}",
                    "reason": "logic",
                    "file": "src/a.py",
                    "lines": f"{i}-{i+1}",
                    "status": "open",
                    "first_round": 3,
                    "severity": "medium",
                }
                for i in range(1, 5)
            ],
        }
        out = _run_json(_script("build_review_body.py"), payload)
        assert "<!-- cc-cr-meta" in out
        assert "pi-cr-meta" not in out
        meta = json.loads(out.split("<!-- cc-cr-meta\n", 1)[1].split("\n-->", 1)[0])
        assert meta["blocking_open_count"] == 0
        assert meta["advisory_open_count"] == 4
        assert "1 more advisory finding(s) omitted from display" in out
