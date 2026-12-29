"""Unit tests for scripts/release.py, release_helper wrapper, and CI fast-track contract (#364)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
RELEASE_SCRIPT = PROJECT_ROOT / "scripts" / "release.py"
LEGACY_HELPER = PROJECT_ROOT / ".claude" / "skills" / "release" / "release_helper.py"

_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "tester",
    "GIT_AUTHOR_EMAIL": "tester@example.com",
    "GIT_COMMITTER_NAME": "tester",
    "GIT_COMMITTER_EMAIL": "tester@example.com",
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_release_module():
    return _load_module("zima_release_script", RELEASE_SCRIPT)


def _init_mini_repo(tmp_path: Path, version: str = "0.11.0") -> None:
    subprocess.run(["git", "init", "-q"], cwd=str(tmp_path), check=True, env=_GIT_ENV)
    subprocess.run(["git", "config", "user.name", "tester"], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "config", "user.email", "tester@example.com"], cwd=str(tmp_path), check=True
    )
    (tmp_path / "pyproject.toml").write_text(
        f'[project]\nname = "zima-blue-cli"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    (tmp_path / "CHANGELOG.md").write_text(
        f"# Changelog\n\n## [{version}] - 2026-12-26\n\n### Features\n\n- init (#1)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", "chore: init (#1)"],
        cwd=str(tmp_path),
        check=True,
        env=_GIT_ENV,
    )
    subprocess.run(["git", "tag", f"v{version}"], cwd=str(tmp_path), check=True)


def _commit_file(tmp_path: Path, filename: str, content: str, message: str) -> str:
    path = tmp_path / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    subprocess.run(["git", "add", filename], cwd=str(tmp_path), check=True)
    subprocess.run(
        ["git", "commit", "-q", "-m", message],
        cwd=str(tmp_path),
        check=True,
        env=_GIT_ENV,
    )
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return sha.stdout.strip()


class TestVersionCalculation:
    """Semver bump calculation (`auto`/`patch`/`minor`/`major`/`X.Y.Z`)."""

    def test_auto_maps_to_patch(self):
        mod = _load_release_module()
        assert mod.parse_bump("auto", "0.11.0") == "0.11.1"

    def test_patch_minor_major(self):
        mod = _load_release_module()
        assert mod.parse_bump("patch", "0.11.0") == "0.11.1"
        assert mod.parse_bump("minor", "0.11.3") == "0.12.0"
        assert mod.parse_bump("major", "0.11.3") == "1.0.0"

    def test_explicit_semver_accepted_and_ordered(self):
        mod = _load_release_module()
        assert mod.parse_bump("0.12.0", "0.11.0") == "0.12.0"
        with pytest.raises(ValueError, match="not greater"):
            mod.parse_bump("0.11.0", "0.11.0")
        with pytest.raises(ValueError, match="not greater"):
            mod.parse_bump("0.10.9", "0.11.0")
        with pytest.raises(ValueError, match="Invalid version"):
            mod.parse_bump("invalid", "0.11.0")

    def test_read_version_from_pyproject_missing_raises(self):
        mod = _load_release_module()
        assert mod.read_version_from_pyproject('[project]\nversion = "0.11.0"\n') == "0.11.0"
        with pytest.raises(ValueError, match="Could not find version"):
            mod.read_version_from_pyproject('[project]\nname = "zima-blue-cli"\n')


class TestEmptyReleaseGuard:
    """Empty-release guard (`feat`/`fix`/`perf` vs `docs`/`chore`/`test`)."""

    def test_auto_skips_docs_chore_test_only(self):
        mod = _load_release_module()
        subjects = [
            "docs(readme): refresh examples (#301)",
            "chore: tidy workflow (#302)",
            "test(unit): add edge case (#303)",
            "docs(changelog): backfill notes (#304)",
            "chore: bump version to 0.11.0 (#344)",
        ]
        entries, releasable = mod.classify_commit_subjects(subjects)
        assert releasable == []
        assert len(entries) == 3
        should_release, reason = mod.decide_release("auto", entries, releasable)
        assert should_release is False
        assert reason == "no_releasable_commits"

    @pytest.mark.parametrize(
        "subject,expected_type,expected_pr",
        [
            ("feat(projection): semantic contract (#351) (#362)", "feat", 362),
            ("feat!: breaking change (#370)", "feat", 370),
            ("fix(observe): detect legacy /health (#360)", "fix", 360),
            ("perf(queue): batch sqlite writes (#371)", "perf", 371),
        ],
    )
    def test_auto_triggers_on_feat_fix_perf_and_dual_pr_refs(
        self, subject: str, expected_type: str, expected_pr: int
    ):
        mod = _load_release_module()
        entries, releasable = mod.classify_commit_subjects([subject])
        assert len(releasable) == 1
        assert releasable[0]["type"] == expected_type
        assert releasable[0]["pr"] == expected_pr
        should_release, reason = mod.decide_release("auto", entries, releasable)
        assert should_release is True
        assert reason == "has_releasable_commits"

    def test_explicit_bump_allows_non_feat_commits_and_skips_empty(self):
        mod = _load_release_module()
        entries, releasable = mod.classify_commit_subjects(["docs: update guide (#359)"])
        assert mod.decide_release("minor", entries, releasable) == (
            True,
            "explicit_bump_with_commits",
        )
        assert mod.decide_release("patch", [], []) == (False, "no_commits_since_last_tag")
        assert mod.decide_release("auto", [], [], force=True) == (True, "forced")


class TestChangelogUnreleasedAndNotes:
    """Cleanup of multiple legacy `## [Unreleased]` blocks and release-notes extraction."""

    def test_strip_multiple_legacy_unreleased_blocks(self):
        mod = _load_release_module()
        old = (
            "# Changelog\n\n"
            "## [0.11.0] - 2026-12-26\n\n"
            "### Features\n\n"
            "- serve (#328)\n\n"
            "[0.11.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.10.0...v0.11.0\n\n"
            "## [Unreleased]\n\n"
            "### Features\n\n"
            "- stale draft 1 (#250)\n\n"
            "## [0.8.2] - 2026-09-04\n\n"
            "- fix a (#215)\n\n"
            "## [Unreleased]\n\n"
            "### Breaking Changes\n\n"
            "- stale draft 2 (#29)\n\n"
            "## [0.5.3] - 2026-05-13\n\n"
            "- old (#110)\n\n"
            "[Unreleased]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.11.0...HEAD\n"
        )
        new_sec = mod.generate_changelog(
            "0.12.0",
            "0.11.0",
            [
                {
                    "type": "feat",
                    "scope": "projection",
                    "message": "semantic contract (#351)",
                    "pr": 362,
                }
            ],
            last_tag="v0.11.0",
            release_date="2026-12-29",
        )
        updated, removed = mod.insert_changelog_section(old, new_sec)
        assert removed is True
        assert "Unreleased" not in updated
        assert "stale draft 1" not in updated
        assert "stale draft 2" not in updated
        assert "## [0.12.0] - 2026-12-29" in updated
        assert "## [0.11.0] - 2026-12-26" in updated
        assert "## [0.8.2] - 2026-09-04" in updated
        assert "## [0.5.3] - 2026-05-13" in updated
        assert "\n\n\n" not in updated
        assert updated.index("## [0.12.0]") < updated.index("## [0.11.0]")

    def test_extract_release_section_skips_unreleased_and_drops_compare_link(self):
        mod = _load_release_module()
        text = (
            "# Changelog\n\n"
            "## [Unreleased]\n\n"
            "- draft (#999)\n\n"
            "## [0.12.0] - 2026-12-29\n\n"
            "### Features\n\n"
            "- **projection**: semantic contract (#351) (#362)\n\n"
            "[0.12.0]: https://github.com/zhuxixi/zima-blue-cli/compare/v0.11.0...v0.12.0\n\n"
            "## [0.11.0] - 2026-12-26\n\n"
            "- old (#340)\n"
        )
        notes = mod.extract_release_section(text)
        assert notes is not None
        assert "## [0.12.0] - 2026-12-29" in notes
        assert "- **projection**: semantic contract (#351) (#362)" in notes
        assert "Unreleased" not in notes
        assert "compare/v0.11.0...v0.12.0" not in notes
        assert mod.extract_top_section_prs(text) == {351, 362}


class TestReleaseOnlyPrDetection:
    """3-file release-only PR detection and bypass prevention."""

    def _valid_files(self) -> list[dict]:
        return [
            {
                "filename": "pyproject.toml",
                "status": "modified",
                "patch": (
                    '@@ -5,3 +5,3 @@\n name = "zima-blue-cli"\n'
                    '-version = "0.11.0"\n+version = "0.12.0"\n'
                ),
            },
            {
                "filename": "uv.lock",
                "status": "modified",
                "patch": (
                    '@@ -1048,4 +1048,4 @@\n [[package]]\n name = "zima-blue-cli"\n'
                    '-version = "0.11.0"\n+version = "0.12.0"\n'
                ),
            },
            {
                "filename": "CHANGELOG.md",
                "status": "modified",
                "patch": "@@ -1 +1 @@\n+## [0.12.0] - 2026-12-29\n",
            },
        ]

    def test_valid_three_file_release_pr_passes(self):
        mod = _load_release_module()
        ok, reason = mod.is_release_only_pr_files(self._valid_files())
        assert ok is True
        assert reason == "release_only_verified"

    def test_rejects_empty_or_extra_code_file(self):
        mod = _load_release_module()
        assert mod.is_release_only_pr_files([]) == (False, "empty_pr_files")
        files = self._valid_files() + [{"filename": "zima/cli.py", "status": "modified"}]
        assert mod.is_release_only_pr_files(files) == (False, "disallowed_file")

    def test_rejects_missing_pyproject_or_lock_only_pr(self):
        mod = _load_release_module()
        files = [f for f in self._valid_files() if f["filename"] != "pyproject.toml"]
        assert mod.is_release_only_pr_files(files) == (False, "missing_pyproject")

    def test_rejects_dependency_or_multi_line_edit_in_pyproject(self):
        mod = _load_release_module()
        files = self._valid_files()
        files[0][
            "patch"
        ] = '@@ -5,4 +5,5 @@\n-version = "0.11.0"\n+version = "0.12.0"\n+"evil>=1.0",\n'
        assert mod.is_release_only_pr_files(files) == (False, "unexpected_version_diff_count")

        files2 = self._valid_files()
        files2[0]["patch"] = '@@ -26,2 +26,2 @@\n-    "typer>=0.12.0",\n+    "typer>=0.15.0",\n'
        assert mod.is_release_only_pr_files(files2) == (False, "non_version_change")

    def test_rejects_tampered_uv_lock_version_or_other_package(self):
        mod = _load_release_module()
        files = self._valid_files()
        files[1]["patch"] = (
            '@@ -1048,4 +1048,4 @@\n [[package]]\n name = "zima-blue-cli"\n'
            '-version = "0.11.0"\n+version = "0.99.0"\n'
        )
        assert mod.is_release_only_pr_files(files) == (False, "lock_version_mismatch")

        files2 = self._valid_files()
        files2[1]["patch"] = (
            '@@ -200,4 +200,4 @@\n [[package]]\n name = "requests"\n'
            '-version = "0.11.0"\n+version = "0.12.0"\n'
        )
        assert mod.is_release_only_pr_files(files2) == (False, "lock_non_package_change")

    def test_rejects_missing_patch_or_rename_fail_closed(self):
        mod = _load_release_module()
        files = self._valid_files()
        del files[0]["patch"]
        assert mod.is_release_only_pr_files(files) == (False, "missing_patch")

        files2 = self._valid_files()
        files2[2]["status"] = "renamed"
        files2[2]["previous_filename"] = "OLD.md"
        assert mod.is_release_only_pr_files(files2) == (False, "disallowed_status")


class TestPrChecksEvaluation:
    """PR checks rollup state transitions."""

    def test_pending_passed_and_failed_states(self):
        mod = _load_release_module()
        assert mod.evaluate_pr_checks([])[0] == "pending"

        rollup = [
            {"name": "detect-release-only", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "test-fast", "status": "COMPLETED", "conclusion": "SKIPPED"},
            {"name": "quality-gate", "status": "COMPLETED", "conclusion": "SUCCESS"},
        ]
        assert mod.evaluate_pr_checks(rollup)[0] == "passed"

        bad = [
            {"name": "lint", "status": "COMPLETED", "conclusion": "SUCCESS"},
            {"name": "quality-gate", "status": "COMPLETED", "conclusion": "SKIPPED"},
        ]
        assert mod.evaluate_pr_checks(bad)[0] == "failed"

        failed = [
            {"name": "lint", "status": "COMPLETED", "conclusion": "FAILURE"},
            {"name": "quality-gate", "status": "IN_PROGRESS", "conclusion": ""},
        ]
        assert mod.evaluate_pr_checks(failed)[0] == "failed"


class TestGitVerifyAndCheckFlow:
    """Temp-repo `check` / `verify --ref` / rollback / wrapper verification."""

    def test_verify_at_specific_ref_catches_concurrent_pr_drift(self, tmp_path: Path):
        mod = _load_release_module()
        _init_mini_repo(tmp_path, version="0.11.0")
        _commit_file(tmp_path, "a.py", "x = 1\n", "feat(core): first feature (#350) (#361)")
        (tmp_path / "pyproject.toml").write_text(
            '[project]\nname = "zima-blue-cli"\nversion = "0.12.0"\n', encoding="utf-8"
        )
        (tmp_path / "CHANGELOG.md").write_text(
            "# Changelog\n\n## [0.12.0] - 2026-12-29\n\n### Features\n\n"
            "- **core**: first feature (#350) (#361)\n\n"
            "## [0.11.0] - 2026-12-26\n\n- init (#1)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(tmp_path), check=True)
        subprocess.run(
            ["git", "commit", "-q", "-m", "chore: bump version to 0.12.0 (#365)"],
            cwd=str(tmp_path),
            check=True,
            env=_GIT_ENV,
        )
        clean_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        ).stdout.strip()

        res_ok = mod.verify(tmp_path, ref=clean_sha, expected_version="0.12.0")
        assert res_ok["ok"] is True
        assert res_ok["missing"] == []

        # Concurrent PR #366 merged after release bump without CHANGELOG entry.
        drift_sha = _commit_file(tmp_path, "b.py", "y = 2\n", "fix(core): race pr (#366)")
        res_drift = mod.verify(tmp_path, ref=drift_sha, expected_version="0.12.0")
        assert res_drift["ok"] is False
        assert res_drift["missing"] == [366]

        # Mismatched expected version fails closed.
        res_ver = mod.verify(tmp_path, ref=clean_sha, expected_version="0.13.0")
        assert res_ver["ok"] is False
        assert "Version mismatch" in res_ver["error"]

    def test_check_cli_auto_skip_and_ready(self, tmp_path: Path):
        _init_mini_repo(tmp_path, version="0.11.0")
        _commit_file(tmp_path, "README.md", "hello\n", "docs: minor doc edit (#359)")
        cli_env = {**os.environ, "PYTHONUTF8": "1"}

        out1 = subprocess.run(
            [
                sys.executable,
                str(RELEASE_SCRIPT),
                "check",
                "--bump",
                "auto",
                "--root",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=cli_env,
            check=True,
        )
        data1 = json.loads(out1.stdout)
        assert data1["ok"] is True
        assert data1["status"] == "skipped"
        assert data1["should_release"] is False

        _commit_file(tmp_path, "feat.py", "z = 3\n", "feat(mod): new feature (#361)")
        out2 = subprocess.run(
            [
                sys.executable,
                str(RELEASE_SCRIPT),
                "check",
                "--bump",
                "auto",
                "--root",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=cli_env,
            check=True,
        )
        data2 = json.loads(out2.stdout)
        assert data2["ok"] is True
        assert data2["status"] == "ready"
        assert data2["should_release"] is True
        assert data2["new_version"] == "0.11.1"
        assert data2["releasable_count"] == 1
        assert data2["files_modified"] == ["pyproject.toml", "uv.lock", "CHANGELOG.md"]

    def test_update_release_files_rolls_back_on_uv_lock_failure(self, tmp_path: Path):
        mod = _load_release_module()
        orig_toml = '[project]\nname = "zima-blue-cli"\nversion = "0.11.0"\n'
        (tmp_path / "pyproject.toml").write_text(orig_toml, encoding="utf-8")
        (tmp_path / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")

        fake_fail = MagicMock(returncode=1, stderr="lock failed", stdout="")
        with patch.object(mod, "_run_cmd", return_value=fake_fail):
            with pytest.raises(RuntimeError, match="uv lock failed"):
                mod.update_release_files(tmp_path, "0.12.0", "## [0.12.0] - 2026-12-29\n")

        assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8") == orig_toml

    def test_legacy_release_helper_wrapper_dry_run_compat(self, tmp_path: Path):
        _init_mini_repo(tmp_path, version="0.11.0")
        _commit_file(tmp_path, "feat.py", "x = 1\n", "feat(tui): add ui (#348) (#354)")
        out = subprocess.run(
            [
                sys.executable,
                str(LEGACY_HELPER),
                "minor",
                "--dry-run",
                "--root",
                str(tmp_path),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=True,
        )
        data = json.loads(out.stdout)
        assert data["current_version"] == "0.11.0"
        assert data["new_version"] == "0.12.0"
        assert data["files_modified"] == ["pyproject.toml", "uv.lock", "CHANGELOG.md"]
        assert "add ui (#348) (#354)" in data["changelog_preview"]


class TestLayerBSafetyAndDrain:
    """Layer B anti-suicide guard, dual-channel drain, and safe upgrade-local behavior."""

    def test_detect_self_upgrade_hazard_three_layers(self):
        mod = _load_release_module()
        # Safe external operator shell.
        assert (
            mod.detect_self_upgrade_hazard(
                {"PATH": "/usr/bin"},
                "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-shell.scope",
                ["/bin/bash", "/usr/bin/tmux"],
            )
            is None
        )

        # Layer 1: systemd zima-*.service cgroup.
        h1 = mod.detect_self_upgrade_hazard(
            {},
            "0::/user.slice/user-1000.slice/user@1000.service/zima-webhook.service",
            [],
        )
        assert h1 is not None and "zima-webhook.service" in h1

        h1b = mod.detect_self_upgrade_hazard(
            {},
            "0::/user.slice/user-1000.slice/user@1000.service/zima-release.service",
            [],
        )
        assert h1b is not None and "zima-release.service" in h1b

        # Layer 2: Zima runtime injected environment variables.
        h2 = mod.detect_self_upgrade_hazard({"ZIMA_THREAD_KEY": "github:pr:1"}, "", [])
        assert h2 is not None and "ZIMA_THREAD_KEY" in h2

        # Layer 3: Zima runtime ancestor cmdlines.
        for cmd in (
            "python -m zima.execution.background_runner /tmp/x.json",
            "/home/elling/.local/bin/zima pjob run zima-release",
            "python -m zima webhook-server --port 8765",
            "/home/elling/.local/bin/zima serve --foreground",
        ):
            h3 = mod.detect_self_upgrade_hazard({}, "", [cmd])
            assert h3 is not None and "zima_runtime_ancestor" in h3

    def test_upgrade_and_rollback_command_builders(self):
        mod = _load_release_module()
        cmd_plain = mod.build_upgrade_install_command()
        assert cmd_plain == [
            "uv",
            "tool",
            "install",
            "--upgrade",
            "--default-index",
            "https://pypi.org/simple",
            "--no-cache",
            "zima-blue-cli",
        ]
        cmd_tui = mod.build_upgrade_install_command(extras=["tui"])
        assert cmd_tui[-1] == "zima-blue-cli[tui]"

        rb = mod.build_rollback_command("0.11.0", extras=["tui"], service="zima-webhook.service")
        assert 'uv tool install --force "zima-blue-cli[tui]==0.11.0"' in rb
        assert "systemctl --user restart zima-webhook.service" in rb

        with pytest.raises(ValueError, match="Invalid extra name"):
            mod.format_package_spec(extras=["tui;rm -rf /"])

    def test_parse_health_payload_and_version_output(self):
        mod = _load_release_module()
        assert mod.parse_zima_version_output("zima 0.12.0\n") == "0.12.0"
        assert mod.parse_zima_version_output("unknown") is None

        ok, reason, data = mod.parse_health_payload(
            '{"status": "ok", "version": "0.12.0", "routes_count": 11}',
            expected_version="0.12.0",
        )
        assert ok is True and reason == "ok" and data["routes_count"] == 11

        ok_mis, reason_mis, _ = mod.parse_health_payload(
            '{"status": "ok", "version": "0.11.0"}', expected_version="0.12.0"
        )
        assert ok_mis is False and "version_mismatch" in reason_mis

        ok_bad, reason_bad, _ = mod.parse_health_payload("not-json", expected_version="0.12.0")
        assert ok_bad is False and "invalid_health_json" in reason_bad

    def test_list_inflight_jobs_merges_history_and_pgrep_readonly(self, tmp_path: Path):
        mod = _load_release_module()
        job_dir = tmp_path / "history" / "pjobs" / "jfox-pi-cr-job"
        job_dir.mkdir(parents=True)
        alive_file = job_dir / "exec1.json"
        dead_file = job_dir / "exec2.json"
        done_file = job_dir / "exec3.json"
        alive_file.write_text(
            json.dumps(
                {
                    "pjob_code": "jfox-pi-cr-job",
                    "execution_id": "exec1",
                    "status": "running",
                    "pid": 4100,
                }
            ),
            encoding="utf-8",
        )
        dead_file.write_text(
            json.dumps(
                {
                    "pjob_code": "jfox-pi-cr-job",
                    "execution_id": "exec2",
                    "status": "running",
                    "pid": 4200,
                }
            ),
            encoding="utf-8",
        )
        done_file.write_text(
            json.dumps(
                {
                    "pjob_code": "jfox-pi-cr-job",
                    "execution_id": "exec3",
                    "status": "success",
                    "pid": 4300,
                }
            ),
            encoding="utf-8",
        )

        snap = mod.list_inflight_jobs(
            tmp_path,
            self_pid=9999,
            is_pid_alive=lambda pid: pid == 4100,
            pgrep_runner=lambda pat: [4100, 4400, 9999] if "background_runner" in pat else [],
        )
        assert snap["count"] == 2
        assert snap["pids"] == [4100, 4400]
        assert len(snap["history_jobs"]) == 1
        assert snap["history_jobs"][0]["pid"] == 4100
        # Read-only guarantee: dead state file must not be mutated.
        assert json.loads(dead_file.read_text(encoding="utf-8"))["status"] == "running"

    def test_wait_for_inflight_drain_requires_consecutive_zeros(self, tmp_path: Path):
        mod = _load_release_module()
        # Transient zero interrupted by a new job must reset consecutive counter.
        snapshots = iter(
            [
                {"count": 1, "pids": [101]},
                {"count": 0, "pids": []},
                {"count": 1, "pids": [102]},
                {"count": 0, "pids": []},
                {"count": 0, "pids": []},
            ]
        )
        slept: list[float] = []
        res = mod.wait_for_inflight_drain(
            tmp_path,
            timeout=600,
            poll_interval=30,
            confirm_interval=3,
            required_consecutive_zeros=2,
            inspector=lambda _zh: next(snapshots),
            sleep_fn=slept.append,
        )
        assert res["drained"] is True
        assert res["checks"] == 5
        assert res["consecutive_zeros"] == 2
        assert slept == [30, 3, 30, 3]

    def test_resolve_global_zima_bin_prefers_uv_tool_dir(self, tmp_path: Path):
        mod = _load_release_module()
        fake_bin_dir = tmp_path / "tool-bin"
        fake_bin_dir.mkdir()
        exe_name = "zima.exe" if os.name == "nt" else "zima"
        fake_zima = fake_bin_dir / exe_name
        fake_zima.write_text("#!/bin/sh\n", encoding="utf-8")

        with (
            patch.object(mod.shutil, "which", return_value="/usr/bin/uv"),
            patch.object(
                mod,
                "_run_cmd",
                return_value=MagicMock(returncode=0, stdout=f"{fake_bin_dir}\n", stderr=""),
            ),
        ):
            assert mod._resolve_global_zima_bin() == str(fake_zima)
        assert mod._resolve_global_zima_bin(explicit_bin="/custom/zima") == "/custom/zima"

    def test_run_upgrade_local_blocks_inside_zima_env_even_on_dry_run(self, tmp_path: Path):
        mod = _load_release_module()
        with patch.dict(os.environ, {"ZIMA_THREAD_KEY": "github:zhuxixi/zima:pr:1"}):
            with pytest.raises(RuntimeError, match="Refusing upgrade-local"):
                mod.run_upgrade_local(
                    expected_version="0.12.0",
                    extras=["tui"],
                    zima_home=tmp_path,
                    dry_run=True,
                )

    def test_run_upgrade_local_dry_run_and_mocked_happy_path(self, tmp_path: Path):
        mod = _load_release_module()
        with (
            patch.object(mod, "detect_self_upgrade_hazard", return_value=None),
            patch.object(
                mod, "_detect_local_zima_version", side_effect=["0.11.0", "0.11.0", "0.12.0"]
            ),
            patch.object(mod, "_check_systemd_service_active", return_value=(True, "active")),
            patch.object(
                mod, "_check_zima_daemon_running", return_value=(False, "Daemon is not running")
            ),
            patch.object(
                mod,
                "list_inflight_jobs",
                return_value={"count": 0, "pids": [], "history_jobs": [], "pgrep_pids": []},
            ),
            patch.object(
                mod,
                "_wait_for_pypi_version",
                return_value={"status": "published", "version": "0.12.0", "artifacts": 2},
            ),
            patch.object(
                mod,
                "wait_for_inflight_drain",
                return_value={
                    "drained": True,
                    "checks": 2,
                    "consecutive_zeros": 2,
                    "last_snapshot": {"count": 0, "pids": []},
                },
            ),
            patch.object(
                mod, "_run_cmd", return_value=MagicMock(returncode=0, stdout="", stderr="")
            ),
            patch.object(
                mod,
                "_fetch_url_text",
                return_value='{"status": "ok", "version": "0.12.0", "routes_count": 11}',
            ),
        ):
            dry = mod.run_upgrade_local(
                expected_version="0.12.0",
                extras=["tui"],
                zima_home=tmp_path,
                dry_run=True,
            )
            assert dry["ok"] is True
            assert dry["status"] == "dry_run"
            assert dry["package_spec"] == "zima-blue-cli[tui]"

            res = mod.run_upgrade_local(
                expected_version="0.12.0",
                extras=["tui"],
                zima_home=tmp_path,
                dry_run=False,
            )
            assert res["ok"] is True
            assert res["status"] == "upgraded"
            assert res["old_version"] == "0.11.0"
            assert res["new_version"] == "0.12.0"
            assert res["restart"]["restarted"] is True
            assert res["restart"]["health"]["version"] == "0.12.0"

    def test_run_upgrade_local_health_mismatch_includes_rollback_hint(self, tmp_path: Path):
        mod = _load_release_module()
        with (
            patch.object(mod, "detect_self_upgrade_hazard", return_value=None),
            patch.object(mod, "_detect_local_zima_version", side_effect=["0.11.0", "0.12.0"]),
            patch.object(mod, "_check_systemd_service_active", return_value=(True, "active")),
            patch.object(
                mod, "_check_zima_daemon_running", return_value=(False, "Daemon is not running")
            ),
            patch.object(
                mod,
                "list_inflight_jobs",
                return_value={"count": 0, "pids": [], "history_jobs": [], "pgrep_pids": []},
            ),
            patch.object(
                mod,
                "_wait_for_pypi_version",
                return_value={"status": "published", "version": "0.12.0", "artifacts": 2},
            ),
            patch.object(
                mod,
                "wait_for_inflight_drain",
                return_value={
                    "drained": True,
                    "checks": 2,
                    "consecutive_zeros": 2,
                    "last_snapshot": {"count": 0, "pids": []},
                },
            ),
            patch.object(
                mod, "_run_cmd", return_value=MagicMock(returncode=0, stdout="", stderr="")
            ),
            patch.object(
                mod,
                "_fetch_url_text",
                return_value='{"status": "ok", "version": "0.11.0"}',
            ),
        ):
            with pytest.raises(RuntimeError, match="zima-blue-cli\\[tui\\]==0.11.0"):
                mod.run_upgrade_local(
                    expected_version="0.12.0",
                    extras=["tui"],
                    zima_home=tmp_path,
                    health_timeout=0,
                    dry_run=False,
                )


class TestWorkflowReleaseFastTrackContract:
    """Static contract verification for `.github/workflows/integration-test.yml` and CLI decoupling."""

    def test_workflow_release_fast_track_and_no_injection_contract(self):
        wf_path = PROJECT_ROOT / ".github" / "workflows" / "integration-test.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        jobs = wf["jobs"]

        assert "detect-release-only" in jobs
        detect = jobs["detect-release-only"]
        assert detect["permissions"] == {"contents": "read", "pull-requests": "read"}
        detect_run = detect["steps"][0]["run"]
        assert "${{" not in detect_run

        assert "detect-release-only" in jobs["test-fast"]["needs"]
        assert "release_only != 'true'" in str(jobs["test-fast"]["if"])

        qg = jobs["quality-gate"]
        assert qg["if"] == "always()"
        assert set(qg["needs"]) == {"detect-release-only", "lint", "test-fast"}
        qg_step = qg["steps"][0]
        qg_env = qg_step.get("env", {})
        assert "needs.detect-release-only.result" in str(qg_env.get("DETECT_RESULT", ""))
        assert "needs.detect-release-only.outputs.release_only" in str(
            qg_env.get("RELEASE_ONLY", "")
        )
        assert "${{" not in qg_step.get("run", "")

    def test_run_subcommand_has_no_local_upgrade_flag(self):
        mod = _load_release_module()
        parser = mod._build_parser()
        # Passing --upgrade-local to `run` must be rejected by argparse (hard decoupling).
        with pytest.raises(SystemExit):
            parser.parse_args(["run", "--upgrade-local"])
