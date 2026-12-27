"""Unit tests for ConfigBundle."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from zima.models.config_bundle import ConfigBundle
from zima.models.pjob import Overrides


class TestConfigBundle:
    """Tests for ConfigBundle."""

    @pytest.fixture
    def mock_configs(self):
        """Create mock configs for testing."""
        return {
            "agent": {
                "apiVersion": "zima.io/v1",
                "kind": "Agent",
                "metadata": {"code": "test-agent", "name": "Test Agent"},
                "spec": {
                    "type": "kimi",
                    "parameters": {"model": "kimi-test"},
                    "defaults": {"variable": "default-var", "env": "default-env"},
                },
            },
            "workflow": {
                "apiVersion": "zima.io/v1",
                "kind": "Workflow",
                "metadata": {"code": "test-workflow", "name": "Test Workflow"},
                "spec": {
                    "format": "jinja2",
                    "template": "Hello {{ name }}",
                },
            },
            "variable": {
                "apiVersion": "zima.io/v1",
                "kind": "Variable",
                "metadata": {"code": "test-var", "name": "Test Variable"},
                "spec": {
                    "values": {"name": "World"},
                },
            },
            "env": {
                "apiVersion": "zima.io/v1",
                "kind": "Env",
                "metadata": {"code": "test-env", "name": "Test Env"},
                "spec": {
                    "forType": "kimi",
                    "variables": {"DEBUG": "false"},
                    "secrets": [],
                },
            },
            "pmg": {
                "apiVersion": "zima.io/v1",
                "kind": "PMG",
                "metadata": {"code": "test-pmg", "name": "Test PMG"},
                "spec": {
                    "forTypes": ["kimi"],
                    "parameters": [
                        {"name": "model", "type": "long", "value": "kimi-k2"},
                    ],
                },
            },
        }

    def test_resolve_basic(self, mock_configs):
        """Test basic config resolution."""
        manager = Mock()
        manager.config_exists.return_value = True
        manager.load_config.side_effect = lambda kind, code: mock_configs.get(kind, {}).get(
            code, mock_configs.get(kind, {})
        )

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            config_store=manager,
        )

        assert bundle.agent.metadata.code == "test-agent"
        assert bundle.workflow.metadata.code == "test-workflow"

    def test_resolve_with_optional_refs(self, mock_configs):
        """Test resolution with optional references."""
        manager = Mock()
        manager.config_exists.return_value = True

        def load_config(kind, code):
            if kind == "agent":
                return mock_configs["agent"]
            elif kind == "workflow":
                return mock_configs["workflow"]
            elif kind == "variable":
                return mock_configs["variable"]
            elif kind == "env":
                return mock_configs["env"]
            elif kind == "pmg":
                return mock_configs["pmg"]
            return {}

        manager.load_config.side_effect = load_config

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_variable="test-var",
            pjob_env="test-env",
            pjob_pmg="test-pmg",
            config_store=manager,
        )

        assert bundle.variable.metadata.code == "test-var"
        assert bundle.env.metadata.code == "test-env"
        assert bundle.pmg.metadata.code == "test-pmg"

    def test_resolve_agent_defaults(self, mock_configs):
        """Test that agent defaults are used when pjob refs not specified."""
        manager = Mock()
        manager.config_exists.return_value = True

        def load_config(kind, code):
            if kind == "agent":
                return mock_configs["agent"]
            elif kind == "workflow":
                return mock_configs["workflow"]
            elif kind == "variable" and code == "default-var":
                return mock_configs["variable"]
            elif kind == "env" and code == "default-env":
                return mock_configs["env"]
            return {}

        manager.load_config.side_effect = load_config

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            # variable and env not specified, should use agent defaults
            config_store=manager,
        )

        assert bundle.variable.metadata.code == "test-var"
        assert bundle.env.metadata.code == "test-env"

    def test_resolve_missing_agent_raises(self):
        """Test that missing agent raises error."""
        manager = Mock()
        manager.config_exists.return_value = False

        with pytest.raises(ValueError, match="Agent 'missing-agent' not found"):
            ConfigBundle.resolve(
                pjob_agent="missing-agent",
                pjob_workflow="workflow",
                config_store=manager,
            )

    def test_resolve_missing_workflow_raises(self):
        """Test that missing workflow raises error."""
        manager = Mock()

        def exists(kind, code):
            return kind == "agent" and code == "test-agent"

        manager.config_exists.side_effect = exists

        with pytest.raises(ValueError, match="Workflow 'missing-workflow' not found"):
            ConfigBundle.resolve(
                pjob_agent="test-agent",
                pjob_workflow="missing-workflow",
                config_store=manager,
            )

    def test_apply_overrides(self, mock_configs):
        """Test applying overrides."""
        manager = Mock()
        manager.config_exists.return_value = True
        manager.load_config.side_effect = lambda kind, code: mock_configs.get(kind, {})

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            config_store=manager,
        )

        overrides = Overrides(
            agent_params={"model": "overridden-model"},
            env_vars={"DEBUG": "true"},
        )
        bundle.apply_overrides(overrides)

        assert bundle.agent.parameters["model"] == "overridden-model"
        assert bundle.overrides.env_vars["DEBUG"] == "true"

    def test_apply_overrides_work_dir_precedence(self, mock_configs):
        """Runtime Overrides.work_dir has highest precedence over PJob, Agent, and default (#293)."""
        manager = Mock()
        manager.config_exists.return_value = True
        manager.load_config.side_effect = lambda kind, code: mock_configs.get(kind, {})

        # Default fallback when neither PJob nor Agent sets workDir
        bundle_default = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            config_store=manager,
        )
        assert bundle_default.work_dir == "./workspace"

        # Runtime override beats default
        bundle_default.apply_overrides(Overrides(work_dir="/tmp/runtime-repo"))
        assert bundle_default.work_dir == "/tmp/runtime-repo"

        # Empty work_dir in a subsequent override preserves existing work_dir
        bundle_default.apply_overrides(Overrides(variable_values={"foo": "bar"}))
        assert bundle_default.work_dir == "/tmp/runtime-repo"

        # Runtime override also beats explicit PJob work_dir
        bundle_pjob = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_work_dir="/tmp/pjob-dir",
            config_store=manager,
        )
        assert bundle_pjob.work_dir == "/tmp/pjob-dir"
        bundle_pjob.apply_overrides(Overrides(work_dir="/tmp/cli-override"))
        assert bundle_pjob.work_dir == "/tmp/cli-override"

    def test_apply_overrides_merges_with_pjob_overrides_without_clobbering(self, mock_configs):
        """Runtime --work-dir override layers on top of PJob spec.overrides (#293 CR round-1)."""
        manager = Mock()
        manager.config_exists.return_value = True
        manager.load_config.side_effect = lambda kind, code: mock_configs.get(kind, {})

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_variable="test-var",
            config_store=manager,
        )
        pjob_overrides = Overrides(
            agent_params={"model": "pjob-model"},
            variable_values={"repo": "owner/repo", "nested": {"a": "1", "b": "2"}},
            env_vars={"FROM_YAML": "yes", "SHARED": "yaml"},
            pmg_params=[{"flag": "--pjob-flag"}],
            failure_guard_off=True,
        )
        runtime_overrides = Overrides(
            work_dir="/tmp/some-repo",
            env_vars={"SHARED": "runtime"},
            variable_values={"nested": {"b": "override"}},
        )

        bundle.apply_overrides(pjob_overrides)
        bundle.apply_overrides(runtime_overrides)

        assert bundle.work_dir == "/tmp/some-repo"
        assert bundle.overrides.work_dir == "/tmp/some-repo"
        # PJob YAML envVars, pmgParams, variableValues, and flags survive runtime --work-dir
        env = bundle.get_env_variables()
        assert env["FROM_YAML"] == "yes"
        assert env["SHARED"] == "runtime"
        assert bundle.overrides.pmg_params == [{"flag": "--pjob-flag"}]
        assert bundle.overrides.variable_values["repo"] == "owner/repo"
        assert bundle.overrides.variable_values["nested"] == {"a": "1", "b": "override"}
        assert bundle.agent.parameters["model"] == "pjob-model"
        assert bundle.overrides.failure_guard_off is True
        # Original input Overrides objects are not mutated
        assert pjob_overrides.env_vars == {"FROM_YAML": "yes", "SHARED": "yaml"}
        assert pjob_overrides.work_dir == ""

    def test_get_variable_values(self, mock_configs):
        """Test getting variable values."""
        manager = Mock()
        manager.config_exists.return_value = True

        def load_config(kind, code):
            if kind == "agent":
                return mock_configs["agent"]
            elif kind == "workflow":
                return mock_configs["workflow"]
            elif kind == "variable":
                return mock_configs["variable"]
            return {}

        manager.load_config.side_effect = load_config

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_variable="test-var",
            config_store=manager,
        )

        values = bundle.get_variable_values()
        assert values["name"] == "World"

    def test_get_env_variables(self, mock_configs):
        """Test getting environment variables."""
        manager = Mock()
        manager.config_exists.return_value = True

        def load_config(kind, code):
            if kind == "agent":
                return mock_configs["agent"]
            elif kind == "workflow":
                return mock_configs["workflow"]
            elif kind == "env":
                return mock_configs["env"]
            return {}

        manager.load_config.side_effect = load_config

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_env="test-env",
            config_store=manager,
        )

        env_vars = bundle.get_env_variables()
        assert env_vars["DEBUG"] == "false"

    def test_build_kimi_command(self, mock_configs):
        """Test building Kimi command."""
        manager = Mock()
        manager.config_exists.return_value = True

        def load_config(kind, code):
            if kind == "agent":
                return mock_configs["agent"]
            elif kind == "workflow":
                return mock_configs["workflow"]
            return {}

        manager.load_config.side_effect = load_config

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            config_store=manager,
        )

        prompt_file = Path("/tmp/prompt.md")
        cmd = bundle.build_command(prompt_file)

        assert "kimi" in cmd
        assert "kimi-cli" not in cmd
        assert "--print" not in cmd
        assert "--prompt" in cmd
        assert str(prompt_file) in cmd

    def test_to_summary(self, mock_configs):
        """Test getting summary."""
        manager = Mock()
        manager.config_exists.return_value = True
        manager.load_config.side_effect = lambda kind, code: mock_configs.get(kind, {})

        bundle = ConfigBundle.resolve(
            pjob_agent="test-agent",
            pjob_workflow="test-workflow",
            pjob_variable="test-var",
            pjob_env="test-env",
            pjob_pmg="test-pmg",
            config_store=manager,
        )

        summary = bundle.to_summary()

        assert summary["agent"]["code"] == "test-agent"
        assert summary["workflow"]["code"] == "test-workflow"
        assert summary["variable"]["code"] == "test-var"
        assert summary["env"]["code"] == "test-env"
        assert summary["pmg"]["code"] == "test-pmg"

    def test_build_command_forwards_runtime_args(self, isolated_zima_home):
        """Runtime args must reach the agent builder as extra_args (#213)."""
        from zima.models.agent import AgentConfig
        from zima.models.config_bundle import ConfigBundle

        agent = AgentConfig.create("a1", "A1", "pi", parameters={})
        bundle = ConfigBundle(agent=agent)

        cmd = bundle.build_command(
            prompt_file=Path("/tmp/prompt.md"),
            runtime_args={"sessionDir": "/tmp/exec/pi-sessions"},
        )

        assert "--session-dir" in cmd
        assert cmd[cmd.index("--session-dir") + 1] == "/tmp/exec/pi-sessions"
