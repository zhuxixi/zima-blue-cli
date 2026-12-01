"""Unit gate for the spec-cross-review candidate picker (issue #284).

Pure-function seams are tested without IO, credentials, or real settings.
"""

from __future__ import annotations

import importlib.util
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
            ("prov/model", "prov/MODEL", False),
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
