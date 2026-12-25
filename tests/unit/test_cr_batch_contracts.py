"""Contract gate for the `github-code-review-batch` skill (pr-automation plugin).

These tests are the shared safety net for all changes to the skill. They assert
the *external contracts* that must never break, regardless of which issue is
being implemented:

  1. Trigger phrases — zima daemon invokes the skill by literal phrase.
  2. Status report block + 3-state `Status:` enum — zima daemon greps it.
  3. `<!-- pi-cr-meta -->` metadata marker + documented top-level schema keys.
  4. Round-trip: metadata written by build_review_body must parse back.
  5. Portability: scripts are Python-stdlib only (no MCP / no third-party deps),
     and SKILL.md still instructs the `gh` CLI path.
  6. Backward-compat / robustness: old/minimal schemas must not crash.

The skill scripts live under pi/ (not the `zima` package) and are plain
stdin/stdout CLIs, so we exercise them as subprocess black boxes — the same way
the skill itself invokes them. Run from anywhere; paths resolve from this file.

Every test here MUST stay green before AND after each of the 8 optimization
issues (#119–#126). New behavior (e.g. severity in #119) adds assertions, it
does not weaken these.
"""

from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Path helpers
# ---------------------------------------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[2]  # tests/unit/<this> -> repo root
SKILL_DIR = _REPO_ROOT / "pi" / "github-code-review-batch"
SCRIPTS = SKILL_DIR / "scripts"

HEAD_SHA_A = "a" * 40
HEAD_SHA_B = "b" * 40


def _script(name: str) -> Path:
    return SCRIPTS / name


def _run(script: Path, stdin: str, *args: str) -> subprocess.CompletedProcess:
    """Run a skill script, feeding `stdin`, returning the completed process."""
    return subprocess.run(
        [sys.executable, str(script), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_json(script: Path, obj: dict, *args: str) -> str:
    return _run(script, json.dumps(obj), *args).stdout


def _load_build_review_body():
    """Load the standalone script so mutation contracts can call it in-process."""
    script_dir = str(SCRIPTS)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    spec = importlib.util.spec_from_file_location(
        "cr_batch_build_review_body", _script("build_review_body.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ---------------------------------------------------------------------------
# Fixtures: representative inputs
# ---------------------------------------------------------------------------

ROUND1_INPUT = {
    "round": 1,
    "pr_number": 123,
    "head_sha": HEAD_SHA_A,
    "previous_head_sha": None,
    "repo_owner": "owner",
    "repo_name": "repo",
    "timestamp": "2026-06-17T10:00:00Z",
    "issues": [
        {
            "id": "issue-1",
            "description": "Missing error handling for OAuth callback",
            "reason": "bug",
            "file": "src/auth.ts",
            "lines": "67-72",
            "status": "open",
            "first_round": 1,
        }
    ],
}

ROUND2_INPUT = {
    "round": 2,
    "pr_number": 123,
    "head_sha": HEAD_SHA_B,
    "previous_head_sha": HEAD_SHA_A,
    "repo_owner": "owner",
    "repo_name": "repo",
    "timestamp": "2026-06-17T10:30:00Z",
    "issues": [
        {
            "id": "issue-3",
            "description": "Memory leak: OAuth state not cleaned up",
            "reason": "bug",
            "file": "src/auth.ts",
            "lines": "88-95",
            "status": "open",
            "first_round": 1,
        }
    ],
    "resolved_issues": [{"description": "Missing error handling"}],
    "acknowledged_issues": [],
    "unresolved_issues": [
        {
            "id": "issue-3",
            "description": "Memory leak: OAuth state not cleaned up",
            "reason": "bug",
            "file": "src/auth.ts",
            "lines": "88-95",
        }
    ],
    "new_issues": [],
    "prev_round_count": 3,
}


def _status_input(status: str) -> dict:
    return {
        "pr_number": 123,
        "round": 2,
        "head_sha": HEAD_SHA_B,
        "previous_head_sha": HEAD_SHA_A,
        "open_count": 1,
        "new_count": 0,
        "unresolved_count": 1,
        "resolved_count": 1,
        "acknowledged_count": 0,
        "status": status,
    }


def _status_input_sev(status: str, critical_count: int = 0, open_count: int = 1) -> dict:
    """Status-report input carrying the #119 critical_count field."""
    base = _status_input(status)
    base["open_count"] = open_count
    base["critical_count"] = critical_count
    return base


# Round-1 input with mixed severities, ordered low -> critical -> medium on
# purpose so the sort-under-test is observable.
SEV_ROUND1_INPUT = {
    "round": 1,
    "pr_number": 55,
    "head_sha": HEAD_SHA_A,
    "previous_head_sha": None,
    "repo_owner": "owner",
    "repo_name": "repo",
    "timestamp": "2026-06-18T10:00:00Z",
    "issues": [
        {
            "id": "issue-1",
            "description": "Low-severity naming nit",
            "reason": "CLAUDE.md",
            "file": "src/a.py",
            "lines": "1-2",
            "status": "open",
            "first_round": 1,
            "severity": "low",
        },
        {
            "id": "issue-2",
            "description": "Critical null-deref crash",
            "reason": "bug",
            "file": "src/b.py",
            "lines": "3-4",
            "status": "open",
            "first_round": 1,
            "severity": "critical",
        },
        {
            "id": "issue-3",
            "description": "Medium edge case",
            "reason": "logic",
            "file": "src/c.py",
            "lines": "5-6",
            "status": "open",
            "first_round": 1,
            "severity": "medium",
        },
    ],
}


# ---------------------------------------------------------------------------
# Contract 1: trigger phrases (literal external contract with zima daemon)
# ---------------------------------------------------------------------------


class TestTriggerPhrases:
    """zima daemon calls the skill by these literal phrases — do not change them."""

    @pytest.fixture(scope="class")
    def skill_md(self) -> str:
        return (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "phrase", ["batch review pr", "review pr batch", "scheduled review pr"]
    )
    def test_phrase_present(self, skill_md, phrase):
        assert phrase in skill_md, f"trigger phrase {phrase!r} vanished from SKILL.md"


# ---------------------------------------------------------------------------
# Documentation contract: blocking-aware workflow and convergence terminology
# ---------------------------------------------------------------------------


class TestBlockingPolicyDocumentation:
    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        return {
            "flow": (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8"),
            "monitor": (_REPO_ROOT / "pi" / "zima-pr-monitor" / "SKILL.md").read_text(
                encoding="utf-8"
            ),
            "examples": (SKILL_DIR / "references" / "output-examples.md").read_text(
                encoding="utf-8"
            ),
        }

    def test_flow_documents_blocking_normalization_and_counts(self, texts):
        assert "blocking=false" in texts["flow"]
        assert "blocking_open_count" in texts["flow"]
        assert "status: open" in texts["flow"]

    def test_monitor_documents_blocking_convergence_count(self, texts):
        assert "blocking_new_count" in texts["monitor"]

    def test_examples_label_advisory_findings(self, texts):
        assert "Advisory / non-blocking findings" in texts["examples"]

    def test_flow_step8_uses_blocking_aware_templates(self, texts):
        step8 = texts["flow"].split("## Step 8:", 1)[1].split("## Step 9:", 1)[0]
        assert "Found N blocking issues:" in step8
        assert "No blocking issues found." in step8
        assert "Found N issues:" not in step8
        assert "No issues found." not in step8

    def test_low_only_example_retains_monitor_safety_gates(self, texts):
        low_only = (
            texts["examples"]
            .split("## Round-1：仅 advisory findings", 1)[1]
            .split("## Round-1：无问题", 1)[0]
        )
        assert "multi-flow" in low_only
        assert "in-flight" in low_only
        assert "CI" in low_only


class TestModelDispatchDocs:
    """Issue #207: dispatch guidance must not hardcode models or cite
    enabledModels as the subagent dispatch authority.

    The Step 4 runs.all example omits ``model``; explicit per-role tiering is
    documented as a parent-Pi responsibility requiring a full provider/id that
    passes both the registry and the effective subagents.modelScope.
    """

    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        # A5 directory-wide contract: load every *.md under the skill dir so the
        # no-hardcoded-model guard covers SKILL.md and all references/*.md files.
        docs = {
            "flow": (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8"),
            "prompts": (SKILL_DIR / "references" / "subagent-prompts.md").read_text(
                encoding="utf-8"
            ),
        }
        for md_path in sorted(SKILL_DIR.rglob("*.md")):
            docs.setdefault(
                str(md_path.relative_to(SKILL_DIR)),
                md_path.read_text(encoding="utf-8"),
            )
        return docs

    @staticmethod
    def _step4_runs_all_example(flow_text: str) -> str:
        """Extract the first js code block inside flow.md Step 4 (the runs.all fanout)."""
        step4 = flow_text.split("## Step 4", 1)[1].split("## Step 5", 1)[0]
        blocks = re.findall(r"```js\n(.*?)```", step4, re.DOTALL)
        assert (
            blocks and "runs.all" in blocks[0]
        ), "Step 4 must contain a js code block with the runs.all fanout"
        return blocks[0]

    # --- A1: canonical dispatch example uses conditional spread ---

    def test_step4_example_conditional_model_spread(self, texts):
        """#224: the example shows conditional injection via spread objects;
        fallback omits the whole property (no null / empty-string model)."""
        block = self._step4_runs_all_example(texts["flow"])
        assert "FAST_OVERRIDE" in block
        assert "STRONG_OVERRIDE" in block
        assert 'model: "' not in block  # no literal model id anywhere
        assert "model:" not in block  # property only appears via spread
        assert "model: null" not in block
        assert 'model: ""' not in block

    def test_docs_no_hardcoded_deepseek_models(self, texts):
        for name, text in texts.items():
            for pattern in ("deepseek-v4", "zai-coding-cn"):
                assert pattern not in text, f"hardcoded model remains in {name}"

    # --- A2: explicit-model confirmation flow is documented ---

    def test_flow_documents_parent_pi_confirmation_flow(self, texts):
        flow = texts["flow"]
        assert 'subagent({action:"models"})' in flow
        assert "provider/id" in flow
        # registry listing must be distinguished from modelScope policy
        assert "不代表模型通过了 modelScope" in flow

    def test_flow_documents_omit_model_when_unverified(self, texts):
        assert "省略 `model`" in texts["flow"]

    def test_flow_documents_full_provider_id_requirement(self, texts):
        flow = texts["flow"]
        assert "完整的 `provider/id`" in flow
        assert "bare model ID" in flow

    # --- A3: modelScope semantics ---

    def test_flow_documents_model_scope_layers(self, texts):
        flow = texts["flow"]
        assert "subagents.modelScope" in flow
        assert "agents.reviewer.allow" in flow
        assert "`enforce: true`" in flow
        assert "`strict: true`" in flow
        assert "整体替换" in flow  # project-level modelScope replaces user-level
        assert ":max" in flow and "剥离" in flow  # thinking suffix stripped

    # --- A4: enabledModels semantics ---

    def test_flow_distinguishes_enabled_models_from_model_scope(self, texts):
        flow = texts["flow"]
        assert "enabledModels" in flow
        assert "不是 subagent 的 modelScope allowlist" in flow
        # indirect parent-model inheritance influence acknowledged
        assert "继承父 session 模型" in flow

    # --- A5: prompts header has no stale guidance ---

    def test_prompts_header_no_stale_inheritance_claim(self, texts):
        prompts = texts["prompts"]
        assert "缺省继承当前模型" not in prompts
        assert "以 `enabledModels` 为准" not in prompts

    def test_prompts_header_documents_resolution_chain(self, texts):
        prompts = texts["prompts"]
        assert "subagents.defaultModel" in prompts
        assert "modelScope" in prompts
        # model selection belongs to the parent Pi, not the child reviewer
        assert "父 Pi" in prompts


class TestModelTieringDocs:
    """Issue #224: env-driven model tiering preflight contracts.

    flow.md Step 4 must document the parent-side per-round preflight
    (env read -> format check -> registry confirmation -> effective
    modelScope check -> conditional inject/omit), per-tier independence,
    selector safety, and the conservative default (omit the whole model
    property whenever anything cannot be confirmed).
    """

    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        docs = {
            "flow": (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8"),
            "delta": (SKILL_DIR / "references" / "delta-review.md").read_text(encoding="utf-8"),
            "prompts": (SKILL_DIR / "references" / "subagent-prompts.md").read_text(
                encoding="utf-8"
            ),
            "edge": (SKILL_DIR / "references" / "edge-cases.md").read_text(encoding="utf-8"),
        }
        for md_path in sorted(SKILL_DIR.rglob("*.md")):
            docs.setdefault(
                str(md_path.relative_to(SKILL_DIR)),
                md_path.read_text(encoding="utf-8"),
            )
        return docs

    @staticmethod
    def _section(text: str, start: str, end: str) -> str:
        """Slice the text between two literal markers (exclusive of both)."""
        return text.split(start, 1)[1].split(end, 1)[0]

    def _step4_model_section(self, flow_text: str) -> str:
        # Marker matches the rewritten section title added by this issue;
        # the "（#224" suffix keeps the slice from starting at the earlier
        # dispatch-example comment that merely references this section.
        # Before the rewrite this split raises IndexError => test fails (red).
        return self._section(flow_text, "模型分档 preflight（#224", "task 的 prompt 模板见")

    # --- A1: preflight variables and order ---

    def test_env_tier_variables_documented(self, texts):
        section = self._step4_model_section(texts["flow"])
        assert "PI_CR_FAST_MODEL" in section
        assert "PI_CR_STRONG_MODEL" in section
        # per-tier independence is stated
        assert "独立" in section

    def test_preflight_order_documented(self, texts):
        section = self._step4_model_section(texts["flow"])
        fmt = section.find("格式校验")
        reg = section.find("registry")
        scope = section.find("modelScope")
        assert (
            0 <= fmt < reg < scope
        ), "preflight must be documented in order: format -> registry -> modelScope"

    # --- A1: registry guard ---

    def test_registry_guard_documented(self, texts):
        section = self._step4_model_section(texts["flow"])
        assert 'subagent({action:"models"})' in section
        assert "外形不等于" in section and "可用性" in section
        assert "canonical" in section

    # --- A1: modelScope semantics incl. absent-scope case ---

    def test_no_modelscope_means_no_restriction(self, texts):
        section = self._step4_model_section(texts["flow"])
        assert "没有有效 modelScope" in section
        assert "无范围限制" in section
        assert "scope-unverified" in section

    # --- A1: conservative omission + resolution chain boundary ---

    def test_conservative_omission_documented(self, texts):
        section = self._step4_model_section(texts["flow"])
        assert "无法确认" in section
        assert "省略整个 `model` 属性" in section
        assert "resolution chain" in section
        # must NOT promise fallback equals parent session model
        assert "继承父模型" not in section
        assert "继承当前模型" not in section

    # --- A1: selector safety ---

    def test_selector_safety_documented(self, texts):
        section = self._step4_model_section(texts["flow"])
        assert "trim" in section
        assert "控制字符" in section
        assert "字面量" in section

    def test_dispatch_example_spread_documented(self, texts):
        step4 = self._section(texts["flow"], "## Step 4", "## Step 5")
        assert "FAST_OVERRIDE" in step4 and "STRONG_OVERRIDE" in step4
        # spread-object comment must explain fallback = property omitted
        assert "...FAST_OVERRIDE" in step4 or "...STRONG_OVERRIDE" in step4
        assert "or omit" in step4 or "省略" in step4

    # --- A2: tier mapping across all dispatch points ---

    def test_step5_validator_fast_tier(self, texts):
        step5 = self._section(texts["flow"], "## Step 5", "## Step 6")
        assert "issue-validator" in step5 or "验证" in step5
        assert "fast" in step5 and "PI_CR_FAST_MODEL" in step5

    def test_delta_review_tier_mapping(self, texts):
        # delta-reviewer -> strong
        delta2 = self._section(texts["delta"], "Step Δ2:", "Step Δ3:")
        assert "delta-reviewer" in delta2
        assert "strong" in delta2 and "PI_CR_STRONG_MODEL" in delta2
        # Δ2a: bug-scanner -> fast, logic-analyzer -> strong
        delta2a = self._section(texts["delta"], "Step Δ2a:", "Step Δ3:")
        assert "bug-scanner" in delta2a and "logic-analyzer" in delta2a
        assert "PI_CR_FAST_MODEL" in delta2a and "PI_CR_STRONG_MODEL" in delta2a
        # mapping lines keep agent and tier on the same line
        for line in delta2a.splitlines():
            if "PI_CR_FAST_MODEL" in line:
                assert "bug-scanner" in line
            if "PI_CR_STRONG_MODEL" in line:
                assert "logic-analyzer" in line

    def test_round_entry_single_preflight(self, texts):
        flow_section = self._step4_model_section(texts["flow"])
        delta_text = texts["delta"]
        assert "一次 preflight" in flow_section or "各执行一次 preflight" in flow_section
        assert "preflight" in delta_text and "复用" in delta_text

    def test_flow_mapping_table_pairs(self, texts):
        section = self._step4_model_section(texts["flow"])
        for line in section.splitlines():
            if "PI_CR_FAST_MODEL" in line:
                assert any(
                    name in line for name in ("checker", "bug-scanner", "validator")
                ), f"fast mapping line missing agent: {line}"
            if "PI_CR_STRONG_MODEL" in line:
                assert any(
                    name in line for name in ("logic-analyzer", "delta-reviewer")
                ), f"strong mapping line missing agent: {line}"

    # --- A3: fallback disclosure via note ---

    def _step10_section(self, flow_text: str) -> str:
        # Step 10 spans the title through the end of the report-format body
        # ("### 用途" starts the trailing usage subsection).
        return self._section(flow_text, "## Step 10", "### 用途")

    def test_step10_model_fallback_note_contract(self, texts):
        step10 = self._step10_section(texts["flow"])
        assert "model profile fallback:" in step10
        assert "resolution-chain" in step10
        assert "未启用" in step10 or "disabled" in step10
        # unset tiers never appear in the note
        assert "不出现" in step10 or "不记" in step10

    def test_edge_cases_document_model_tiering(self, texts):
        edge = texts["edge"]
        assert "PI_CR_FAST_MODEL" in edge and "PI_CR_STRONG_MODEL" in edge
        for reason in ("invalid", "registry-unavailable", "scope-rejected", "scope-unverified"):
            assert reason in edge, f"edge-cases.md missing reason {reason}"
        assert "resolution-chain" in edge
        # disabled (unset) must be silent
        assert "静默" in edge

    def test_note_format_is_fixed(self, texts):
        step10 = self._step10_section(texts["flow"])
        # exact fixed format with mergeable tiers
        assert "<tier>=resolution-chain (<reason>)" in step10
        assert "; " in step10

    # --- A4: prompts header points to flow.md as single source ---

    def test_prompts_header_tiering_summary(self, texts):
        header = texts["prompts"].split("## summarizer", 1)[0]
        assert "PI_CR_FAST_MODEL" in header and "PI_CR_STRONG_MODEL" in header
        assert "单一事实源" in header
        assert "flow.md" in header
        # must not restate full mapping per agent (single source only)
        body = texts["prompts"].split("## summarizer", 1)[1]
        assert "PI_CR_FAST_MODEL" not in body
        assert "PI_CR_STRONG_MODEL" not in body


# ---------------------------------------------------------------------------
# Contract 2: status report block + 3-state Status enum
# ---------------------------------------------------------------------------


class TestStatusReport:
    VALID = ["NEEDS_FIX", "PASS", "NO_NEW_COMMITS"]

    @pytest.mark.parametrize("status", VALID)
    def test_block_shape_and_status_line(self, status):
        out = _run_json(_script("render_status_report.py"), _status_input(status))
        lines = out.splitlines()
        assert lines[0] == "=== CR Batch Status Report ==="
        # #176: the report block still ends with the ruler; the machine-readable
        # <zima-review> XML follows it as a trailer.
        assert "================================" in lines
        assert lines[-1] == "</zima-review>"
        status_lines = [ln for ln in lines if ln.startswith("Status:")]
        assert len(status_lines) == 1
        assert status_lines[0] == f"Status: {status}"

    def _parsed(self, payload: dict):
        from zima.review.parser import ReviewParser

        out = _run_json(_script("render_status_report.py"), payload)
        return out, ReviewParser.parse(out)

    def test_xml_trailer_needs_fix_parses_to_needs_fix(self):
        d = _status_input("NEEDS_FIX")
        d["open_count"] = 3
        out, parsed = self._parsed(d)
        assert "<zima-review>" in out
        assert parsed.verdict == "needs_fix"
        assert parsed.summary

    def test_xml_trailer_pass_parses_to_approved(self):
        out, parsed = self._parsed(_status_input("PASS"))
        assert parsed.verdict == "approved"

    def test_xml_trailer_no_new_commits_with_open_issues_is_needs_fix(self):
        d = _status_input("NO_NEW_COMMITS")
        d["open_count"] = 2
        _, parsed = self._parsed(d)
        assert parsed.verdict == "needs_fix"

    def test_xml_trailer_no_new_commits_with_zero_open_is_approved(self):
        d = _status_input("NO_NEW_COMMITS")
        d["open_count"] = 0
        _, parsed = self._parsed(d)
        assert parsed.verdict == "approved"

    def test_low_only_new_policy_is_pass_and_approved(self):
        payload = _status_input("NEEDS_FIX")
        payload.update(
            {
                "open_count": 3,
                "new_count": 3,
                "blocking_open_count": 0,
                "blocking_new_count": 0,
                "advisory_open_count": 3,
                "advisory_new_count": 3,
            }
        )
        out, parsed = self._parsed(payload)
        assert "Total open issues: 3" in out
        assert "Blocking open issues: 0" in out
        assert "- New blocking this round: 0" in out
        assert "Advisory open issues: 3" in out
        assert "- New advisory this round: 3" in out
        assert "Status: PASS" in out
        assert "Verdict: READY_TO_MERGE" in out
        assert parsed.verdict == "approved"
        assert "no blocking issues" in out

    def test_mixed_policy_still_needs_fix(self):
        payload = _status_input("PASS")
        payload.update(
            {
                "open_count": 3,
                "new_count": 2,
                "blocking_open_count": 1,
                "blocking_new_count": 1,
                "advisory_open_count": 2,
                "advisory_new_count": 1,
                "critical_count": 0,
            }
        )
        out, parsed = self._parsed(payload)
        assert "Blocking open issues: 1" in out
        assert "- New blocking this round: 1" in out
        assert "Advisory open issues: 2" in out
        assert "- New advisory this round: 1" in out
        assert "Status: NEEDS_FIX" in out
        assert "Verdict: MERGE_WITH_CAUTION" in out
        assert parsed.verdict == "needs_fix"

    def test_legacy_payload_keeps_old_needs_fix_behavior(self):
        payload = _status_input("NEEDS_FIX")
        payload.update({"open_count": 3, "new_count": 2})
        out, parsed = self._parsed(payload)
        assert "Status: NEEDS_FIX" in out
        assert "Verdict: MERGE_WITH_CAUTION" in out
        assert parsed.verdict == "needs_fix"
        assert "CR batch NEEDS_FIX: 3 open issue(s)" in out

    def test_no_new_commits_preserves_skip_behavior_with_blocking_counts(self):
        payload = _status_input("NO_NEW_COMMITS")
        payload.update(
            {
                "open_count": 3,
                "blocking_open_count": 0,
                "blocking_new_count": 0,
                "advisory_open_count": 3,
                "advisory_new_count": 0,
            }
        )
        out, parsed = self._parsed(payload)
        assert "Status: NO_NEW_COMMITS" in out
        assert "Verdict: SKIP" in out
        assert parsed.verdict == "approved"
        assert "no blocking issues" in out

    def test_new_policy_blocking_critical_is_block_merge(self):
        payload = _status_input("PASS")
        payload.update(
            {
                "open_count": 2,
                "new_count": 1,
                "blocking_open_count": 1,
                "blocking_new_count": 1,
                "advisory_open_count": 1,
                "advisory_new_count": 0,
                "critical_count": 1,
            }
        )
        out, parsed = self._parsed(payload)
        assert "Status: NEEDS_FIX" in out
        assert "Blocking open issues: 1" in out
        assert "Critical issues: 1" in out
        assert "Verdict: BLOCK_MERGE" in out
        assert parsed.verdict == "needs_fix"

    def test_new_policy_derives_missing_advisory_counts(self):
        payload = _status_input("PASS")
        payload.update(
            {
                "open_count": 4,
                "new_count": 3,
                "blocking_open_count": 1,
                "blocking_new_count": 1,
            }
        )
        out, _ = self._parsed(payload)
        assert "Advisory open issues: 3" in out
        assert "- New advisory this round: 2" in out

    def test_invalid_status_exits_nonzero(self):
        proc = _run(_script("render_status_report.py"), json.dumps(_status_input("BOGUS")))
        assert proc.returncode != 0
        assert proc.stdout == ""


# ---------------------------------------------------------------------------
# Contract 3: pi-cr-meta marker + metadata top-level schema keys
# ---------------------------------------------------------------------------


METADATA_KEYS = {
    "round",
    "pr_number",
    "head_sha",
    "previous_head_sha",
    "total_issues",
    "resolved_count",
    "new_count",
    "acknowledged_count",
    "issues",
    "timestamp",
    "blocking_open_count",
    "blocking_new_count",
    "advisory_open_count",
    "advisory_new_count",
}


class TestReviewBody:
    def test_round1_markers(self):
        out = _run_json(_script("build_review_body.py"), ROUND1_INPUT)
        assert "<!-- pi-cr-meta" in out
        assert "-->" in out
        assert "### Code Review | Round-1" in out
        assert "🤖 Generated with pi-coding-agent" in out

    def test_roundn_recheck_header(self):
        out = _run_json(_script("build_review_body.py"), ROUND2_INPUT)
        assert "### Code Review | Round-2 (Re-check)" in out

    def test_metadata_top_level_keys_stable(self):
        """The documented metadata key contract includes blocking policy counts."""
        out = _run_json(_script("build_review_body.py"), ROUND1_INPUT)
        start = out.index("<!-- pi-cr-meta")
        end = out.index("-->", start)
        payload = json.loads(out[start + len("<!-- pi-cr-meta") : end].strip())
        assert METADATA_KEYS.issubset(payload.keys())


# ---------------------------------------------------------------------------
# Contract 4: round-trip — built metadata must parse back via parse_metadata
# ---------------------------------------------------------------------------


class TestRound1MetadataDefaults:
    """#173: Round-1 must not report new_count=0 when issues were found.

    Round-1 semantics: every discovered issue is new. render_round_1 prints
    active blocking/advisory findings from `issues[]`; metadata `new_count` must use the same
    count (open, non-acknowledged) when the caller did not pass explicit
    new_count / new_issues.
    """

    def _meta(self, out: str) -> dict:
        start = out.index("<!-- pi-cr-meta")
        end = out.index("-->", start)
        return json.loads(out[start + len("<!-- pi-cr-meta") : end].strip())

    def test_round1_new_count_defaults_to_open_issues(self):
        payload = {
            "round": 1,
            "pr_number": 123,
            "head_sha": HEAD_SHA_A,
            "previous_head_sha": None,
            "repo_owner": "owner",
            "repo_name": "repo",
            "timestamp": "2026-06-17T10:00:00Z",
            "issues": [
                {
                    "id": "issue-1",
                    "description": "bug one",
                    "reason": "bug",
                    "file": "a.py",
                    "lines": "1-2",
                    "status": "open",
                    "first_round": 1,
                },
                {
                    "id": "issue-2",
                    "description": "bug two",
                    "reason": "logic",
                    "file": "b.py",
                    "lines": "3-4",
                    "status": "open",
                    "first_round": 1,
                },
                {
                    "id": "issue-3",
                    "description": "logic flaw",
                    "reason": "logic",
                    "file": "c.py",
                    "lines": "5-6",
                    "status": "open",
                    "first_round": 1,
                },
            ],
        }
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        # Round-1 reality: all issues are open discoveries — metadata and the
        # rendered "Found N issues" must agree.
        assert meta["new_count"] == 3
        assert meta["total_issues"] == 3
        assert "Found 3 blocking issues" in out

    def test_round1_explicit_new_count_still_wins(self):
        payload = dict(ROUND1_INPUT)
        payload["new_count"] = 7
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["new_count"] == 7

    def test_round1_metadata_normalizes_blocking_and_counts(self):
        payload = dict(ROUND1_INPUT)
        payload["issues"] = [
            {
                "id": "low",
                "description": "finding low",
                "reason": "style",
                "file": "a.py",
                "lines": "1-2",
                "status": "open",
                "severity": "low",
            },
            {
                "id": "high",
                "description": "finding high",
                "reason": "bug",
                "file": "b.py",
                "lines": "3-4",
                "status": "open",
                "severity": "high",
            },
        ]
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["total_issues"] == 2
        assert meta["new_count"] == 2
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 1
        assert meta["advisory_open_count"] == 1
        assert meta["advisory_new_count"] == 1
        assert meta["issues"][0]["blocking"] is False

    def test_round1_missing_status_is_active_and_inactive_findings_are_excluded(self):
        payload = dict(ROUND1_INPUT)
        payload["issues"] = [
            {
                "id": "legacy-active",
                "description": "legacy active",
                "reason": "bug",
                "file": "active.py",
                "lines": "1-2",
                "severity": "high",
            },
            {
                "id": "resolved",
                "description": "resolved finding",
                "reason": "bug",
                "file": "resolved.py",
                "lines": "1-2",
                "status": "resolved",
                "severity": "critical",
            },
            {
                "id": "acknowledged",
                "description": "acknowledged finding",
                "reason": "style",
                "file": "ack.py",
                "lines": "1-2",
                "resolution": "acknowledged",
                "severity": "low",
            },
            {
                "id": "wontfix",
                "description": "wontfix finding",
                "reason": "bug",
                "file": "wontfix.py",
                "lines": "1-2",
                "status": "open",
                "resolution": "wontfix",
                "severity": "high",
            },
        ]
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["total_issues"] == 1
        assert meta["new_count"] == 1
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 1
        assert meta["advisory_open_count"] == 0
        assert meta["advisory_new_count"] == 0
        assert "Found 1 blocking issue" in out
        assert "legacy active" in out
        assert "resolved finding" not in out.split("-->", 1)[1]
        assert "acknowledged finding" not in out.split("-->", 1)[1]
        assert "wontfix finding" not in out.split("-->", 1)[1]

    def test_normalization_does_not_mutate_input_collections(self):
        payload = deepcopy(ROUND2_INPUT)
        payload["new_issues"] = [
            {
                "id": "new-low",
                "description": "new advisory",
                "reason": "style",
                "file": "new.py",
                "lines": "1-2",
                "severity": "low",
            }
        ]
        before = deepcopy(payload)

        build_review_body = _load_build_review_body()
        build_review_body.render_body(payload)

        assert payload == before
        assert "blocking" not in payload["issues"][0]
        assert "blocking" not in payload["unresolved_issues"][0]
        assert "blocking" not in payload["new_issues"][0]

    def test_explicit_blocking_override_and_legacy_issue_are_normalized(self):
        payload = dict(ROUND1_INPUT)
        payload["issues"] = [
            {
                "id": "override",
                "description": "explicit low override",
                "reason": "bug",
                "file": "a.py",
                "lines": "1-2",
                "status": "open",
                "severity": "low",
                "blocking": True,
            },
            {
                "id": "legacy",
                "description": "legacy issue",
                "reason": "bug",
                "file": "b.py",
                "lines": "3-4",
                "status": "open",
                "severity": "low",
            },
        ]
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 1
        assert meta["issues"][0]["blocking"] is True
        assert meta["issues"][1]["blocking"] is False

    def test_roundn_metadata_uses_unresolved_and_new_fallback(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = []
        payload["unresolved_issues"] = [
            {
                "id": "carried-low",
                "description": "finding carried-low",
                "reason": "style",
                "file": "a.py",
                "lines": "1-2",
                "severity": "low",
            }
        ]
        payload["new_issues"] = [
            {
                "id": "new-high",
                "description": "finding new-high",
                "reason": "bug",
                "file": "b.py",
                "lines": "3-4",
                "status": "open",
                "severity": "high",
            }
        ]
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["total_issues"] == 2
        assert meta["new_count"] == 1
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 1
        assert meta["advisory_open_count"] == 1
        assert meta["advisory_new_count"] == 0
        assert [issue["id"] for issue in meta["issues"]] == ["carried-low", "new-high"]
        assert all(isinstance(issue["blocking"], bool) for issue in meta["issues"])

    def test_explicit_policy_counts_remain_authoritative(self):
        payload = dict(ROUND1_INPUT)
        payload.update(
            {
                "total_issues": 8,
                "new_count": 7,
                "blocking_open_count": 6,
                "blocking_new_count": 5,
                "advisory_open_count": 4,
                "advisory_new_count": 3,
            }
        )
        meta = self._meta(_run_json(_script("build_review_body.py"), payload))
        assert meta["total_issues"] == 8
        assert meta["new_count"] == 7
        assert meta["blocking_open_count"] == 6
        assert meta["blocking_new_count"] == 5
        assert meta["advisory_open_count"] == 4
        assert meta["advisory_new_count"] == 3


class TestLowSeverityAdvisoryRendering:
    """Low findings remain visible as explicit non-blocking advisories."""

    def _issue(self, id_: str, sev: str, **extra) -> dict:
        issue = {
            "id": id_,
            "description": f"finding {id_}",
            "reason": "bug",
            "file": f"{id_}.py",
            "lines": "1-2",
            "status": "open",
            "first_round": 1,
            "severity": sev,
        }
        issue.update(extra)
        return issue

    def test_round1_low_only_is_explicitly_advisory(self):
        payload = dict(ROUND1_INPUT)
        payload["issues"] = [self._issue("i1", "low")]
        out = _run_json(_script("build_review_body.py"), payload)
        part_b = out.split("-->", 1)[1]
        assert "No blocking issues found" in part_b
        assert "advisory" in part_b.lower()
        assert "<details>" in part_b
        assert "finding i1" in part_b
        assert "suppressed" not in part_b.lower()
        assert "<summary>Advisory / non-blocking findings (1)</summary>" in part_b
        assert f"https://github.com/owner/repo/blob/{HEAD_SHA_A}/i1.py#L1-L2" in part_b

    def test_round1_mixed_keeps_blocking_list_and_advisory_details(self):
        payload = dict(ROUND1_INPUT)
        payload["issues"] = [self._issue("low", "low"), self._issue("high", "high")]
        out = _run_json(_script("build_review_body.py"), payload)
        part_b = out.split("-->", 1)[1]
        blocking_section, advisory_details = part_b.split("<details>", 1)
        assert "Found 1 blocking issue" in blocking_section
        assert "finding high" in blocking_section
        assert "finding low" in advisory_details
        assert "(bug, low)" in advisory_details
        assert f"https://github.com/owner/repo/blob/{HEAD_SHA_A}/low.py#L1-L2" in advisory_details

    def test_roundn_low_only_does_not_claim_all_findings_resolved(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = []
        payload["unresolved_issues"] = [self._issue("u1", "low")]
        payload["new_issues"] = []
        out = _run_json(_script("build_review_body.py"), payload)
        part_b = out.split("-->", 1)[1]
        assert "No blocking issues remain" in part_b
        assert "All issues resolved" not in part_b
        assert "Advisory / non-blocking findings" in part_b
        assert "finding u1" in part_b

    def test_roundn_explicit_low_override_is_rendered_as_blocking(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = []
        payload["unresolved_issues"] = [self._issue("u1", "low", blocking=True)]
        payload["new_issues"] = []
        out = _run_json(_script("build_review_body.py"), payload)
        part_b = out.split("-->", 1)[1]
        assert "- **Still open**: 1 blocking; 0 advisory" in part_b
        assert "New issues found: 0 blocking; 0 advisory" in part_b
        assert "finding u1" in part_b

    def test_roundn_only_new_advisory_is_counted_and_labeled_new(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = []
        payload["unresolved_issues"] = []
        payload["new_issues"] = [self._issue("new-low", "low", first_round=2)]

        out = _run_json(_script("build_review_body.py"), payload)
        meta = TestRound1MetadataDefaults()._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["new_count"] == 1
        assert meta["blocking_new_count"] == 0
        assert meta["advisory_new_count"] == 1
        assert "- **Still open**: 0 blocking; 0 advisory" in part_b
        assert "New issues found: 0 blocking; 1 advisory" in part_b
        assert "#### New this round (1)" in part_b
        assert "finding new-low" in part_b
        assert "#### Carried from previous rounds" not in part_b

    def test_roundn_nonempty_issues_are_canonical_for_metadata_and_body(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = [
            self._issue("canonical-carried", "high", first_round=1),
            self._issue("canonical-new", "low", first_round=2),
        ]
        payload["unresolved_issues"] = [self._issue("bucket-ghost", "low", first_round=1)]
        payload["new_issues"] = [self._issue("new-bucket-ghost", "critical", first_round=2)]

        out = _run_json(_script("build_review_body.py"), payload)
        meta = TestRound1MetadataDefaults()._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["total_issues"] == 2
        assert meta["new_count"] == 1
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 0
        assert meta["advisory_open_count"] == 1
        assert meta["advisory_new_count"] == 1
        assert "- **Still open**: 1 blocking; 0 advisory" in part_b
        assert "New issues found: 0 blocking; 1 advisory" in part_b
        assert "finding canonical-carried" in part_b
        assert "finding canonical-new" in part_b
        assert "bucket-ghost" not in part_b
        assert "new-bucket-ghost" not in part_b
        assert "#### New this round (1)" in part_b

    def test_roundn_nonempty_inactive_issues_do_not_revive_bucket_ghosts(self):
        payload = dict(ROUND2_INPUT)
        payload["issues"] = [
            self._issue("resolved-canonical", "high", status="resolved"),
            self._issue("acknowledged-canonical", "low", resolution="acknowledged"),
            self._issue("wontfix-canonical", "critical", resolution="wontfix"),
        ]
        payload["unresolved_issues"] = [self._issue("carried-bucket-ghost", "high")]
        payload["new_issues"] = [self._issue("new-bucket-ghost", "critical", first_round=2)]

        out = _run_json(_script("build_review_body.py"), payload)
        meta = TestRound1MetadataDefaults()._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["total_issues"] == 0
        assert meta["new_count"] == 0
        assert meta["blocking_open_count"] == 0
        assert meta["blocking_new_count"] == 0
        assert meta["advisory_open_count"] == 0
        assert meta["advisory_new_count"] == 0
        assert meta["issues"] == []
        assert "carried-bucket-ghost" not in part_b
        assert "new-bucket-ghost" not in part_b
        assert "All issues resolved" in part_b


class TestRoundNResolvedLabelTruncation:
    """#175: resolved summary line must not hard-cut CJK descriptions mid-word.

    Old behavior: description[:40] cut Chinese text at an arbitrary byte.
    New behavior: word-boundary (or CJK-safe) cut at 60 chars with explicit
    ellipsis; metadata keeps the full description untouched.
    """

    LONG_EN = (
        "fix environment variable passthrough for the watchdog thread "
        "so that _enable_line_buffered_stdout docstring mismatch no longer"
    )
    # 42 chars: old [:40] code cut this mid-sentence; new 60-char limit keeps it whole.
    MID_ZH = (
        "修复看门狗线程的环境变量传递问题，避免标准输出行缓冲配置在守护进程重启后失效并污染日志"
    )
    # >60 chars: must be cut with an explicit ellipsis.
    LONG_ZH = (
        "修复看门狗线程的环境变量传递问题，避免标准输出行缓冲配置在守护进程重启后失效并污染日志，"
        "同时确保重连路径上的响应对象正确关闭且不泄漏套接字资源，以及状态文件的原子写入顺序"
    )

    def _payload(self, description: str) -> dict:
        return {
            "round": 2,
            "pr_number": 123,
            "head_sha": HEAD_SHA_B,
            "previous_head_sha": HEAD_SHA_A,
            "repo_owner": "owner",
            "repo_name": "repo",
            "timestamp": "2026-06-17T10:30:00Z",
            "issues": [],
            "resolved_issues": [{"description": description}],
            "unresolved_issues": [
                {
                    "description": "still open bug",
                    "reason": "bug",
                    "file": "x.py",
                    "lines": "1-2",
                }
            ],
        }

    def test_long_english_cut_at_word_boundary_with_ellipsis(self):
        out = _run_json(_script("build_review_body.py"), self._payload(self.LONG_EN))
        assert "**Resolved**: 1 (" in out
        label = out.split("**Resolved**: 1 (", 1)[1].split(")", 1)[0]
        assert label.endswith("...")
        assert "  " not in label  # cut at a word boundary, not mid-word space

    def test_mid_chinese_no_longer_cut_at_40(self):
        out = _run_json(_script("build_review_body.py"), self._payload(self.MID_ZH))
        assert f"({self.MID_ZH})" in out  # 42 chars fit within the 60 limit

    def test_long_chinese_cut_with_ellipsis(self):
        out = _run_json(_script("build_review_body.py"), self._payload(self.LONG_ZH))
        label = out.split("**Resolved**: 1 (", 1)[1].split(")", 1)[0]
        assert label.endswith("...")
        assert len(label) < len(self.LONG_ZH)

    def test_short_description_untouched(self):
        out = _run_json(_script("build_review_body.py"), self._payload("short desc"))
        assert "(short desc)" in out


class TestRoundTrip:
    def test_build_then_parse_preserves_round_and_sha(self):
        body = _run_json(_script("build_review_body.py"), ROUND2_INPUT)
        reviews_obj = {"reviews": [{"body": body, "submitted_at": "2026-06-17T10:30:00Z"}]}
        parsed = json.loads(_run_json(_script("parse_metadata.py"), reviews_obj))
        # parse_metadata returns the latest pi-cr-meta object
        assert parsed.get("round") == 2
        assert parsed.get("head_sha") == HEAD_SHA_B
        assert isinstance(parsed.get("issues"), list)

    def test_parse_empty_reviews_returns_empty_object(self):
        parsed = json.loads(_run_json(_script("parse_metadata.py"), {"reviews": []}))
        assert parsed == {}


# ---------------------------------------------------------------------------
# Contract 5: portability — stdlib-only scripts + gh CLI instruction
# ---------------------------------------------------------------------------


class TestPortability:
    SCRIPT_NAMES = [
        "build_review_body.py",
        "compress_diff.py",
        "issue_policy.py",
        "merge_strategy.py",
        "parse_metadata.py",
        "render_status_report.py",
        "trivial_check.py",
    ]

    def test_scripts_are_stdlib_only(self):
        """No MCP / no third-party imports — the skill's portability guarantee."""
        offenders = {}
        for name in self.SCRIPT_NAMES:
            tree = ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))
            imports = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imports.extend(alias.name.split(".")[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.append(node.module.split(".")[0])
            non_stdlib = sorted(
                {
                    m
                    for m in imports
                    if m not in sys.stdlib_module_names
                    and m not in ("issue_policy", "render_status_report")
                }
            )
            if non_stdlib:
                offenders[name] = non_stdlib
        assert not offenders, f"non-stdlib imports break portability: {offenders}"

    def test_skill_md_prescribes_gh_cli(self):
        text = (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
        assert "gh pr" in text, "SKILL.md must still prescribe the gh CLI path"


# ---------------------------------------------------------------------------
# Contract 6: backward-compat / robustness
# ---------------------------------------------------------------------------


class TestBackwardCompat:
    def test_build_review_body_tolerates_missing_optional_fields(self):
        """Old/minimal issue dicts (pre-#119, no severity) must not crash."""
        minimal = {
            "round": 1,
            "pr_number": 1,
            "head_sha": HEAD_SHA_A,
            "repo_owner": "o",
            "repo_name": "r",
            "timestamp": "2026-06-17T10:00:00Z",
            "issues": [{"description": "x", "reason": "bug", "file": "a.py", "lines": "1-2"}],
        }
        proc = _run(_script("build_review_body.py"), json.dumps(minimal))
        assert proc.returncode == 0, proc.stderr
        assert "### Code Review | Round-1" in proc.stdout

    def test_render_status_report_defaults_missing_counts(self):
        proc = _run(
            _script("render_status_report.py"),
            json.dumps({"pr_number": 1, "status": "PASS"}),
        )
        assert proc.returncode == 0, proc.stderr
        assert "Status: PASS" in proc.stdout

    def test_compress_diff_short_diff_passthrough(self):
        diff = "diff --git a/foo.py b/foo.py\n+print('hi')\n"
        out = _run(_script("compress_diff.py"), diff, "--max-len", "4000").stdout
        assert "print('hi')" in out
        assert "truncated" not in out

    def test_compress_diff_truncates_when_over_limit(self):
        # Lines that survive keep_hunks_only (they start with '+') and still
        # exceed --max-len, so the hard truncate() branch fires.
        diff = "diff --git a/foo.py b/foo.py\n" + "+added_line_content\n" * 500
        out = _run(_script("compress_diff.py"), diff, "--max-len", "100").stdout
        assert "diff truncated" in out

    def test_compress_diff_filter_tests_drops_test_files(self):
        diff = (
            "diff --git a/src/app.py b/src/app.py\n+keep_me()\n"
            "diff --git a/tests/test_app.py b/tests/test_app.py\n+drop_me()\n"
        )
        out = _run(_script("compress_diff.py"), diff, "--filter-tests", "--max-len", "4000").stdout
        assert "keep_me" in out
        assert "drop_me" not in out


# ---------------------------------------------------------------------------
# #119: severity ranking + verdict (added on top of the baseline gate)
# ---------------------------------------------------------------------------


class TestSeverityVerdict:
    """Status report must surface critical count + a merge verdict (#119)."""

    def test_block_merge_when_critical(self):
        out = _run_json(
            _script("render_status_report.py"),
            _status_input_sev("NEEDS_FIX", critical_count=2, open_count=3),
        )
        assert "Status: NEEDS_FIX" in out
        assert "Critical issues: 2" in out
        assert "Verdict: BLOCK_MERGE" in out

    def test_ready_to_merge_on_pass(self):
        out = _run_json(
            _script("render_status_report.py"),
            _status_input_sev("PASS", critical_count=0, open_count=0),
        )
        assert "Verdict: READY_TO_MERGE" in out

    def test_merge_with_caution(self):
        out = _run_json(
            _script("render_status_report.py"),
            _status_input_sev("NEEDS_FIX", critical_count=0, open_count=2),
        )
        assert "Verdict: MERGE_WITH_CAUTION" in out

    def test_skip_on_no_new_commits(self):
        out = _run_json(
            _script("render_status_report.py"),
            _status_input_sev("NO_NEW_COMMITS", critical_count=0, open_count=1),
        )
        assert "Verdict: SKIP" in out

    def test_critical_count_backward_compat(self):
        """Old callers that omit critical_count must still get a valid block."""
        out = _run_json(_script("render_status_report.py"), _status_input("NEEDS_FIX"))
        assert "Critical issues: 0" in out
        assert "Status: NEEDS_FIX" in out
        assert "Verdict: MERGE_WITH_CAUTION" in out


class TestSeverityRender:
    """Review body sorts issues by severity and annotates it (#119)."""

    def test_round1_sorted_critical_first_and_annotated(self):
        out = _run_json(_script("build_review_body.py"), SEV_ROUND1_INPUT)
        # Skip the metadata block — it deliberately preserves input order; the
        # rendered body is what gets severity-sorted.
        body = out.split("-->", 1)[1]
        crit_pos = body.index("Critical null-deref crash")
        medium_pos = body.index("Medium edge case")
        assert crit_pos < medium_pos  # critical sorts above medium
        assert "(bug, critical)" in body
        assert "<summary>Advisory / non-blocking findings (1)</summary>" in body
        assert "Low-severity naming nit" in body
        assert "suppressed" not in body.lower()
        meta = out[out.index("<!-- pi-cr-meta") + len("<!-- pi-cr-meta") : out.index("-->")]
        assert "Low-severity naming nit" in meta

    def test_missing_severity_falls_back_to_medium(self):
        minimal = {
            "round": 1,
            "pr_number": 1,
            "head_sha": HEAD_SHA_A,
            "repo_owner": "o",
            "repo_name": "r",
            "timestamp": "2026-06-18T10:00:00Z",
            "issues": [
                {"description": "no sev field", "reason": "bug", "file": "a.py", "lines": "1-2"}
            ],
        }
        proc = _run(_script("build_review_body.py"), json.dumps(minimal))
        assert proc.returncode == 0, proc.stderr
        assert "(bug, medium)" in proc.stdout


# ---------------------------------------------------------------------------
# #120: diff truncation visibility (compress_diff --meta-file + status report)
# ---------------------------------------------------------------------------


class TestTruncationMeta:
    """compress_diff must emit structured coverage meta when asked (#120)."""

    def test_meta_no_truncation(self, tmp_path):
        diff = "diff --git a/foo.py b/foo.py\n+keep()\n"
        meta_path = tmp_path / "meta.json"
        proc = _run(_script("compress_diff.py"), diff, "--meta-file", str(meta_path))
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["diff_truncated"] is False
        assert meta["total_files"] == 1
        assert meta["covered_files"] == 1
        assert meta["dropped_test_files"] == []

    def test_meta_truncation_within_file(self, tmp_path):
        # Single file whose content exceeds max-len: header survives, content cut.
        diff = "diff --git a/big.py b/big.py\n" + "+added\n" * 300
        meta_path = tmp_path / "meta.json"
        proc = _run(
            _script("compress_diff.py"), diff, "--max-len", "100", "--meta-file", str(meta_path)
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["diff_truncated"] is True
        assert meta["total_files"] == 1
        assert meta["covered_files"] == 1  # header present, body truncated

    def test_meta_truncation_drops_tail_file(self, tmp_path):
        # First file huge (truncation cuts inside it); tail file dropped entirely.
        diff = (
            "diff --git a/big.py b/big.py\n"
            + "+x\n" * 200
            + "diff --git a/tail.py b/tail.py\n+tail()\n"
        )
        meta_path = tmp_path / "meta.json"
        proc = _run(
            _script("compress_diff.py"), diff, "--max-len", "100", "--meta-file", str(meta_path)
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["diff_truncated"] is True
        assert meta["total_files"] == 2
        assert "tail.py" in meta["truncated_dropped_files"]

    def test_meta_filter_tests_drops_test_files(self, tmp_path):
        diff = (
            "diff --git a/src/app.py b/src/app.py\n+keep()\n"
            "diff --git a/tests/test_app.py b/tests/test_app.py\n+drop()\n"
        )
        meta_path = tmp_path / "meta.json"
        proc = _run(
            _script("compress_diff.py"), diff, "--filter-tests", "--meta-file", str(meta_path)
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["filter_tests"] is True
        assert meta["total_files"] == 2
        assert meta["kept_files"] == 1
        assert "tests/test_app.py" in meta["dropped_test_files"]

    def test_no_meta_file_is_backward_compatible(self, tmp_path):
        # Omitting --meta-file must not change stdout or write anything.
        diff = "diff --git a/foo.py b/foo.py\n+keep()\n"
        proc = _run(_script("compress_diff.py"), diff)
        assert proc.returncode == 0
        assert "keep()" in proc.stdout
        assert not list(tmp_path.iterdir())


class TestCoverageLines:
    """Status report surfaces partial-coverage when the caller provides it (#120)."""

    def test_coverage_lines_when_truncated(self):
        inp = _status_input_sev("NEEDS_FIX", critical_count=1, open_count=3)
        inp["diff_truncated"] = True
        inp["total_files"] = 10
        inp["covered_files"] = 7
        out = _run_json(_script("render_status_report.py"), inp)
        assert "Diff truncated: yes" in out
        assert "Coverage: 7/10 files" in out
        assert "Status: NEEDS_FIX" in out

    def test_coverage_lines_omitted_by_default(self):
        out = _run_json(_script("render_status_report.py"), _status_input("PASS"))
        assert "Diff truncated" not in out
        assert "Coverage" not in out
        # report block still ends with the ruler; #176 XML trailer follows it
        assert out.splitlines()[-1] == "</zima-review>"


class TestDiffReorder:
    """#169: source-first reorder so docs can't starve core code of budget.

    PR #11/#166 evidence: alphabetical diff order put docs/superpowers/
    (31.6KB plan+spec) first; a 4K budget ate only docs and the core source
    file was invisible. Default behavior now stably reorders blocks
    source → test → docs (docs last), so truncation eats docs first.
    """

    DIFF = (
        "diff --git a/docs/plan.md b/docs/plan.md\n+doc line\n"
        "diff --git a/src/core.ts b/src/core.ts\n+core change\n"
        "diff --git a/tests/unit/x.spec.ts b/tests/unit/x.spec.ts\n+test\n"
        "diff --git a/README.md b/README.md\n+readme\n"
        "diff --git a/src/util.ts b/src/util.ts\n+util change\n"
    )

    def test_default_reorder_puts_source_first_docs_last(self, tmp_path):
        meta_path = tmp_path / "meta.json"
        proc = _run(_script("compress_diff.py"), self.DIFF, "--meta-file", str(meta_path))
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta.get("reordered") is True
        out = proc.stdout
        core_pos = out.index("src/core.ts")
        util_pos = out.index("src/util.ts")
        test_pos = out.index("x.spec.ts")
        plan_pos = out.index("docs/plan.md")
        assert core_pos < test_pos < plan_pos  # source before test before docs
        assert util_pos < test_pos  # stable within source class
        assert plan_pos < out.index("README.md")  # stable within docs class

    def test_small_budget_keeps_source_drops_docs(self, tmp_path):
        # Budget only fits the source files: docs must be the ones cut.
        meta_path = tmp_path / "meta.json"
        proc = _run(
            _script("compress_diff.py"),
            self.DIFF,
            "--max-len",
            "120",
            "--meta-file",
            str(meta_path),
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["diff_truncated"] is True
        assert "docs/plan.md" in meta["truncated_dropped_files"]
        assert "src/core.ts" not in meta["truncated_dropped_files"]

    def test_no_reorder_flag_preserves_input_order(self, tmp_path):
        meta_path = tmp_path / "meta.json"
        proc = _run(
            _script("compress_diff.py"),
            self.DIFF,
            "--no-reorder",
            "--meta-file",
            str(meta_path),
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta.get("reordered") is False
        assert proc.stdout.index("docs/plan.md") < proc.stdout.index("src/core.ts")


# ---------------------------------------------------------------------------
# Trivial precheck flow contract (#223)
# ---------------------------------------------------------------------------


class TestTrivialPrecheckFlow:
    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        return {
            "flow": (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8"),
        }

    def test_flow_documents_metadata_state_gate(self, texts):
        flow = texts["flow"]
        assert "metadata_state=empty" in flow
        assert "unavailable" in flow
        assert "trivial_check.py" in flow
        assert "set +e" in flow
        assert "如何判断 trivial PR" not in flow
        assert "LLM 不得自行宣布 trivial" in flow


class TestCheckerMergeDocs:
    """Issue #225: single two-phase claude-compliance-checker contracts (pi copy).

    The two differentiated-framing dispatches (#122) merge into one dispatch
    whose prompt runs Phase-1 (explicit rules) then Phase-2 (implicit
    conventions / anti-patterns) and emits one flat JSON array. These tests
    lock the pi-side docs to that design.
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
            "skill": (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"),
            "flow": (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8"),
            "delta": (SKILL_DIR / "references" / "delta-review.md").read_text(encoding="utf-8"),
            "prompts": (SKILL_DIR / "references" / "subagent-prompts.md").read_text(
                encoding="utf-8"
            ),
        }
        for md_path in sorted(SKILL_DIR.rglob("*.md")):
            docs.setdefault(
                str(md_path.relative_to(SKILL_DIR)),
                md_path.read_text(encoding="utf-8"),
            )
        return docs

    @staticmethod
    def _section(text: str, start: str, end: str) -> str:
        return text.split(start, 1)[1].split(end, 1)[0]

    def _step4_section(self, flow_text: str) -> str:
        return self._section(flow_text, "## Step 4", "## Step 5")

    def _step4_runs_all_keys(self, flow_text: str) -> list[str]:
        step4 = self._step4_section(flow_text)
        blocks = re.findall(r"```js\n(.*?)```", step4, re.DOTALL)
        assert (
            blocks and "runs.all" in blocks[0]
        ), "Step 4 must contain a js code block with the runs.all fanout"
        return re.findall(r'key:\s*"([^"]+)"', blocks[0])

    def _checker_section(self, prompts_text: str) -> str:
        return self._section(
            prompts_text,
            "## claude-compliance-checker",
            "## agents-compliance-checker",
        )

    # --- A2: single checker lane in the Step 4 fanout ---

    def test_pi_step4_dispatch_has_four_lanes(self, texts):
        keys = self._step4_runs_all_keys(texts["flow"])
        assert keys == [
            "claude-checker",
            "agents-checker",
            "bug-scanner",
            "logic-analyzer",
        ], f"Step 4 must fan out to exactly 4 lanes with one claude-checker: {keys}"

    def test_pi_checker_task_uses_two_phase_prompt(self, texts):
        step4 = self._step4_section(texts["flow"])
        assert "两阶段" in step4
        assert "显式规则" in step4
        assert "隐含约定" in step4

    def test_pi_round1_agent_count_docs_are_consistent(self, texts):
        assert "4 个并行审查 Agent" in texts["skill"]
        assert "4 个并行审查 Agent" in texts["flow"]
        assert "4 个并行审查 subagent" in texts["delta"]

    # --- A7: the merged checker stays on the fast tier ---

    def test_pi_checker_fast_mapping_is_preserved(self, texts):
        step4 = self._step4_section(texts["flow"])
        for line in step4.splitlines():
            if "PI_CR_FAST_MODEL" in line and "checker" in line:
                assert "×2" not in line
                assert "bug-scanner" in line
                break
        else:
            pytest.fail("fast mapping line for the checker is missing")

    # --- A4/A5: merged two-phase prompt keeps the flat schema ---

    def test_pi_checker_prompt_preserves_flat_schema(self, texts):
        section = self._checker_section(texts["prompts"])
        for token in (
            "一个扁平 JSON 数组",
            "description",
            "reason",
            "file",
            "lines",
            "suggestion",
            "severity",
            "CLAUDE.md",
        ):
            assert token in section, f"checker prompt missing {token!r}"
        assert "phase1_findings" not in section
        assert "phase2_findings" not in section

    def test_pi_checker_prompt_switches_view_and_requires_guideline_basis(self, texts):
        section = self._checker_section(texts["prompts"])
        for token in ("阶段 1", "阶段 2", "切换视角", "不重复"):
            assert token in section, f"checker prompt missing {token!r}"
        # Phase 2 must stay grounded in CLAUDE.md, not free-floating opinion
        assert "CLAUDE.md" in section.split("阶段 2", 1)[1]

    # --- A6: no legacy dual-checker execution text anywhere in the skill ---

    def test_pi_no_legacy_dual_checker_execution_text(self, texts):
        for name, text in texts.items():
            for token in self.LEGACY_TOKENS:
                assert token not in text, f"legacy dual-checker token {token!r} remains in {name}"


class TestMergeStrategyDisambiguation:
    """Issue #253: judge metadata rules against the repo's real merge form.

    The parent flow probes the merge form once per full round (Step 2.5) and
    injects the verdict into the compliance checkers, so checkers stop guessing
    whether branch subjects land verbatim (rebase / merge) or are rewritten with
    an automatic ``(#N)`` suffix (squash).
    """

    CHECKER_NAMES = ("claude-compliance-checker", "agents-compliance-checker")

    @pytest.fixture(scope="class")
    def texts(self) -> dict[str, str]:
        references = SKILL_DIR / "references"
        return {
            "skill": (SKILL_DIR / "SKILL.md").read_text(encoding="utf-8"),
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

    def _step4_section(self, flow_text: str) -> str:
        return self._section(flow_text, "## Step 4", "## Step 5")

    # --- A1: Step 2.5 probe section ---

    def test_pi_flow_has_step_2_5_probe(self, texts):
        probe = self._probe_section(texts["flow"])
        assert "merge_strategy.py" in probe
        assert "--json-out /tmp/pi-cr-merge-strategy.json" in probe
        assert "stdout" in probe and "merge_strategy=" in probe and "basis=" in probe

    def test_pi_step_2_5_reads_message_first_line(self, texts):
        """Classification uses the merge commit message first line, never the
        truncated GraphQL headline field."""
        probe = self._probe_section(texts["flow"])
        assert re.search(r"mergeCommit\{\s*message\s*\}", probe)
        assert "messageHeadline" not in probe

    def test_pi_step_2_5_classification_and_threshold(self, texts):
        probe = self._probe_section(texts["flow"])
        assert "Merge pull request #" in probe  # merge bucket
        assert "(#N)" in probe  # squash bucket (trailing PR number)
        assert "rebase" in probe
        assert "ceil(0.8" in probe
        assert "仅完整轮执行" in probe

    def test_pi_step_2_5_failure_degrades_to_unknown(self, texts):
        probe = self._probe_section(texts["flow"])
        assert "probe-failed" in probe
        assert "exit 0" in probe

    # --- A2: Step 4 / Step 5 injection contract ---

    def test_pi_step4_input_package_carries_merge_form(self, texts):
        step4 = self._step4_section(texts["flow"])
        assert "{merge_strategy}" in step4
        assert "{pr_title}" in step4
        # Full command pinned: the REST endpoint returns the untruncated first
        # line, unlike `gh pr view --json commits` (70-char messageHeadline).
        assert (
            "gh api repos/<owner>/<repo>/pulls/<PR>/commits --jq "
            "'.[].commit.message | split(\"\\n\")[0]'" in step4
        )
        assert "--json commits" not in step4

    def test_pi_step5_validator_input_carries_merge_form(self, texts):
        step5 = self._section(texts["flow"], "## Step 5", "## Step 6")
        assert "{merge_strategy}" in step5
        assert "Step 2.5" in step5

    # --- A3: checker contract (both checkers, identical wording) ---

    @pytest.mark.parametrize("name", CHECKER_NAMES)
    def test_pi_checker_sections_carry_merge_form_contract(self, texts, name):
        section = self._named_section(texts["prompts"], name)
        for token in ("输入边界", "不得自行", "severity=low", "blocking: true", "{pr_title}"):
            assert token in section, f"{name} section missing {token!r}"

    # --- A4: validator branch ---

    def test_pi_validator_section_branches_on_merge_strategy(self, texts):
        section = self._named_section(texts["prompts"], "issue-validator")
        assert "merge_strategy" in section
        assert "squash" in section
        assert "valid: false" in section
        # Squash only invalidates branch-subject findings; PR-title findings
        # still go through the normal rule check (the title is the landing subject).
        assert "分支 commit subject" in section
        assert "PR 标题 type token" in section

    # --- A5: edge-cases class 7 ---

    def test_pi_edge_cases_gains_seventh_false_positive_class(self, texts):
        section = self._section(texts["edge"], "## 常见误报类型", "### 有效 issue 示例")
        items = re.findall(r"^\d+\. .+$", section, re.MULTILINE)
        assert len(items) == 7, f"expected 7 false-positive classes: {items}"
        assert "合并策略" in items[-1] or "merge strategy" in items[-1].lower()

    # --- A6: SKILL.md overview row + constraint ---

    def test_pi_skill_overview_lists_step_2_5(self, texts):
        assert "| Step 2.5 |" in texts["skill"]
        assert "references/flow.md#step-2-5" in texts["skill"]

    def test_pi_delta_rounds_carry_the_input_boundary(self, texts):
        delta = self._named_section(texts["prompts"], "delta-reviewer")
        assert "输入边界（#253）" in delta
        assert "不得" in delta and "元数据" in delta

    def test_pi_skill_constraint_pins_parent_injected_variable(self, texts):
        constraint = self._section(texts["skill"], "## 关键约束", "## 输出契约")
        assert "合并形态是父流程注入的变量" in constraint


# ---------------------------------------------------------------------------
# #326: CR convergence policy, runtime diff stats, advisory cap, fix discipline
# ---------------------------------------------------------------------------


class TestRuntimeDiffStats:
    """Issue #326: compress_diff --meta-file reports runtime_files & runtime_added_lines."""

    def test_pure_docs_and_tests_report_zero_runtime_changes(self, tmp_path):
        diff = (
            "diff --git a/skills/jfox-split/SKILL.md b/skills/jfox-split/SKILL.md\n"
            "--- a/skills/jfox-split/SKILL.md\n"
            "+++ b/skills/jfox-split/SKILL.md\n"
            "@@ -1,2 +1,4 @@\n"
            "+new doc line 1\n"
            "+new doc line 2\n"
            "diff --git a/tests/unit/test_split_skill_docs.py b/tests/unit/test_split_skill_docs.py\n"
            "--- a/tests/unit/test_split_skill_docs.py\n"
            "+++ b/tests/unit/test_split_skill_docs.py\n"
            "@@ -1,1 +1,3 @@\n"
            "+assert True\n"
            "+assert 1 == 1\n"
        )
        meta_path = tmp_path / "delta-meta.json"
        proc = _run(
            _script("compress_diff.py"), diff, "--filter-tests", "--meta-file", str(meta_path)
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["runtime_files"] == []
        assert meta["runtime_added_lines"] == 0

    def test_runtime_added_lines_excludes_headers_and_survives_truncation(self, tmp_path):
        added = "\n".join(f"+line_{i} = {i}" for i in range(25))
        diff = (
            "diff --git a/zima/core/scheduler.py b/zima/core/scheduler.py\n"
            "--- a/zima/core/scheduler.py\n"
            "+++ b/zima/core/scheduler.py\n"
            "@@ -1,2 +1,27 @@\n"
            f"{added}\n"
            "diff --git a/README.md b/README.md\n"
            "--- a/README.md\n"
            "+++ b/README.md\n"
            "@@ -1,1 +1,3 @@\n"
            "+doc line\n"
            "+doc line 2\n"
        )
        meta_path = tmp_path / "delta-meta.json"
        proc = _run(
            _script("compress_diff.py"),
            diff,
            "--filter-tests",
            "--max-len",
            "80",
            "--meta-file",
            str(meta_path),
        )
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["diff_truncated"] is True
        assert meta["runtime_files"] == ["zima/core/scheduler.py"]
        assert meta["runtime_added_lines"] == 25

    def test_deletion_only_runtime_and_rename_from_doc_to_runtime(self, tmp_path):
        diff = (
            "diff --git a/zima/old.py b/zima/old.py\n"
            "--- a/zima/old.py\n"
            "+++ b/zima/old.py\n"
            "@@ -1,3 +1,1 @@\n"
            "-removed_1()\n"
            "-removed_2()\n"
            "diff --git a/docs/draft.md b/zima/promoted.py\n"
            "--- a/docs/draft.md\n"
            "+++ b/zima/promoted.py\n"
            "@@ -1,1 +1,2 @@\n"
            "+def run(): pass\n"
        )
        meta_path = tmp_path / "delta-meta.json"
        proc = _run(_script("compress_diff.py"), diff, "--meta-file", str(meta_path))
        assert proc.returncode == 0
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        assert meta["runtime_files"] == ["zima/old.py", "zima/promoted.py"]
        assert meta["runtime_added_lines"] == 1


class TestConvergencePolicyAndAdvisoryCap:
    """Issue #326: Round decay, non-runtime stratification, advisory display cap, and doc gates."""

    def _meta(self, out: str) -> dict:
        start = out.index("<!-- pi-cr-meta")
        end = out.index("-->", start)
        return json.loads(out[start + len("<!-- pi-cr-meta") : end].strip())

    def test_round2_non_runtime_new_medium_auto_demotes_to_advisory(self):
        payload = {
            **ROUND2_INPUT,
            "round": 2,
            "issues": [],
            "unresolved_issues": [],
            "new_issues": [
                {
                    "id": "issue-10",
                    "description": "Edge case in markdown bash snippet",
                    "reason": "logic",
                    "file": "skills-recommend/pi/jfox-split/SKILL.md",
                    "lines": "256-260",
                    "severity": "medium",
                },
                {
                    "id": "issue-11",
                    "description": "Assertion token overlap in doc test",
                    "reason": "logic",
                    "file": "tests/unit/test_split_skill_docs.py",
                    "lines": "254-257",
                    "severity": "medium",
                },
            ],
        }
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["blocking_open_count"] == 0
        assert meta["blocking_new_count"] == 0
        assert meta["advisory_open_count"] == 2
        assert meta["advisory_new_count"] == 2
        assert all(item["blocking"] is False for item in meta["issues"])
        assert "No blocking issues remain" in part_b

    def test_round2_non_runtime_new_high_remains_blocking(self):
        payload = {
            **ROUND2_INPUT,
            "round": 2,
            "issues": [],
            "unresolved_issues": [],
            "new_issues": [
                {
                    "id": "issue-15",
                    "description": "Secret gate reads working tree instead of staged blob",
                    "reason": "security",
                    "file": "skills-recommend/pi/jfox-split/SKILL.md",
                    "lines": "272-278",
                    "severity": "high",
                }
            ],
        }
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        assert meta["blocking_open_count"] == 1
        assert meta["blocking_new_count"] == 1
        assert meta["issues"][0]["blocking"] is True

    def test_round3_runtime_new_medium_demotes_while_carried_and_high_block(self):
        payload = {
            **ROUND2_INPUT,
            "round": 3,
            "issues": [
                {
                    "id": "issue-1",
                    "description": "Unfixed round-1 medium bug",
                    "reason": "bug",
                    "file": "zima/cli.py",
                    "lines": "10-12",
                    "status": "open",
                    "first_round": 1,
                    "severity": "medium",
                },
                {
                    "id": "issue-2",
                    "description": "Round-3 runtime medium edge case",
                    "reason": "logic",
                    "file": "zima/cli.py",
                    "lines": "20-25",
                    "status": "open",
                    "first_round": 3,
                    "severity": "medium",
                },
                {
                    "id": "issue-3",
                    "description": "Round-3 runtime high regression",
                    "reason": "bug",
                    "file": "zima/cli.py",
                    "lines": "30-35",
                    "status": "open",
                    "first_round": 3,
                    "severity": "high",
                },
            ],
        }
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        by_id = {it["id"]: it for it in meta["issues"]}

        assert by_id["issue-1"]["blocking"] is True
        assert by_id["issue-2"]["blocking"] is False
        assert by_id["issue-3"]["blocking"] is True
        assert meta["blocking_open_count"] == 2
        assert meta["blocking_new_count"] == 1
        assert meta["advisory_open_count"] == 1
        assert meta["advisory_new_count"] == 1

    def test_advisory_display_cap_defaults_to_3_and_preserves_full_metadata(self):
        advisories = [
            {
                "id": f"adv-{i}",
                "description": f"Low advisory finding {i}",
                "reason": "logic",
                "file": f"src/f{i}.py",
                "lines": "1-2",
                "status": "open",
                "first_round": 1,
                "severity": "low",
            }
            for i in range(1, 6)
        ]
        payload = {**ROUND1_INPUT, "issues": advisories}
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["total_issues"] == 5
        assert meta["advisory_open_count"] == 5
        assert len(meta["issues"]) == 5
        assert "<summary>Advisory / non-blocking findings (5)</summary>" in part_b
        assert "Low advisory finding 3" in part_b
        assert "Low advisory finding 4" not in part_b
        assert "2 more advisory finding(s) omitted from display (preserved in metadata)" in part_b

        # --max-advisories 0 disables capping
        unlimited = _run_json(_script("build_review_body.py"), payload, "--max-advisories", "0")
        assert "Low advisory finding 5" in unlimited.split("-->", 1)[1]
        assert "omitted from display" not in unlimited

        # negative --max-advisories fails closed with exit 2
        bad = _run(_script("build_review_body.py"), json.dumps(payload), "--max-advisories", "-1")
        assert bad.returncode == 2
        assert "invalid max advisories" in bad.stderr

    def test_roundn_advisory_cap_applies_per_subsection_and_prioritizes_higher_severity(self):
        carried = [
            {
                "id": f"c-{i}",
                "description": f"Carried low {i}",
                "reason": "logic",
                "file": "src/a.py",
                "lines": f"{i}-{i+1}",
                "status": "open",
                "first_round": 1,
                "severity": "low",
            }
            for i in range(1, 5)
        ]
        new_items = [
            {
                "id": f"n-{i}",
                "description": f"New low {i}",
                "reason": "logic",
                "file": "src/b.py",
                "lines": f"{i}-{i+1}",
                "status": "open",
                "first_round": 3,
                "severity": "low",
            }
            for i in range(1, 5)
        ] + [
            {
                "id": "n-med",
                "description": "Demoted round-3 medium",
                "reason": "logic",
                "file": "src/b.py",
                "lines": "50-55",
                "status": "open",
                "first_round": 3,
                "severity": "medium",
            }
        ]
        payload = {
            **ROUND2_INPUT,
            "round": 3,
            "issues": carried + new_items,
        }
        out = _run_json(_script("build_review_body.py"), payload)
        meta = self._meta(out)
        part_b = out.split("-->", 1)[1]

        assert meta["advisory_open_count"] == 9
        assert meta["advisory_new_count"] == 5
        assert "<summary>Advisory / non-blocking findings (9)</summary>" in part_b
        assert "#### Carried from previous rounds (4)" in part_b
        assert "#### New this round (5)" in part_b
        assert "Demoted round-3 medium" in part_b
        assert "1 more advisory finding(s) omitted from display" in part_b
        assert "2 more advisory finding(s) omitted from display" in part_b

    def test_convergence_and_fix_discipline_documented_across_skills(self):
        flow = (SKILL_DIR / "references" / "flow.md").read_text(encoding="utf-8")
        delta = (SKILL_DIR / "references" / "delta-review.md").read_text(encoding="utf-8")
        monitor = (_REPO_ROOT / "pi" / "zima-pr-monitor" / "SKILL.md").read_text(encoding="utf-8")
        pi_driven = (_REPO_ROOT / "pi" / "github-issue-driven" / "SKILL.md").read_text(
            encoding="utf-8"
        )
        agy_driven = (
            _REPO_ROOT / "antigravity" / "skills" / "github-issue-driven" / "SKILL.md"
        ).read_text(encoding="utf-8")

        assert "Round 3+" in flow and "Round 2+" in flow and "max-advisories" in flow
        assert "runtime_files" in delta and "runtime_added_lines" in delta and "< 20" in delta
        assert (
            "修复纪律" in monitor
            and "禁止顺手批量修改 `advisory`" in monitor
            and "wontfix" in monitor
        )
        assert "不顺手批量修改 `advisory`" in pi_driven
        assert "不顺手批量修改 `advisory`" in agy_driven
