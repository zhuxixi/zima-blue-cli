"""Unit gate for the spec-cross-review candidate picker (issue #284).

Pure-function seams are tested without IO, credentials, or real settings.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = _REPO_ROOT / "pi" / "spec-cross-review" / "scripts" / "pick_reviewer_model.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("pick_reviewer_model", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def pick():
    return _load_module()


class TestModelRef:
    """A3: ref parsing and the heterogeneity-side normalization."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        (
            ("prov/model-x", ("prov", "model-x")),
            ("prov/model-x:max", ("prov", "model-x")),
            ("prov/model-x:high", ("prov", "model-x")),
            ("  prov/model-x  ", ("prov", "model-x")),
            ("bare-id", ("", "bare-id")),
            ("prov/model-x:notalevel", ("prov", "model-x:notalevel")),
            ("", ("", "")),
        ),
    )
    def test_parse_model_ref(self, pick, raw, expected):
        assert pick.parse_model_ref(raw) == expected

    @pytest.mark.parametrize(
        ("seg", "expected"),
        (
            ("GLM-5.3", "glm-5-3"),
            ("k3.1_pro", "k3-1-pro"),
            ("--a--b--", "a-b"),
            ("Plain", "plain"),
        ),
    )
    def test_normalize_segment(self, pick, seg, expected):
        assert pick.normalize_segment(seg) == expected

    @pytest.mark.parametrize(
        ("seg", "expected"),
        (
            ("model-20251001", "model"),
            ("model-2025-10-01", "model"),
            ("model-1899-01-01", "model-1899-01-01"),
            ("model-2025-13-01", "model-2025-13-01"),
            ("model-2025-01-32", "model-2025-01-32"),
            ("model", "model"),
        ),
    )
    def test_strip_date_stamp(self, pick, seg, expected):
        assert pick.strip_date_stamp(seg) == expected

    def test_canonical_segment_collapses_variants(self, pick):
        assert pick.canonical_segment("GLM-5.3-20251001") == pick.canonical_segment("glm-5-3")


class TestGlob:
    """A2: the two matchers must not share an implementation."""

    @pytest.mark.parametrize(
        ("pattern", "text", "expected"),
        (
            ("prov/glm-5.3", "prov/glm-5.3", True),
            ("prov/glm-5.3", "prov/glm-5-3", False),
            ("prov/*", "prov/anything", True),
            ("prov/*", "other/anything", False),
            ("PROV/GLM-5.3", "prov/glm-5.3", True),
            ("*", "prov/anything", True),
            ("prov/a?b", "prov/ab", True),
            ("prov/a?b", "prov/b", True),
            ("prov/a?b", "prov/aXb", False),
        ),
    )
    def test_glob_match_scope(self, pick, pattern, text, expected):
        assert pick.glob_match_scope(pattern, text) is expected

    @pytest.mark.parametrize(
        ("pattern", "text", "expected"),
        (
            ("prov/*", "prov/model", True),
            ("prov/*", "prov/nested/model", False),
            ("prov/model", "prov/MODEL", True),
            ("PROV/*", "prov/model", True),
            ("model", "model", True),
        ),
    )
    def test_glob_match_scoped(self, pick, pattern, text, expected):
        assert pick.glob_match_scoped(pattern, text) is expected

    @pytest.mark.parametrize(
        ("pattern", "expected"),
        (
            ("prov/*", False),
            ("prov/model", False),
            ("prov/a?b", True),
            ("prov/[ab]", True),
            ("prov/{a,b}", True),
            ("prov/**", True),
            ("prov/!(a)", True),
            ("prov/+(a)", True),
            ("prov/@(a)", True),
            ("prov/a|b", True),
        ),
    )
    def test_unsupported_minimatch_meta(self, pick, pattern, expected):
        assert pick.has_unsupported_minimatch_meta(pattern) is expected


class TestAllow:
    """A1: reserved-literal expansion, scoped rebuild, project-over-user."""

    def test_expand_inherit(self, pick):
        assert pick.expand_allow(["inherit"], "p/m", []) == ["p/m"]

    def test_expand_scoped_non_empty(self, pick):
        assert pick.expand_allow(["scoped"], "p/m", ["p/m", "q/n"]) == ["p/m", "q/n"]

    def test_expand_scoped_empty_degrades_to_inherit(self, pick):
        assert pick.expand_allow(["scoped"], "p/m", []) == ["p/m"]

    def test_expand_keeps_literal_when_parent_missing(self, pick):
        assert pick.expand_allow(["scoped"], "", []) == ["scoped"]
        assert pick.expand_allow(["inherit"], "", []) == ["inherit"]

    def test_expand_passes_through_globs(self, pick):
        assert pick.expand_allow(["p/*", "q/n"], "p/m", []) == ["p/*", "q/n"]

    def test_resolve_scoped_qualified_and_bare(self, pick):
        ids = ["p/a", "p/b", "q/a"]
        assert pick.resolve_scoped_ids(["p/a", "a"], ids) == (["p/a", "q/a"], False)

    def test_resolve_scoped_case_insensitive(self, pick):
        """minimatch runs with `nocase: true` (model-resolver.js:268-269)."""
        assert pick.resolve_scoped_ids(["PROV/*"], ["prov/model", "other/model"]) == (
            ["prov/model"],
            False,
        )

    def test_resolve_scoped_dual_arm_bare_pattern_hits_slashy_leaf(self, pick):
        """Every pattern is tried against BOTH arms, not one chosen by `/`.

        model-resolver.js:268-269 matches `provider/id` OR the bare id, so a
        bare pattern hits the leaf of an openrouter-style id that contains `/`.
        """
        assert pick.resolve_scoped_ids(["openai/*"], ["prov/openai/gpt-x"]) == (
            ["prov/openai/gpt-x"],
            False,
        )

    def test_resolve_scoped_qualified_pattern_still_hits_full_id(self, pick):
        assert pick.resolve_scoped_ids(["prov/openai/*"], ["prov/openai/gpt-x"]) == (
            ["prov/openai/gpt-x"],
            False,
        )

    def test_resolve_scoped_strips_thinking_suffix(self, pick):
        assert pick.resolve_scoped_ids(["p/*:high"], ["p/a", "q/b"]) == (["p/a"], False)

    def test_resolve_scoped_star_does_not_cross_slash(self, pick):
        assert pick.resolve_scoped_ids(["p/*"], ["p/a", "p/nested/a"]) == (["p/a"], False)

    def test_resolve_scoped_empty(self, pick):
        assert pick.resolve_scoped_ids([], ["p/a"]) == ([], False)
        assert pick.resolve_scoped_ids(["zzz/none"], ["p/a"]) == ([], False)

    def test_resolve_scoped_unsupported_meta(self, pick):
        ids, unsupported = pick.resolve_scoped_ids(["p/a?b"], ["p/ab"])
        assert unsupported is True and ids == []

    def test_effective_scope_project_replaces_user(self, pick):
        user = {"subagents": {"modelScope": {"enforce": True, "allow": ["p/*"]}}}
        project = {"subagents": {"modelScope": {"enforce": True, "allow": ["q/*"]}}}
        scope, source = pick.effective_scope(user, project)
        assert scope == {"enforce": True, "allow": ["q/*"]}
        assert source == "project"

    def test_effective_scope_falls_back_to_user(self, pick):
        user = {"subagents": {"modelScope": {"enforce": True, "allow": ["p/*"]}}}
        scope, source = pick.effective_scope(user, {"subagents": {}})
        assert scope == {"enforce": True, "allow": ["p/*"]}
        assert source == "user"

    def test_effective_scope_absent(self, pick):
        assert pick.effective_scope({}, None) == (None, "(unenforced)")


class TestHeterogeneity:
    """A3: provider AND id must both differ, against both drafter records."""

    def test_same_provider_excluded(self, pick):
        assert pick.is_heterogeneous("p/other", ["p/m"]) is False

    def test_same_id_other_provider_excluded(self, pick):
        assert pick.is_heterogeneous("q/m", ["p/m"]) is False

    def test_true_heterogeneous(self, pick):
        assert pick.is_heterogeneous("q/n", ["p/m"]) is True

    def test_normalized_variants_are_same_model(self, pick):
        assert pick.is_heterogeneous("q/GLM-5-3", ["p/glm-5.3"]) is False
        assert pick.is_heterogeneous("q/glm-5.3-20251001", ["p/glm-5.3"]) is False

    def test_both_drafter_records_checked(self, pick):
        assert pick.is_heterogeneous("q/n", ["p/m", "q/z"]) is False
        assert pick.is_heterogeneous("r/z", ["p/m", "q/z"]) is False
        assert pick.is_heterogeneous("r/w", ["p/m", "q/z"]) is True


class TestMaxSupport:
    """A4: only a non-null, non-empty `max` mapping counts."""

    @pytest.mark.parametrize(
        ("entry", "expected"),
        (
            ({"thinkingLevelMap": {"max": "max"}}, True),
            ({"thinkingLevelMap": {"max": None}}, False),
            ({"thinkingLevelMap": {"max": ""}}, False),
            ({"thinkingLevelMap": {}}, False),
            ({"thinkingLevelMap": None}, False),
            ({}, False),
        ),
    )
    def test_supports_max(self, pick, entry, expected):
        assert pick.supports_max(entry) is expected


class TestRank:
    """A5: cost ascending, tie by full id, unknown cost last, zero is valid."""

    def _entry(self, full_id, cost_in=None, cost_out=None):
        entry = {"provider": full_id.split("/")[0], "id": full_id.split("/")[1]}
        if cost_in is not None and cost_out is not None:
            entry["cost"] = {"input": cost_in, "output": cost_out}
        return entry

    def test_cost_ascending_then_id(self, pick):
        entries = [
            self._entry("p/b", 1.0, 1.0),
            self._entry("p/a", 1.0, 1.0),
            self._entry("p/zero", 0, 0),
            self._entry("p/unknown"),
        ]
        ranked = pick.rank_candidates(entries, 3)
        assert [r["model"] for r in ranked] == ["p/zero", "p/a", "p/b"]
        assert ranked[0]["costSum"] == 0

    def test_unknown_cost_sorts_last(self, pick):
        ranked = pick.rank_candidates([self._entry("p/unknown"), self._entry("p/a", 9, 9)], 5)
        assert [r["model"] for r in ranked] == ["p/a", "p/unknown"]
        assert ranked[1]["costSum"] is None

    def test_limit_truncates(self, pick):
        entries = [self._entry(f"p/m{i}", i, i) for i in range(5)]
        assert len(pick.rank_candidates(entries, 3)) == 3


def _registry():
    """Sanitized live-registry fixture: thinkingLevelMap taken from LIVE registry."""

    def entry(provider, model_id, cost_in, cost_out, max_level="max"):
        return {
            "provider": provider,
            "id": model_id,
            "cost": {"input": cost_in, "output": cost_out},
            "contextWindow": 1000000,
            "thinkingLevelMap": {"high": "high", "max": max_level},
        }

    return [
        entry("p", "drafter", 1.4, 4.4),
        entry("p", "drafter-flash", 0.15, 0.5),
        entry("p", "sibling", 0, 0),
        entry("d", "flash", 0.3, 1.2),
        entry("k", "pro", 2, 10),
        entry("q", "plan", 0, 0),
    ]


SCOPE_SCOPED = {"enforce": True, "strict": True, "allow": ["scoped"]}
ENABLED = ["p/drafter", "p/drafter-flash", "p/sibling", "d/flash", "k/pro", "q/plan"]


class TestEndToEnd:
    """A7: collision fixture yields three candidates, cheapest first."""

    def test_collision_three_candidates_cost_order(self, pick):
        result = pick.pick_candidates(
            registry=_registry(),
            scope=SCOPE_SCOPED,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter", "p/drafter"],
            parent_model="p/drafter",
            enabled_models=ENABLED,
            limit=3,
        )
        assert result["status"] == "ok"
        assert [c["model"] for c in result["candidates"]] == ["q/plan", "d/flash", "k/pro"]
        assert result["candidates"][0]["costSum"] == 0

    def test_unenforced_scope_uses_whole_registry(self, pick):
        result = pick.pick_candidates(
            registry=_registry(),
            scope=None,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter"],
            parent_model="p/drafter",
            enabled_models=[],
            limit=3,
        )
        assert result["status"] == "ok"
        assert result["allowSource"] == "(unenforced)"

    def test_agent_allow_is_second_gate(self, pick):
        scope = {
            "enforce": True,
            "allow": ["scoped"],
            "agents": {"spec-reviewer": {"allow": ["d/*"]}},
        }
        result = pick.pick_candidates(
            registry=_registry(),
            scope=scope,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter"],
            parent_model="p/drafter",
            enabled_models=ENABLED,
            limit=3,
        )
        assert [c["model"] for c in result["candidates"]] == ["d/flash"]

    def test_agent_gate_independent_of_global_enforce(self, pick):
        """pi pushes the agent scope even when the global scope is unenforced."""
        scope = {
            "allow": ["scoped"],
            "enforce": False,
            "agents": {"spec-reviewer": {"enforce": True, "allow": ["d/*"]}},
        }
        result = pick.pick_candidates(
            registry=_registry(),
            scope=scope,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter"],
            parent_model="p/drafter",
            enabled_models=ENABLED,
            limit=3,
        )
        assert result["status"] == "ok"
        assert [c["model"] for c in result["candidates"]] == ["d/flash"]
        assert result["allowEffective"] == []

    def test_no_max_support_excluded(self, pick):
        registry = _registry()
        for entry in registry:
            if entry["id"] == "plan":
                entry["thinkingLevelMap"]["max"] = None
        result = pick.pick_candidates(
            registry=registry,
            scope=SCOPE_SCOPED,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter"],
            parent_model="p/drafter",
            enabled_models=ENABLED,
            limit=3,
        )
        assert [c["model"] for c in result["candidates"]] == ["d/flash", "k/pro"]

    def test_agent_scoped_empty_degrades_to_inherit(self, pick):
        """Agent-only `["scoped"]` with an empty scoped set degrades to inherit.

        The global gate can be a plain glob (`["*"]`); when the active
        spec-reviewer gate is `["scoped"]` and the scoped set is empty, the
        agent gate degrades to the parent model and the empty result must
        carry `scoped-degraded-to-inherit`, not `no-heterogeneous-candidate`.
        """
        scope = {
            "enforce": True,
            "allow": ["*"],
            "agents": {"spec-reviewer": {"enforce": True, "allow": ["scoped"]}},
        }
        result = pick.pick_candidates(
            registry=_registry(),
            scope=scope,
            agent_name="spec-reviewer",
            drafter_refs=["p/drafter", "p/drafter"],
            parent_model="p/drafter",
            enabled_models=[],
            limit=3,
        )
        assert result["status"] == "empty"
        assert result["reason"] == "scoped-degraded-to-inherit"


class TestCli:
    """A6: all nine reason codes, one example each; exit codes per contract."""

    def _run(
        self,
        tmp_path,
        registry=None,
        settings=None,
        project=None,
        selected="p/drafter",
        physical="p/drafter",
        parent="p/drafter",
        write_settings=True,
    ):
        reg_path = tmp_path / "registry.json"
        reg_path.write_text(json.dumps(_registry() if registry is None else registry))
        set_path = tmp_path / "settings.json"
        if write_settings:
            set_path.write_text(
                json.dumps(
                    {
                        "subagents": {"modelScope": SCOPE_SCOPED, "agentOverrides": {}},
                        "enabledModels": ENABLED,
                    }
                    if settings is None
                    else settings
                )
            )
        argv = [
            str(SCRIPT),
            "--registry",
            str(reg_path),
            "--settings",
            str(set_path),
            "--drafter-selected",
            selected,
            "--drafter-physical",
            physical,
            "--parent-model",
            parent,
        ]
        if project is not None:
            proj_path = tmp_path / "project.json"
            proj_path.write_text(json.dumps(project))
            argv += ["--project-settings", str(proj_path)]
        proc = subprocess.run([sys.executable, *argv], capture_output=True, text=True)
        return proc

    def _payload(self, proc):
        assert proc.returncode == 0, proc.stderr
        return json.loads(proc.stdout)

    def test_ok(self, tmp_path):
        payload = self._payload(self._run(tmp_path))
        assert payload["status"] == "ok" and payload["reason"] == "ok"

    def test_no_heterogeneous_candidate(self, tmp_path):
        payload = self._payload(self._run(tmp_path, registry=[_registry()[0]]))
        assert (payload["status"], payload["reason"]) == ("empty", "no-heterogeneous-candidate")

    def test_scoped_degraded_to_inherit(self, tmp_path):
        settings = {"subagents": {"modelScope": SCOPE_SCOPED}, "enabledModels": []}
        payload = self._payload(self._run(tmp_path, settings=settings))
        assert (payload["status"], payload["reason"]) == ("empty", "scoped-degraded-to-inherit")

    def test_registry_unavailable(self, tmp_path):
        payload = self._payload(self._run(tmp_path, registry=[]))
        assert (payload["status"], payload["reason"]) == ("unprovable", "registry-unavailable")

    def test_settings_unlocatable(self, tmp_path):
        proc = self._run(tmp_path, write_settings=False)
        assert proc.returncode == 0
        assert json.loads(proc.stdout)["reason"] == "settings-unlocatable"

    def test_settings_unreadable(self, tmp_path):
        (tmp_path / "settings.json").write_text("{not json")
        proc = self._run(tmp_path, write_settings=False)
        assert json.loads(proc.stdout)["reason"] == "settings-unreadable"

    def test_parent_model_missing(self, tmp_path):
        payload = self._payload(self._run(tmp_path, parent=""))
        assert (payload["status"], payload["reason"]) == ("unprovable", "parent-model-missing")

    def test_drafter_record_missing(self, tmp_path):
        payload = self._payload(self._run(tmp_path, selected=""))
        assert (payload["status"], payload["reason"]) == ("unprovable", "drafter-record-missing")

    def test_scoped_pattern_unsupported(self, tmp_path):
        settings = {"subagents": {"modelScope": SCOPE_SCOPED}, "enabledModels": ["p/a?b"]}
        payload = self._payload(self._run(tmp_path, settings=settings))
        assert (payload["status"], payload["reason"]) == (
            "unprovable",
            "scoped-pattern-unsupported",
        )

    def test_bad_args_nonzero_exit(self, tmp_path):
        proc = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True)
        assert proc.returncode != 0

    def test_allow_source_is_user_settings_path(self, tmp_path):
        payload = self._payload(self._run(tmp_path))
        assert payload["allowSource"] == str(tmp_path / "settings.json")

    def test_allow_source_is_project_settings_path(self, tmp_path):
        project = {"subagents": {"modelScope": SCOPE_SCOPED}}
        payload = self._payload(self._run(tmp_path, project=project))
        assert payload["allowSource"] == str(tmp_path / "project.json")

    def test_allow_source_unenforced_without_scope(self, tmp_path):
        settings = {"enabledModels": ENABLED}
        payload = self._payload(self._run(tmp_path, settings=settings))
        assert payload["allowSource"] == "(unenforced)"
