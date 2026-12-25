"""Contract gate for the Antigravity (`agy`) `github-code-review-batch` skill (issue #301).

Locks:
  1. External skill contracts (trigger phrases, 3-state Status enum,
     `<zima-review>` XML trailer, `gh` CLI path, Antigravity tool mapping,
     explicit read-only & non-interactive guardrails, zero Pi/machine residue).
  2. Pure unit tests & black-box subprocess tests for `scripts/run_cr_script.py`
     (SSOT dispatch to `pi/github-code-review-batch/scripts/`, automatic
     `agy-cr-meta` / `Generated with Antigravity` injection, allowlist & path
     traversal rejection, round-trip & cross-harness isolation).
  3. `examples/webhook/` Antigravity CR agent / workflow / pjob configs.
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from zima.models.agent import AgentConfig
from zima.models.pjob import PJobConfig
from zima.models.workflow import WorkflowConfig
from zima.review.parser import ReviewParser

_REPO_ROOT = Path(__file__).resolve().parents[2]
SKILL_ROOT = _REPO_ROOT / "antigravity" / "skills" / "github-code-review-batch"
DISPATCHER = SKILL_ROOT / "scripts" / "run_cr_script.py"
SHARED_SCRIPTS = _REPO_ROOT / "pi" / "github-code-review-batch" / "scripts"
WEBHOOK_DIR = _REPO_ROOT / "examples" / "webhook"

HEAD_SHA_A = "a" * 40
HEAD_SHA_B = "b" * 40

BANNED_LITERALS = ("deepseek-v4", "zai-coding-cn", "/home/elling")
PI_RESIDUE_TOKENS = (
    "pi-subagents",
    "workflowScript",
    "runs.all",
    "PI_CR_FAST_MODEL",
    "PI_CR_STRONG_MODEL",
    "modelScope",
    ".pi/settings.json",
    "/tmp/pi-cr",
    "/tmp/cc-cr",
)

ROUND1_INPUT = {
    "round": 1,
    "pr_number": 301,
    "head_sha": HEAD_SHA_A,
    "previous_head_sha": None,
    "repo_owner": "zhuxixi",
    "repo_name": "zima-blue-cli",
    "timestamp": "2026-12-14T15:00:00Z",
    "issues": [
        {
            "id": "issue-1",
            "description": "Missing guard on empty input",
            "reason": "bug",
            "file": "zima/example.py",
            "lines": "10-15",
            "status": "open",
            "first_round": 1,
            "severity": "high",
        },
        {
            "id": "issue-2",
            "description": "Minor style note",
            "reason": "AGENTS.md",
            "file": "zima/example.py",
            "lines": "20-22",
            "status": "open",
            "first_round": 1,
            "severity": "low",
        },
    ],
}


def _load_dispatcher():
    spec = importlib.util.spec_from_file_location("agy_run_cr_script", DISPATCHER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_dispatch(
    *args: str,
    stdin: str = "",
    env_override: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, str(DISPATCHER), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


class TestAntigravityCrSkillDocs:
    @pytest.fixture(scope="class")
    def skill_md(self) -> str:
        return (SKILL_ROOT / "SKILL.md").read_text(encoding="utf-8")

    @pytest.fixture(scope="class")
    def all_docs(self) -> dict[Path, str]:
        files = [SKILL_ROOT / "SKILL.md", *sorted((SKILL_ROOT / "references").glob("*.md"))]
        assert len(files) == 6
        return {path: path.read_text(encoding="utf-8") for path in files}

    def test_frontmatter(self, skill_md: str):
        assert skill_md.startswith("---\n")
        head = skill_md.split("---\n", 2)[1]
        assert "name: github-code-review-batch" in head
        assert "description:" in head

    @pytest.mark.parametrize(
        "phrase", ["batch review pr", "review pr batch", "scheduled review pr"]
    )
    def test_trigger_phrases_preserved(self, skill_md: str, phrase: str):
        assert phrase in skill_md

    @pytest.mark.parametrize("status", ["NEEDS_FIX", "PASS", "NO_NEW_COMMITS"])
    def test_status_enum_documented(self, skill_md: str, status: str):
        assert status in skill_md

    def test_core_contracts_and_antigravity_tool_mapping(self, skill_md: str):
        for token in (
            "<zima-review>",
            "gh pr",
            "agy-cr-meta",
            "Generated with Antigravity",
            "run_command",
            "read_file",
            "write_file",
            "edit_file",
            "ask_question",
            "run_cr_script.py",
        ):
            assert token in skill_md, f"missing contract token {token!r} in SKILL.md"

    def test_two_phase_claude_checker_preserved(self):
        prompts = (SKILL_ROOT / "references" / "subagent-prompts.md").read_text(encoding="utf-8")
        assert "阶段 1：显式规则违反" in prompts
        assert "阶段 2：隐含约定与反模式" in prompts
        assert "claude-checker-1" not in prompts
        assert "claude-checker-2" not in prompts

    def test_zero_pi_environment_residue_and_banned_literals(self, all_docs: dict[Path, str]):
        for path, text in all_docs.items():
            for token in PI_RESIDUE_TOKENS:
                assert token not in text, f"Pi residue {token!r} found in {path}"
            for banned in BANNED_LITERALS:
                assert banned not in text, f"Banned literal {banned!r} found in {path}"

    def test_output_examples_use_agy_markers_only(self):
        examples = (SKILL_ROOT / "references" / "output-examples.md").read_text(encoding="utf-8")
        assert "<!-- agy-cr-meta" in examples
        assert "Generated with Antigravity" in examples
        assert "pi-cr-meta" not in examples
        assert "pi-coding-agent" not in examples

    def test_agy_docs_carry_convergence_policy_and_delta_gate(self):
        flow = (SKILL_ROOT / "references" / "flow.md").read_text(encoding="utf-8")
        delta = (SKILL_ROOT / "references" / "delta-review.md").read_text(encoding="utf-8")
        assert "Round 3+" in flow and "Round 2+" in flow
        assert "runtime_files" in delta and "runtime_added_lines" in delta and "< 20" in delta


class TestRunCrScriptUnit:
    def test_resolve_scripts_dir_default_matches_shared_dir(self):
        mod = _load_dispatcher()
        resolved = mod.resolve_scripts_dir(env={})
        assert resolved == SHARED_SCRIPTS

    def test_resolve_scripts_dir_env_override(self, tmp_path: Path):
        mod = _load_dispatcher()
        resolved = mod.resolve_scripts_dir(env={"ZIMA_CR_SCRIPTS_DIR": str(tmp_path)})
        assert resolved == tmp_path

    def test_resolve_scripts_dir_shallow_anchor_raises(self):
        mod = _load_dispatcher()
        with pytest.raises(ValueError, match="ZIMA_CR_SCRIPTS_DIR"):
            mod.resolve_scripts_dir(env={}, anchor=Path("/a/b.py"))

    @pytest.mark.parametrize(
        "script_name",
        ["build_review_body.py", "parse_metadata.py", "trivial_check.py"],
    )
    def test_injects_agy_markers_for_marker_scripts(self, script_name: str):
        mod = _load_dispatcher()
        cmd = mod.build_target_command(script_name, ["--report"], SHARED_SCRIPTS, "py")
        assert cmd == [
            "py",
            str(SHARED_SCRIPTS / script_name),
            "--meta-prefix",
            "agy-cr-meta",
            "--bot-marker",
            "Generated with Antigravity",
            "--report",
        ]

    def test_skips_duplicate_marker_flags_both_forms(self):
        mod = _load_dispatcher()
        cmd = mod.build_target_command(
            "parse_metadata.py",
            ["--meta-prefix=custom-meta", "--bot-marker", "Custom Bot"],
            SHARED_SCRIPTS,
            "py",
        )
        assert cmd.count("--meta-prefix") == 0
        assert "--meta-prefix=custom-meta" in cmd
        assert cmd.count("--bot-marker") == 1

    def test_double_dash_stops_flag_scan_and_help_skips_injection(self):
        mod = _load_dispatcher()
        cmd_help = mod.build_target_command("trivial_check.py", ["--help"], SHARED_SCRIPTS, "py")
        assert cmd_help == ["py", str(SHARED_SCRIPTS / "trivial_check.py"), "--help"]

        cmd_dd = mod.build_target_command(
            "trivial_check.py", ["--", "--meta-prefix"], SHARED_SCRIPTS, "py"
        )
        assert "--meta-prefix" in cmd_dd[:4]

    @pytest.mark.parametrize(
        "script_name",
        [
            "apply_suppressions.py",
            "compress_diff.py",
            "match_committer_response.py",
            "merge_strategy.py",
            "render_status_report.py",
            "run_tool_layer.py",
        ],
    )
    def test_no_marker_injection_for_agnostic_scripts(self, script_name: str):
        mod = _load_dispatcher()
        cmd = mod.build_target_command(script_name, ["--flag", "v"], SHARED_SCRIPTS, "py")
        assert cmd == ["py", str(SHARED_SCRIPTS / script_name), "--flag", "v"]

    @pytest.mark.parametrize(
        "bad_name",
        [
            "",
            "issue_policy.py",
            "../parse_metadata.py",
            "sub/parse_metadata.py",
            "unknown.py",
        ],
    )
    def test_rejects_disallowed_or_traversal_script_names(self, bad_name: str):
        mod = _load_dispatcher()
        with pytest.raises(ValueError, match="unsupported script"):
            mod.build_target_command(bad_name, [], SHARED_SCRIPTS)


class TestRunCrScriptBlackBox:
    def test_build_then_parse_round_trip_with_agy_markers(self):
        built = _run_dispatch("build_review_body.py", stdin=json.dumps(ROUND1_INPUT))
        assert built.returncode == 0, built.stderr
        body = built.stdout
        assert "<!-- agy-cr-meta\n" in body
        assert "Generated with Antigravity" in body
        assert "pi-cr-meta" not in body
        assert "pi-coding-agent" not in body

        reviews = {"reviews": [{"body": body, "submittedAt": "2026-12-14T15:01:00Z"}]}
        parsed_proc = _run_dispatch("parse_metadata.py", stdin=json.dumps(reviews))
        assert parsed_proc.returncode == 0, parsed_proc.stderr
        parsed = json.loads(parsed_proc.stdout)
        assert parsed["round"] == 1
        assert parsed["pr_number"] == 301
        assert parsed["blocking_open_count"] == 1
        assert parsed["advisory_open_count"] == 1

    def test_parse_ignores_newer_pi_cc_and_kimi_reviews(self):
        agy_body = _run_dispatch("build_review_body.py", stdin=json.dumps(ROUND1_INPUT)).stdout
        reviews = {
            "reviews": [
                {
                    "body": (
                        f"<!-- pi-cr-meta\n{json.dumps({'round': 9, 'head_sha': HEAD_SHA_B})}\n-->\n"
                        "🤖 Generated with pi-coding-agent\n"
                    ),
                    "submittedAt": "2026-12-14T16:00:00Z",
                },
                {
                    "body": (
                        f"<!-- cc-cr-meta\n{json.dumps({'round': 8, 'head_sha': HEAD_SHA_B})}\n-->\n"
                        "🤖 Generated with Claude Code\n"
                    ),
                    "submittedAt": "2026-12-14T15:59:00Z",
                },
                {
                    "body": (
                        f"<!-- kimi-cr-meta\n{json.dumps({'round': 7, 'head_sha': HEAD_SHA_B})}\n-->\n"
                        "Generated with Kimi\n"
                    ),
                    "submittedAt": "2026-12-14T15:58:00Z",
                },
                {
                    "body": agy_body,
                    "submittedAt": "2026-12-14T15:00:00Z",
                },
            ]
        }
        proc = _run_dispatch("parse_metadata.py", stdin=json.dumps(reviews))
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        assert parsed["round"] == 1
        assert parsed["head_sha"] == HEAD_SHA_A

    def test_render_status_report_emits_parseable_zima_review_xml(self):
        payload = {
            "pr_number": 301,
            "round": 1,
            "head_sha": HEAD_SHA_A,
            "previous_head_sha": None,
            "open_count": 1,
            "new_count": 1,
            "unresolved_count": 0,
            "resolved_count": 0,
            "acknowledged_count": 0,
            "blocking_open_count": 0,
            "blocking_new_count": 0,
            "advisory_open_count": 1,
            "advisory_new_count": 1,
            "critical_count": 0,
            "status": "PASS",
        }
        proc = _run_dispatch("render_status_report.py", stdin=json.dumps(payload))
        assert proc.returncode == 0, proc.stderr
        assert "Status: PASS" in proc.stdout
        review = ReviewParser.parse(proc.stdout)
        assert review.verdict == "approved"

    def test_run_tool_layer_files_smoke(self, tmp_path: Path):
        proc = _run_dispatch(
            "run_tool_layer.py",
            stdin=json.dumps({"repo_root": str(tmp_path), "changed_files": []}),
        )
        assert proc.returncode == 0, proc.stderr
        parsed = json.loads(proc.stdout)
        assert isinstance(parsed, list)

    def test_passthrough_help_flags_not_intercepted(self):
        proc = _run_dispatch("trivial_check.py", "--help")
        assert proc.returncode == 0, proc.stderr
        assert "--report" in proc.stdout
        assert "--meta-prefix" in proc.stdout

        proc_ms = _run_dispatch("merge_strategy.py", "--help")
        assert proc_ms.returncode == 0, proc_ms.stderr
        assert "--json-out" in proc_ms.stdout

    def test_missing_shared_dir_and_bad_args_exit_2(self, tmp_path: Path):
        missing = _run_dispatch(
            "parse_metadata.py",
            stdin="{}",
            env_override={"ZIMA_CR_SCRIPTS_DIR": str(tmp_path / "does-not-exist")},
        )
        assert missing.returncode == 2
        assert "run_cr_script:" in missing.stderr
        assert "ZIMA_CR_SCRIPTS_DIR" in missing.stderr

        no_args = _run_dispatch()
        assert no_args.returncode == 2
        assert "run_cr_script:" in no_args.stderr

        bad_script = _run_dispatch("../evil.py")
        assert bad_script.returncode == 2
        assert "run_cr_script:" in bad_script.stderr

    def test_agy_dispatch_enforces_round_decay_and_max_advisories_passthrough(self):
        payload = {
            "round": 2,
            "pr_number": 326,
            "head_sha": HEAD_SHA_B,
            "previous_head_sha": HEAD_SHA_A,
            "repo_owner": "zhuxixi",
            "repo_name": "zima-blue-cli",
            "timestamp": "2026-12-25T16:00:00Z",
            "issues": [
                {
                    "id": f"doc-{i}",
                    "description": f"Doc medium {i}",
                    "reason": "logic",
                    "file": "docs/guide.md",
                    "lines": f"{i}-{i+1}",
                    "status": "open",
                    "first_round": 2,
                    "severity": "medium",
                }
                for i in range(1, 5)
            ],
        }
        proc = _run_dispatch("build_review_body.py", stdin=json.dumps(payload))
        assert proc.returncode == 0, proc.stderr
        assert "<!-- agy-cr-meta\n" in proc.stdout
        assert "Generated with Antigravity" in proc.stdout
        meta = json.loads(proc.stdout.split("<!-- agy-cr-meta\n", 1)[1].split("\n-->", 1)[0])
        assert meta["blocking_open_count"] == 0
        assert meta["advisory_open_count"] == 4
        assert "1 more advisory finding(s) omitted from display" in proc.stdout

        unlimited = _run_dispatch(
            "build_review_body.py", "--max-advisories", "0", stdin=json.dumps(payload)
        )
        assert unlimited.returncode == 0, unlimited.stderr
        assert "Doc medium 4" in unlimited.stdout
        assert "omitted from display" not in unlimited.stdout


class TestAgyWebhookExamples:
    def test_agy_agent_workflow_pjob_models_and_command(self):
        agent_data = yaml.safe_load((WEBHOOK_DIR / "agents" / "agy.yaml").read_text("utf-8"))
        workflow_data = yaml.safe_load(
            (WEBHOOK_DIR / "workflows" / "cr-agy.yaml").read_text("utf-8")
        )
        pjob_data = yaml.safe_load((WEBHOOK_DIR / "pjobs" / "agy-cr.yaml").read_text("utf-8"))

        agent = AgentConfig.from_dict(agent_data)
        workflow = WorkflowConfig.from_dict(workflow_data)
        pjob = PJobConfig.from_dict(pjob_data)

        assert agent.validate() == []
        assert workflow.validate() == []
        assert pjob.validate() == []

        cmd = agent.build_command()
        assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "plan"
        assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "text"
        assert "--agent" not in cmd

        assert "batch review pr" in workflow.template
        assert "<zima-review>" in workflow.template
        assert "{{ pr_number }}" in workflow.template

        assert pjob.spec.actions is not None
        assert len(pjob.spec.actions.pre_exec) == 1
        assert pjob.spec.actions.pre_exec[0].type == "scan_pr"
        assert len(pjob.spec.actions.post_exec) == 2
        assert all(a.require_review for a in pjob.spec.actions.post_exec)

        readme = (_REPO_ROOT / "antigravity" / "README.md").read_text("utf-8")
        for token in ("github-code-review-batch", "agy-cr-meta", "run_cr_script.py"):
            assert token in readme, f"missing {token!r} in antigravity/README.md"

        changelog = (_REPO_ROOT / "CHANGELOG.md").read_text("utf-8")
        assert "#301" in changelog

        for path in (
            WEBHOOK_DIR / "agents" / "agy.yaml",
            WEBHOOK_DIR / "workflows" / "cr-agy.yaml",
            WEBHOOK_DIR / "pjobs" / "agy-cr.yaml",
        ):
            text = path.read_text("utf-8")
            for banned in BANNED_LITERALS:
                assert banned not in text, f"Banned literal {banned!r} found in {path}"
