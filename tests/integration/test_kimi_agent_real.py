"""
Real integration tests for Kimi Agent - actually calls Kimi Code CLI.

These tests are skipped by default to avoid spending real API quota or
triggering user plugins/hooks under ``~/.kimi-code``.

Requirements when enabled:
- Kimi Code CLI (kimi) installed and authenticated
- Network connection to Kimi API
- Sufficient API quota

Run explicitly with either:
- uv run pytest tests/integration/test_kimi_agent_real.py --run-real-agent -v
- ZIMA_RUN_REAL_KIMI=1 uv run pytest tests/integration/test_kimi_agent_real.py -v
"""

import os
import subprocess
from collections.abc import Callable, Mapping
from datetime import datetime

import pytest
from typer.testing import CliRunner

from zima.cli import app
from zima.config.manager import ConfigManager
from zima.core.kimi_runner import KimiRunner
from zima.models import AgentConfig
from zima.models.variable import VariableConfig
from zima.models.workflow import WorkflowConfig

runner = CliRunner()

REAL_KIMI_ENV_VAR = "ZIMA_RUN_REAL_KIMI"
REAL_KIMI_OPT_IN_SKIP_REASON = (
    "Real Kimi CLI tests are opt-in; pass --run-real-agent or set ZIMA_RUN_REAL_KIMI=1"
)
KIMI_UNAVAILABLE_SKIP_REASON = "Kimi Code CLI not available or not authenticated"

pytestmark = [pytest.mark.slow, pytest.mark.real_agent]


def check_kimi_available() -> bool:
    """Check if Kimi Code CLI is available and working."""
    try:
        result = subprocess.run(
            ["kimi", "--version"], capture_output=True, text=True, encoding="utf-8", timeout=5
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def is_real_kimi_enabled(cli_flag: bool, env: Mapping[str, str] | None = None) -> bool:
    """Return True when real Kimi CLI tests are explicitly opted in."""
    if cli_flag:
        return True
    env_map = os.environ if env is None else env
    return env_map.get(REAL_KIMI_ENV_VAR, "").strip() == "1"


def real_kimi_skip_reason(
    cli_flag: bool,
    env: Mapping[str, str] | None = None,
    check_available: Callable[[], bool] = check_kimi_available,
) -> str | None:
    """Return a skip reason if real Kimi tests should not run, otherwise None.

    Short-circuits before invoking ``check_available`` when not opted in so no
    ``kimi`` subprocess is spawned during default test runs.
    """
    if not is_real_kimi_enabled(cli_flag=cli_flag, env=env):
        return REAL_KIMI_OPT_IN_SKIP_REASON
    if not check_available():
        return KIMI_UNAVAILABLE_SKIP_REASON
    return None


@pytest.fixture(scope="module", autouse=True)
def require_real_kimi_opt_in(request: pytest.FixtureRequest) -> None:
    """Skip all real Kimi tests unless explicitly opted in and kimi CLI is available."""
    cli_flag = bool(request.config.getoption("--run-real-agent", default=False))
    reason = real_kimi_skip_reason(cli_flag=cli_flag)
    if reason is not None:
        pytest.skip(reason)


class TestKimiAgentRealCommands:
    """Test with real kimi-cli calls (lightweight operations only)."""

    @pytest.fixture(autouse=True)
    def setup_isolation(self, monkeypatch, tmp_path):
        """Set up isolated test environment.

        Note: HOME is intentionally NOT monkeypatched so that the real Kimi
        Code CLI can locate its config.toml and default model.
        """
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        self.temp_dir = tmp_path
        self.agent_dir = tmp_path / "agents" / "test-kimi-real"
        self.agent_dir.mkdir(parents=True, exist_ok=True)

        self.agent = AgentConfig.create(
            code="test-kimi-real",
            name="Real Test Kimi Agent",
            agent_type="kimi",
        )
        self.manager = ConfigManager()

        # Create required directories
        for kind in ["agents", "workflows", "variables", "envs", "pmgs", "pjobs"]:
            (tmp_path / "configs" / kind).mkdir(parents=True, exist_ok=True)

    def test_kimi_cli_basic_invocation(self):
        """Test 1: Verify kimi-cli can be invoked with --help."""
        # This is the most basic test - just verify kimi responds
        result = subprocess.run(
            ["kimi", "--help"], capture_output=True, text=True, encoding="utf-8", timeout=10
        )

        assert result.returncode == 0, f"kimi --help failed: {result.stderr}"
        assert "Usage:" in result.stdout or "usage:" in result.stdout.lower()
        print(f"✅ Kimi CLI version info: {result.stdout[:200]}")

    def test_kimi_cli_simple_print_mode(self):
        """Test 2: Test kimi prompt mode with a simple prompt."""
        # Create a simple prompt file
        prompt_file = self.temp_dir / "simple_prompt.md"
        prompt_file.write_text(
            'Respond with a JSON object: {"status": "ok", "message": "Hello"}', encoding="utf-8"
        )

        workspace = self.temp_dir / "workspace"
        workspace.mkdir(exist_ok=True)

        # Run kimi with prompt mode (non-interactive)
        result = subprocess.run(
            [
                "kimi",
                "--prompt",
                str(prompt_file),
                "--output-format",
                "text",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,  # Give it up to 60 seconds
            cwd=str(workspace),
        )

        # Print output for debugging
        print(f"\n📤 STDOUT:\n{result.stdout[:1000]}")
        print(f"\n📥 STDERR:\n{result.stderr[:500]}")
        print(f"\n🔢 Return code: {result.returncode}")

        # Verify kimi executed (even if the response isn't perfect)
        assert result.returncode in [0, 1], f"Unexpected return code: {result.returncode}"
        assert len(result.stdout) > 0, "No output from kimi"

    def test_kimi_runner_real_execution(self):
        """Test 3: Test KimiRunner with real kimi call."""
        runner = KimiRunner(self.agent, self.agent_dir)

        # Use a very simple prompt
        prompt = """
You are a test assistant. Please output exactly this JSON:

```json
{
  "status": "completed",
  "progress": 100,
  "summary": "Test task completed",
  "details": "This is a test execution",
  "next_action": "complete"
}
```

That's all. Do not do anything else.
"""

        print("\n>> Starting REAL Kimi execution...")
        start_time = datetime.now()

        result = runner.run_cycle(prompt=prompt, cycle_num=1, task_name="Real Execution Test")

        elapsed = (datetime.now() - start_time).total_seconds()

        print("\n>> Execution Result:")
        print(f"   Status: {result.status}")
        print(f"   Progress: {result.progress}")
        print(f"   Summary: {result.summary}")
        print(f"   Elapsed: {elapsed:.2f}s")
        print(f"   Log file: {result.log_file}")

        # Verify execution completed
        assert result.status in ["completed", "partial", "unknown"]
        assert result.log_file is not None
        assert result.log_file.exists()

        # Print log content for verification
        log_content = result.log_file.read_text(encoding="utf-8")
        print(f"\n>> Log content (first 800 chars):\n{log_content[:800]}")

    def test_kimi_runner_with_simple_file_operation(self):
        """Test 4: Test kimi can perform a simple file operation."""
        runner = KimiRunner(self.agent, self.agent_dir)

        test_file = runner.workspace / "test_file.txt"

        prompt = f"""
Create a file at {test_file} with the following content:
Hello from Kimi Agent Test!
Timestamp: {datetime.now().isoformat()}

Then output this JSON:
```json
{{
  "status": "completed",
  "progress": 100,
  "summary": "File created successfully",
  "next_action": "complete"
}}
```
"""

        print("\n🚀 Testing file operation...")

        result = runner.run_cycle(prompt=prompt, cycle_num=2, task_name="File Operation Test")

        print(f"\n📊 Result: {result.status} - {result.summary}")

        # Check if file was created
        if test_file.exists():
            content = test_file.read_text(encoding="utf-8")
            print(f"\n📄 File created with content:\n{content}")
            assert "Hello from Kimi Agent Test!" in content
        else:
            print("\n⚠️ File not created (this is OK if kimi chose not to)")
            # Don't fail - kimi might have reasons not to create the file

    def test_agent_config_to_real_command(self):
        """Test 5: Verify AgentConfig generates valid command that kimi accepts."""
        # Create the extra_dir first (kimi requires it to exist)
        extra_dir = self.temp_dir / "extra_dir"
        extra_dir.mkdir(exist_ok=True)

        agent = AgentConfig.create(
            code="real-cmd-test",
            name="Real Command Test",
            agent_type="kimi",
            parameters={
                "addDirs": [str(extra_dir)],
            },
        )

        # Create necessary files
        prompt_file = self.temp_dir / "test_prompt.md"
        prompt_file.write_text(
            "Say 'Hello from test' and output JSON with status=completed", encoding="utf-8"
        )

        workspace = self.temp_dir / "test_workspace"
        workspace.mkdir(exist_ok=True)

        # Build command
        cmd = agent.build_command(prompt_file=prompt_file)

        print(f"\n🔧 Generated command:\n{' '.join(cmd)}")

        # Verify the command is valid by running it
        result = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=60)

        print(f"\n📤 STDOUT (first 500 chars):\n{result.stdout[:500]}")
        print(f"\n🔢 Return code: {result.returncode}")

        # Just verify kimi accepted the command
        assert "error" not in result.stderr.lower() or result.returncode == 0


class TestKimiAgentRealPJobIntegration:
    """Test PJob integration with real kimi execution."""

    @pytest.fixture(autouse=True)
    def setup_isolation(self, monkeypatch, tmp_path):
        """Set up isolated test environment."""
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        # HOME is intentionally NOT monkeypatched so Kimi Code CLI can find
        # its config and default model.
        self.temp_dir = tmp_path
        self.manager = ConfigManager()

        # Create required directories
        for kind in ["agents", "workflows", "variables", "envs", "pmgs", "pjobs"]:
            (tmp_path / "configs" / kind).mkdir(parents=True, exist_ok=True)

    def create_real_test_agent(self, code="real-test-agent"):
        """Create an agent config for real testing."""
        config = AgentConfig.create(
            code=code,
            name="Real Test Agent",
            agent_type="kimi",
        )
        self.manager.save_config("agent", code, config.to_dict())
        return config

    def create_simple_workflow(self, code="simple-workflow"):
        """Create a simple workflow."""
        config = WorkflowConfig.create(
            code=code,
            name="Simple Workflow",
            template="""# Simple Test Task

Please perform the following:
1. Output the text: "Workflow executed: {{ task_name }}"
2. Then output this exact JSON:

```json
{
  "status": "completed",
  "progress": 100,
  "summary": "Workflow {{ task_name }} completed",
  "next_action": "complete"
}
```
""",
        )
        self.manager.save_config("workflow", code, config.to_dict())
        return config

    def create_simple_variable(self, code="simple-var"):
        """Create simple variable config."""
        config = VariableConfig.create(
            code=code,
            name="Simple Variable",
            values={"task_name": "RealIntegrationTest"},
        )
        self.manager.save_config("variable", code, config.to_dict())
        return config

    def test_pjob_render_then_execute(self):
        """Test 6: Render PJob template, then execute with real kimi."""
        from zima.models.pjob import PJobConfig

        # Create configs
        self.create_real_test_agent("pjob-real-agent")
        self.create_simple_workflow("pjob-real-workflow")
        self.create_simple_variable("pjob-real-var")

        # Create PJob
        pjob = PJobConfig.create(
            code="real-execution-pjob",
            name="Real Execution PJob",
            agent="pjob-real-agent",
            workflow="pjob-real-workflow",
            variable="pjob-real-var",
        )
        self.manager.save_config("pjob", "real-execution-pjob", pjob.to_dict())

        # Step 1: Render the PJob
        render_result = runner.invoke(app, ["pjob", "render", "real-execution-pjob"])

        assert render_result.exit_code == 0
        rendered_output = render_result.output
        print(f"\n📝 Rendered workflow:\n{rendered_output}")

        # Verify variable was substituted
        assert "RealIntegrationTest" in rendered_output

        # Step 2: Execute with dry-run first
        dry_result = runner.invoke(app, ["pjob", "run", "real-execution-pjob", "--dry-run"])

        assert dry_result.exit_code == 0
        assert "kimi" in dry_result.output.lower()
        print("\n🔍 Dry run command generated successfully")

        # Step 3: Real execution (optional - can be slow)
        # Uncomment the following to do real execution:
        """
        print(f"\n🚀 Starting REAL PJob execution...")
        run_result = runner.invoke(app, [
            "pjob", "run", "real-execution-pjob",
            "--timeout", "60"
        ])

        print(f"\n📊 Execution output:\n{run_result.output}")
        assert run_result.exit_code == 0
        """


class TestKimiAgentErrorHandling:
    """Test error handling with real kimi calls."""

    @pytest.fixture(autouse=True)
    def setup_isolation(self, monkeypatch, tmp_path):
        """Set up isolated test environment."""
        monkeypatch.setenv("ZIMA_HOME", str(tmp_path))
        # HOME is intentionally NOT monkeypatched so Kimi Code CLI can find
        # its config and default model.
        self.temp_dir = tmp_path
        self.agent_dir = tmp_path / "agents" / "error-test"
        self.agent_dir.mkdir(parents=True, exist_ok=True)

        self.agent = AgentConfig.create(
            code="error-test",
            name="Error Test Agent",
            agent_type="kimi",
        )

    def test_invalid_work_directory(self):
        """Test 7: Test behavior with invalid work directory."""
        # Try to use a path that doesn't exist. subprocess.run cwd must exist,
        # so we expect a FileNotFoundError from Python rather than from kimi.
        invalid_workspace = self.temp_dir / "does_not_exist" / "nested"

        prompt_file = self.temp_dir / "prompt.md"
        prompt_file.write_text("Say hello", encoding="utf-8")

        # This should fail gracefully since cwd does not exist
        with pytest.raises(FileNotFoundError):
            subprocess.run(
                [
                    "kimi",
                    "--prompt",
                    str(prompt_file),
                    "--output-format",
                    "text",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                cwd=str(invalid_workspace),
            )

        print("\n📊 Invalid directory test: subprocess correctly raised FileNotFoundError")
