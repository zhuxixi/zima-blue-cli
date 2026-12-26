"""Unit tests for the opt-in gate in tests/integration/test_kimi_agent_real.py."""

import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from tests.integration import test_kimi_agent_real as real_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
REAL_TEST_FILE = "tests/integration/test_kimi_agent_real.py"


class TestIsRealKimiEnabled:
    """Verify opt-in flag and environment variable parsing."""

    def test_disabled_by_default(self):
        assert real_mod.is_real_kimi_enabled(cli_flag=False, env={}) is False

    def test_enabled_by_cli_flag(self):
        assert real_mod.is_real_kimi_enabled(cli_flag=True, env={}) is True

    def test_cli_flag_overrides_zero_env_var(self):
        assert (
            real_mod.is_real_kimi_enabled(cli_flag=True, env={real_mod.REAL_KIMI_ENV_VAR: "0"})
            is True
        )

    @pytest.mark.parametrize("raw_value", ["1", " 1 "])
    def test_enabled_by_env_var(self, raw_value: str):
        assert (
            real_mod.is_real_kimi_enabled(
                cli_flag=False, env={real_mod.REAL_KIMI_ENV_VAR: raw_value}
            )
            is True
        )

    @pytest.mark.parametrize("raw_value", ["", "0", "false", "true", "yes", "2", "   "])
    def test_disabled_for_non_one_env_values(self, raw_value: str):
        assert (
            real_mod.is_real_kimi_enabled(
                cli_flag=False, env={real_mod.REAL_KIMI_ENV_VAR: raw_value}
            )
            is False
        )


class TestRealKimiSkipReason:
    """Verify short-circuit skip decision and availability probing."""

    def test_short_circuits_without_checking_availability_when_disabled(self):
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return True

        reason = real_mod.real_kimi_skip_reason(cli_flag=False, env={}, check_available=probe)
        assert reason == real_mod.REAL_KIMI_OPT_IN_SKIP_REASON
        assert calls == 0

    def test_skips_when_cli_flag_enabled_but_kimi_unavailable(self):
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return False

        reason = real_mod.real_kimi_skip_reason(cli_flag=True, env={}, check_available=probe)
        assert reason == real_mod.KIMI_UNAVAILABLE_SKIP_REASON
        assert calls == 1

    def test_skips_when_env_enabled_but_kimi_unavailable(self):
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return False

        reason = real_mod.real_kimi_skip_reason(
            cli_flag=False, env={real_mod.REAL_KIMI_ENV_VAR: "1"}, check_available=probe
        )
        assert reason == real_mod.KIMI_UNAVAILABLE_SKIP_REASON
        assert calls == 1

    def test_allows_run_when_cli_flag_enabled_and_kimi_available(self):
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return True

        reason = real_mod.real_kimi_skip_reason(cli_flag=True, env={}, check_available=probe)
        assert reason is None
        assert calls == 1

    def test_allows_run_when_env_enabled_and_kimi_available(self):
        calls = 0

        def probe() -> bool:
            nonlocal calls
            calls += 1
            return True

        reason = real_mod.real_kimi_skip_reason(
            cli_flag=False, env={real_mod.REAL_KIMI_ENV_VAR: "1"}, check_available=probe
        )
        assert reason is None
        assert calls == 1


class TestModuleMarkersAndCleanup:
    """Verify module-level markers and removal of dead hook."""

    def test_pytestmark_includes_slow_and_real_agent_without_skipif(self):
        marks = real_mod.pytestmark
        assert isinstance(marks, list)
        names = [mark.name for mark in marks]
        assert "slow" in names
        assert "real_agent" in names
        assert "skipif" not in names

    def test_dead_pytest_configure_removed(self):
        assert not hasattr(real_mod, "pytest_configure")


class TestPytestGateSubprocess:
    """Verify actual pytest collection and skip behavior via subprocess."""

    def test_default_run_skips_all_without_spawning_kimi(self, tmp_path: Path):
        env = os.environ.copy()
        env.pop(real_mod.REAL_KIMI_ENV_VAR, None)

        sentinel = tmp_path / "kimi_was_called"
        if os.name == "posix":
            fake_kimi = tmp_path / "kimi"
            fake_kimi.write_text(f"#!/usr/bin/env sh\necho called > '{sentinel}'\nexit 0\n")
            fake_kimi.chmod(fake_kimi.stat().st_mode | stat.S_IXUSR)
            env["PATH"] = f"{tmp_path}{os.pathsep}{env.get('PATH', '')}"

        result = subprocess.run(
            [sys.executable, "-m", "pytest", REAL_TEST_FILE, "-v", "-rs"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

        combined = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 0, combined
        assert "7 skipped" in combined
        assert real_mod.REAL_KIMI_OPT_IN_SKIP_REASON in combined
        if os.name == "posix":
            assert not sentinel.exists(), "kimi subprocess must not be spawned on default run"

    def test_not_slow_deselects_entire_file(self):
        env = os.environ.copy()
        env.pop(real_mod.REAL_KIMI_ENV_VAR, None)

        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                REAL_TEST_FILE,
                "-m",
                "not slow",
                "--collect-only",
                "-o",
                "addopts=",
            ],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

        combined = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 5, combined
        assert "7 deselected" in combined

    def test_env_opt_in_proceeds_to_availability_check(self):
        env = os.environ.copy()
        env[real_mod.REAL_KIMI_ENV_VAR] = "1"
        env["PATH"] = ""

        result = subprocess.run(
            [sys.executable, "-m", "pytest", REAL_TEST_FILE, "-v", "-rs"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

        combined = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 0, combined
        assert "7 skipped" in combined
        assert real_mod.KIMI_UNAVAILABLE_SKIP_REASON in combined

    def test_cli_opt_in_proceeds_to_availability_check(self):
        env = os.environ.copy()
        env.pop(real_mod.REAL_KIMI_ENV_VAR, None)
        env["PATH"] = ""

        result = subprocess.run(
            [sys.executable, "-m", "pytest", REAL_TEST_FILE, "--run-real-agent", "-v", "-rs"],
            cwd=REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

        combined = f"{result.stdout}\n{result.stderr}"
        assert result.returncode == 0, combined
        assert "7 skipped" in combined
        assert real_mod.KIMI_UNAVAILABLE_SKIP_REASON in combined
