"""Unit tests for AgentConfig model."""

import sys
from pathlib import Path

import pytest

from tests.base import TestIsolator
from zima.models.agent import AGENT_PARAMETER_TEMPLATES, VALID_AGENT_TYPES, AgentConfig, Metadata


class TestAgentConfigCreation(TestIsolator):
    """Test AgentConfig creation."""

    def test_create_kimi_agent(self):
        """Test creating Kimi agent."""
        config = AgentConfig.create(code="kimi-agent", name="Kimi Agent", agent_type="kimi")

        assert config.metadata.code == "kimi-agent"
        assert config.metadata.name == "Kimi Agent"
        assert config.type == "kimi"
        assert "model" not in config.parameters
        assert config.parameters["outputFormat"] == "text"
        assert "yolo" not in config.parameters

    def test_create_claude_agent(self):
        """Test creating Claude agent."""
        config = AgentConfig.create(code="claude-agent", name="Claude Agent", agent_type="claude")

        assert config.type == "claude"
        assert "model" not in config.parameters
        assert config.parameters["maxTurns"] == 100

    def test_create_pi_agent(self):
        """Test creating a pi agent."""
        config = AgentConfig.create(code="pi-agent", name="Pi Agent", agent_type="pi")

        assert config.type == "pi"
        assert config.metadata.code == "pi-agent"

    def test_pi_default_parameters(self):
        """Test pi agent gets default parameters merged (thinking max, text, tools)."""
        config = AgentConfig.create("test", "Test", "pi")

        assert config.parameters["thinking"] == "max"
        assert "noSession" not in config.parameters
        assert config.parameters["outputFormat"] == "text"
        assert config.parameters["tools"] == ["read", "bash", "grep", "find", "ls"]
        assert config.parameters["noContextFiles"] is False

    def test_create_with_custom_params(self):
        """Test creating with custom parameters."""
        config = AgentConfig.create(
            code="custom",
            name="Custom",
            agent_type="kimi",
            parameters={"model": "kimi-custom", "customParam": "value"},
        )

        assert config.parameters["model"] == "kimi-custom"
        assert config.parameters["customParam"] == "value"
        # Other defaults still present
        assert "outputFormat" in config.parameters

    def test_create_with_defaults(self):
        """Test creating with default references."""
        config = AgentConfig.create(
            code="test",
            name="Test",
            agent_type="kimi",
            defaults={"workflow": "default-workflow", "env": "default-env"},
        )

        assert config.defaults["workflow"] == "default-workflow"
        assert config.defaults["env"] == "default-env"

    def test_create_with_description(self):
        """Test creating with description."""
        config = AgentConfig.create(
            code="test", name="Test", agent_type="kimi", description="Test description"
        )

        assert config.metadata.description == "Test description"

    def test_create_invalid_type(self):
        """Test creating with invalid agent type."""
        with pytest.raises(ValueError, match="Invalid agent type"):
            AgentConfig.create(code="test", name="Test", agent_type="invalid")

    def test_create_openai_not_supported(self):
        """Test that openai type is not supported."""
        with pytest.raises(ValueError, match="Invalid agent type"):
            AgentConfig.create(code="test", name="Test", agent_type="openai")

    def test_create_custom_not_supported(self):
        """Test that custom type is not supported."""
        with pytest.raises(ValueError, match="Invalid agent type"):
            AgentConfig.create(code="test", name="Test", agent_type="custom")


class TestAgentConfigValidation(TestIsolator):
    """Test AgentConfig validation."""

    def test_validate_valid_kimi(self):
        """Test valid Kimi config."""
        config = AgentConfig.create("test", "Test", "kimi")
        errors = config.validate()
        assert errors == []

    def test_validate_valid_claude(self):
        """Test valid Claude config."""
        config = AgentConfig.create("test", "Test", "claude")
        errors = config.validate()
        assert errors == []

    def test_validate_missing_code(self):
        """Test validation with missing code."""
        config = AgentConfig(type="kimi", metadata=Metadata(name="Test"))
        errors = config.validate()
        assert any("code is required" in e for e in errors)

    def test_validate_missing_name(self):
        """Test validation with missing name."""
        config = AgentConfig(type="kimi", metadata=Metadata(code="test"))
        errors = config.validate()
        assert any("name is required" in e for e in errors)

    def test_validate_invalid_code_format(self):
        """Test validation with invalid code format."""
        config = AgentConfig.create("Invalid_Code", "Test", "kimi")
        errors = config.validate()
        assert any("invalid format" in e for e in errors)

    def test_validate_missing_type(self):
        """Test validation with missing type."""
        config = AgentConfig(metadata=Metadata(code="test", name="Test"), type="")
        errors = config.validate()
        assert any("type is required" in e for e in errors)

    def test_validate_invalid_type(self):
        """Test validation with invalid type."""
        # Direct creation to bypass type check in create()
        config = AgentConfig(metadata=Metadata(code="test", name="Test"), type="invalid")
        errors = config.validate()
        assert any("not valid" in e for e in errors)

    def test_is_valid_true(self):
        """Test is_valid returns True."""
        config = AgentConfig.create("test", "Test", "kimi")
        assert config.is_valid() is True

    def test_is_valid_false(self):
        """Test is_valid returns False."""
        config = AgentConfig()  # Missing required fields
        assert config.is_valid() is False


class TestAgentConfigSerialization(TestIsolator):
    """Test AgentConfig serialization."""

    def test_to_dict(self):
        """Test converting to dictionary."""
        config = AgentConfig.create(
            "test", "Test", "kimi", description="Desc", defaults={"workflow": "wf1"}
        )

        data = config.to_dict()

        assert data["kind"] == "Agent"
        assert data["metadata"]["code"] == "test"
        assert data["metadata"]["name"] == "Test"
        assert data["metadata"]["description"] == "Desc"
        assert data["spec"]["type"] == "kimi"
        assert data["spec"]["defaults"]["workflow"] == "wf1"
        assert "parameters" in data["spec"]

    def test_from_dict(self):
        """Test creating from dictionary."""
        data = {
            "apiVersion": "zima.io/v1",
            "kind": "Agent",
            "metadata": {"code": "from-dict", "name": "From Dict", "description": "Test"},
            "spec": {
                "type": "claude",
                "parameters": {"model": "custom"},
                "defaults": {"env": "env1"},
            },
            "createdAt": "2026-01-01T00:00:00Z",
            "updatedAt": "2026-01-01T00:00:00Z",
        }

        config = AgentConfig.from_dict(data)

        assert config.metadata.code == "from-dict"
        assert config.type == "claude"
        assert config.parameters["model"] == "custom"
        assert config.defaults["env"] == "env1"

    def test_from_yaml_file(self, tmp_path):
        """Test loading from YAML file."""
        yaml_content = """
apiVersion: zima.io/v1
kind: Agent
metadata:
  code: yaml-agent
  name: YAML Agent
  description: From YAML
spec:
  type: claude
  parameters:
    model: claude-sonnet
  defaults:
    workflow: wf1
"""
        yaml_file = tmp_path / "agent.yaml"
        yaml_file.write_text(yaml_content)

        config = AgentConfig.from_yaml_file(yaml_file)

        assert config.metadata.code == "yaml-agent"
        assert config.type == "claude"
        assert config.parameters["model"] == "claude-sonnet"

    def test_from_yaml_file_not_found(self, tmp_path):
        """Test loading from non-existent file."""
        with pytest.raises(FileNotFoundError):
            AgentConfig.from_yaml_file(tmp_path / "nonexistent.yaml")


class TestAgentConfigCommandBuilding(TestIsolator):
    """Test CLI command building."""

    def test_get_cli_template_kimi(self):
        """Test getting Kimi command template."""
        config = AgentConfig.create("test", "Test", "kimi")
        template = config.get_cli_command_template()

        assert template[0] == "kimi"
        assert "kimi-cli" not in template
        assert "--print" not in template

    def test_get_cli_template_claude(self):
        """Test getting Claude command template."""
        config = AgentConfig.create("test", "Test", "claude")
        template = config.get_cli_command_template()

        assert "claude" in template
        assert "-p" in template

    def test_build_kimi_command(self):
        """Test building Kimi command."""
        config = AgentConfig.create("test", "Test", "kimi", parameters={"model": "kimi-custom"})

        cmd = config.build_command(prompt_file="/tmp/prompt.md")

        assert "kimi" in cmd
        assert "kimi-cli" not in cmd
        assert "--prompt" in cmd
        assert "/tmp/prompt.md" in cmd
        assert "--model" in cmd
        assert "kimi-custom" in cmd
        assert "--output-format" in cmd
        assert "text" in cmd
        # Kimi Code CLI does not support --work-dir; cwd is handled by subprocess
        assert "--work-dir" not in cmd

    def test_build_claude_command(self):
        """Test building Claude command."""
        config = AgentConfig.create("test", "Test", "claude", parameters={"maxTurns": 50})

        cmd = config.build_command(prompt_file=Path("/tmp/prompt.md"))

        assert "claude" in cmd
        assert "-p" in cmd
        # Claude receives prompt via stdin pipe, not --prompt flag
        assert "--prompt" not in cmd
        # Claude CLI has no --work-dir or --cwd flag; cwd is set via subprocess
        assert "--work-dir" not in cmd
        assert "--cwd" not in cmd
        assert "--max-turns" in cmd
        assert "50" in cmd

    def test_pi_needs_stdin_pipe(self):
        """Test pi agent receives prompt via stdin (like claude)."""
        config = AgentConfig.create("test", "Test", "pi")

        assert config.needs_stdin_pipe is True

    def test_build_pi_command(self):
        """Test pi command construction with all flags."""
        config = AgentConfig.create(
            "test",
            "Test",
            "pi",
            parameters={
                "provider": "ollama",
                "model": "deepseek-v4-flash:0731-cloud",
                "thinking": "max",
                "outputFormat": "text",
                "tools": ["read", "bash", "grep", "find", "ls"],
            },
        )

        cmd = config.build_command()

        assert cmd[0] == "pi"
        assert "-p" in cmd
        assert "--provider" in cmd and "ollama" in cmd
        assert "--model" in cmd and "deepseek-v4-flash:0731-cloud" in cmd
        assert "--thinking" in cmd and "max" in cmd
        assert "--no-session" not in cmd
        assert "--session-dir" not in cmd  # only injected when provided at runtime
        assert "--mode" in cmd and "text" in cmd
        assert "--tools" in cmd and "read,bash,grep,find,ls" in cmd

    def test_build_pi_command_injects_session_dir(self):
        """sessionDir extra arg becomes --session-dir (#213)."""
        config = AgentConfig.create("test", "Test", "pi", parameters={})

        cmd = config.build_command(extra_args={"sessionDir": "/tmp/zima-exec/pi-sessions"})

        assert "--session-dir" in cmd
        assert cmd[cmd.index("--session-dir") + 1] == "/tmp/zima-exec/pi-sessions"
        assert "--no-session" not in cmd

    def test_build_pi_command_ignores_residual_no_session(self):
        """Legacy `noSession: true` in user YAML must not resurrect --no-session."""
        config = AgentConfig.create("test", "Test", "pi", parameters={"noSession": True})

        cmd = config.build_command()

        assert "--no-session" not in cmd

    def test_build_pi_command_no_work_dir(self):
        """Test pi command does NOT pass work-dir/cwd (relies on Popen cwd, per PR #71)."""
        config = AgentConfig.create("test", "Test", "pi", parameters={"workDir": "/tmp"})

        cmd = config.build_command()

        assert "--work-dir" not in cmd
        assert "--cwd" not in cmd

    def test_build_pi_command_no_model_by_default(self):
        """Test pi command omits --model when not set."""
        config = AgentConfig.create("test", "Test", "pi")
        cmd = config.build_command()

        assert "--model" not in cmd

    def test_build_pi_command_tools_as_string(self):
        """Test pi --tools accepts a comma-separated string (not silently dropped)."""
        config = AgentConfig.create("test", "Test", "pi", parameters={"tools": "read,bash,grep"})
        cmd = config.build_command()
        assert "--tools" in cmd
        assert "read,bash,grep" in cmd

    def test_build_pi_command_excludeTools_as_string(self):
        """Test pi --exclude-tools accepts a comma-separated string too."""
        config = AgentConfig.create("test", "Test", "pi", parameters={"excludeTools": "edit,write"})
        cmd = config.build_command()
        assert "--exclude-tools" in cmd
        assert "edit,write" in cmd

    def test_build_pi_command_addDirs_warns(self):
        """Test pi warns when addDirs configured (unsupported, avoid silent drop)."""
        config = AgentConfig.create("test", "Test", "pi", parameters={"addDirs": ["./extra"]})
        with pytest.warns(UserWarning, match="addDirs"):
            config.build_command()

    def test_agy_needs_stdin_pipe(self):
        """Test agy receives prompt via stdin pipe (handled by agy_wrapper)."""
        config = AgentConfig.create("test", "Test", "agy")
        assert config.needs_stdin_pipe is True

    def test_get_cli_template_agy(self):
        """Test agy CLI template invokes in-package agy_wrapper module."""
        config = AgentConfig.create("test", "Test", "agy")
        assert config.get_cli_command_template() == [
            sys.executable,
            "-m",
            "zima.execution.agy_wrapper",
        ]

    def test_build_agy_command_defaults(self):
        """Test agy defaults to --mode plan, --output-format text, no --agent."""
        config = AgentConfig.create("test", "Test", "agy")
        cmd = config.build_command(prompt_file=Path("/tmp/prompt.md"))

        assert cmd[:3] == [sys.executable, "-m", "zima.execution.agy_wrapper"]
        assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "plan"
        assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "text"
        assert "--model" not in cmd
        assert "--effort" not in cmd
        assert "--sandbox" not in cmd
        assert "--agent" not in cmd
        assert "--prompt" not in cmd
        assert "--add-dir" not in cmd

    def test_build_agy_command_full_flags(self):
        """Test agy command construction with all supported parameters."""
        config = AgentConfig.create(
            "test",
            "Test",
            "agy",
            parameters={
                "model": "gemini-4-neon-high",
                "effort": "max",
                "mode": "auto",
                "sandbox": True,
                "outputFormat": "json",
                "printTimeout": "5m",
                "addDirs": ["./src", "./tests"],
            },
        )
        cmd = config.build_command()

        assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-4-neon-high"
        assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "max"
        assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "auto"
        assert "--sandbox" in cmd
        assert "--output-format" in cmd and cmd[cmd.index("--output-format") + 1] == "json"
        assert "--print-timeout" in cmd and cmd[cmd.index("--print-timeout") + 1] == "5m"
        assert "--add-dir" in cmd and "./src" in cmd and "./tests" in cmd
        assert "--agent" not in cmd

    def test_build_agy_command_add_dirs_as_string(self):
        """Test agy --add-dir accepts a single string without silent drop."""
        config = AgentConfig.create("test", "Test", "agy", parameters={"addDirs": "./extra"})
        cmd = config.build_command()
        assert "--add-dir" in cmd
        assert cmd[cmd.index("--add-dir") + 1] == "./extra"

    def test_build_agy_command_ignores_work_dir_and_session_dir(self):
        """Test agy does not emit --work-dir, --cwd, or --session-dir."""
        config = AgentConfig.create("test", "Test", "agy", parameters={"workDir": "/tmp/repo"})
        cmd = config.build_command(
            prompt_file=Path("/tmp/prompt.md"),
            extra_args={"sessionDir": "/tmp/zima/pi-sessions"},
        )
        assert "--work-dir" not in cmd
        assert "--cwd" not in cmd
        assert "--session-dir" not in cmd
        assert "--prompt" not in cmd

    def test_build_agy_command_mock_command_override(self):
        """Test mockCommand override still takes precedence for agy."""
        config = AgentConfig.create("test", "Test", "agy", parameters={"mockCommand": ["fake-agy"]})
        cmd = config.build_command()
        assert cmd[0] == "fake-agy"
        assert "--mode" in cmd and "plan" in cmd

    def test_build_command_with_add_dirs(self):
        """Test building command with additional directories."""
        config = AgentConfig.create(
            "test", "Test", "kimi", parameters={"addDirs": ["./src", "./tests"]}
        )

        cmd = config.build_command()

        assert "--add-dir" in cmd
        assert "./src" in cmd
        assert "./tests" in cmd

    def test_build_command_with_extra_args(self):
        """Test building command with extra arguments."""
        config = AgentConfig.create("test", "Test", "kimi")

        cmd = config.build_command(extra_args={"model": "overridden-model"})

        assert "overridden-model" in cmd

    def test_build_kimi_command_no_model_by_default(self):
        """Test that --model is omitted when no model is set."""
        config = AgentConfig.create("test", "Test", "kimi")
        cmd = config.build_command()

        assert "--model" not in cmd

    def test_build_kimi_command_explicit_model(self):
        """Test that --model is included when explicitly set."""
        config = AgentConfig.create("test", "Test", "kimi", parameters={"model": "kimi-k2"})
        cmd = config.build_command()

        assert "--model" in cmd
        assert "kimi-k2" in cmd

    def test_build_claude_command_no_model_by_default(self):
        """Test that --model is omitted for claude when no model is set."""
        config = AgentConfig.create("test", "Test", "claude")
        cmd = config.build_command()

        assert "--model" not in cmd


class TestAgentConfigDefaults(TestIsolator):
    """Test default references management."""

    def test_get_default_existing(self):
        """Test getting existing default."""
        config = AgentConfig.create("test", "Test", "kimi", defaults={"workflow": "wf1"})

        assert config.get_default("workflow") == "wf1"

    def test_get_default_missing(self):
        """Test getting missing default."""
        config = AgentConfig.create("test", "Test", "kimi")

        assert config.get_default("workflow") is None
        assert config.get_default("workflow", "fallback") == "fallback"

    def test_set_default(self):
        """Test setting default."""
        config = AgentConfig.create("test", "Test", "kimi")

        config.set_default("workflow", "new-wf")

        assert config.defaults["workflow"] == "new-wf"

    def test_set_default_updates_timestamp(self):
        """Test that set_default updates timestamp."""
        import time

        config = AgentConfig.create("test", "Test", "kimi")
        old_timestamp = config.updated_at

        time.sleep(1.1)
        config.set_default("workflow", "wf1")

        assert config.updated_at != old_timestamp


class TestKimiCodeCLI(TestIsolator):
    """Tests for Kimi Code CLI command template."""

    def test_kimi_command_template(self):
        """Kimi agent uses Kimi Code CLI command."""
        agent = AgentConfig.create(code="test", name="Test", agent_type="kimi")
        cmd = agent.get_cli_command_template()
        assert cmd[0] == "kimi"
        assert "kimi-cli" not in cmd


class TestValidAgentTypes(TestIsolator):
    """Test valid agent types constant."""

    def test_valid_types(self):
        """Test that kimi, claude, pi, and agy are valid."""
        assert VALID_AGENT_TYPES == {"kimi", "claude", "pi", "agy"}
        assert "openai" not in VALID_AGENT_TYPES
        assert "custom" not in VALID_AGENT_TYPES

    def test_parameter_templates(self):
        """Test that parameter templates exist for all valid types."""
        for agent_type in VALID_AGENT_TYPES:
            assert agent_type in AGENT_PARAMETER_TEMPLATES
            assert "outputFormat" in AGENT_PARAMETER_TEMPLATES[agent_type]
