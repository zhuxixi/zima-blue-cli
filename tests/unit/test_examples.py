"""Tests for example YAML templates."""

from __future__ import annotations

import pytest
import yaml

from zima.execution.template_renderer import render_workflow_template
from zima.models.agent import AgentConfig
from zima.models.env import EnvConfig
from zima.models.pjob import PJobConfig
from zima.models.pmg import PMGConfig
from zima.models.variable import VariableConfig
from zima.models.workflow import WorkflowConfig
from zima.templates.examples import (
    AGENT_EXAMPLE,
    AGY_AGENT_EXAMPLE,
    ENV_EXAMPLE,
    EXAMPLES,
    PJOB_EXAMPLE,
    PMG_EXAMPLE,
    REVIEWER_PJOB,
    REVIEWER_VARIABLES,
    REVIEWER_WORKFLOW,
    VALID_KINDS,
    VARIABLE_EXAMPLE,
    WORKFLOW_EXAMPLE,
)

# Mapping from kind string to model class and example constant
KIND_MODEL_MAP = {
    "agent": (AgentConfig, AGENT_EXAMPLE),
    "workflow": (WorkflowConfig, WORKFLOW_EXAMPLE),
    "variable": (VariableConfig, VARIABLE_EXAMPLE),
    "env": (EnvConfig, ENV_EXAMPLE),
    "pmg": (PMGConfig, PMG_EXAMPLE),
    "pjob": (PJobConfig, PJOB_EXAMPLE),
}


def _get_first_example(kind: str) -> str:
    """Get the first (default) example for a given kind."""
    return list(EXAMPLES[kind].values())[0]


class TestExamplesStructure:
    """Parametrized tests for YAML structure correctness."""

    @pytest.mark.parametrize("kind", list(EXAMPLES.keys()))
    def test_example_is_valid_yaml(self, kind: str):
        """Each example must parse as valid YAML."""
        for example_yaml in EXAMPLES[kind].values():
            data = yaml.safe_load(example_yaml)
            assert isinstance(data, dict)

    @pytest.mark.parametrize("kind", list(EXAMPLES.keys()))
    def test_example_has_required_top_level_fields(self, kind: str):
        """Each example must have apiVersion, kind, metadata, spec."""
        for example_yaml in EXAMPLES[kind].values():
            data = yaml.safe_load(example_yaml)
            assert "apiVersion" in data, f"{kind}: missing apiVersion"
            assert "kind" in data, f"{kind}: missing kind"
            assert "metadata" in data, f"{kind}: missing metadata"
            assert "spec" in data, f"{kind}: missing spec"

    @pytest.mark.parametrize("kind", list(EXAMPLES.keys()))
    def test_example_metadata_has_code_and_name(self, kind: str):
        """Each example metadata must have code and name."""
        for example_yaml in EXAMPLES[kind].values():
            data = yaml.safe_load(example_yaml)
            metadata = data["metadata"]
            assert "code" in metadata, f"{kind}: metadata missing code"
            assert "name" in metadata, f"{kind}: metadata missing name"
            assert metadata["code"], f"{kind}: metadata.code is empty"
            assert metadata["name"], f"{kind}: metadata.name is empty"

    @pytest.mark.parametrize("kind", list(EXAMPLES.keys()))
    def test_example_kind_matches_entity(self, kind: str):
        """Each example kind field must match its entity type (capitalized)."""
        kind_map = {
            "agent": "Agent",
            "workflow": "Workflow",
            "variable": "Variable",
            "env": "Env",
            "pmg": "PMG",
            "pjob": "PJob",
            "schedule": "Schedule",
            "route": "Route",
            "source": "Source",
        }
        for example_yaml in EXAMPLES[kind].values():
            data = yaml.safe_load(example_yaml)
            assert (
                data["kind"] == kind_map[kind]
            ), f"{kind}: kind={data['kind']}, expected={kind_map[kind]}"


class TestExamplesCoverage:
    """Tests for EXAMPLES dict coverage."""

    def test_examples_covers_all_six_kinds(self):
        """EXAMPLES dict must contain all entity kinds."""
        expected = {
            "agent",
            "workflow",
            "variable",
            "env",
            "pmg",
            "pjob",
            "schedule",
            "route",
            "source",
        }
        assert set(EXAMPLES.keys()) == expected

    def test_valid_kinds_constant(self):
        """VALID_KINDS must be the correct set of kind strings."""
        expected = {
            "Agent",
            "Workflow",
            "Variable",
            "Env",
            "PMG",
            "PJob",
            "Schedule",
            "Route",
            "Source",
        }
        assert VALID_KINDS == expected

    def test_valid_kinds_size(self):
        """VALID_KINDS must have the correct number of entries."""
        assert len(VALID_KINDS) == 9


class TestAgentRoundTrip:
    """Round-trip test for Agent example."""

    def test_agent_from_dict(self):
        data = yaml.safe_load(AGENT_EXAMPLE)
        config = AgentConfig.from_dict(data)
        assert config.kind == "Agent"
        assert config.metadata.code == "my-agent"
        assert config.metadata.name == "My Agent"
        assert config.type == "kimi"
        assert config.parameters["model"] == "moonshot-v1-8k"
        assert config.defaults["workflow"] == "my-workflow"
        assert config.defaults["env"] == "my-env"
        assert config.is_valid()


class TestWorkflowRoundTrip:
    """Round-trip test for Workflow example."""

    def test_workflow_from_dict(self):
        data = yaml.safe_load(WORKFLOW_EXAMPLE)
        config = WorkflowConfig.from_dict(data)
        assert config.kind == "Workflow"
        assert config.metadata.code == "my-workflow"
        assert config.metadata.name == "My Workflow"
        assert config.format == "jinja2"
        assert "{{ role }}" in config.template
        assert "{{ task }}" in config.template
        assert len(config.variables) == 2
        assert config.variables[0].name == "role"
        assert config.variables[0].required is True
        assert config.variables[1].name == "task"
        assert "example" in config.tags
        assert config.version == "1.0.0"
        assert config.is_valid()


class TestVariableRoundTrip:
    """Round-trip test for Variable example."""

    def test_variable_from_dict(self):
        data = yaml.safe_load(VARIABLE_EXAMPLE)
        config = VariableConfig.from_dict(data)
        assert config.kind == "Variable"
        assert config.metadata.code == "my-variables"
        assert config.metadata.name == "My Variables"
        assert config.for_workflow == "my-workflow"
        assert config.values["role"] == "senior developer"
        assert config.values["task"] == "code review"
        assert config.is_valid()


class TestEnvRoundTrip:
    """Round-trip test for Env example."""

    def test_env_from_dict(self):
        data = yaml.safe_load(ENV_EXAMPLE)
        config = EnvConfig.from_dict(data)
        assert config.kind == "Env"
        assert config.metadata.code == "my-env"
        assert config.metadata.name == "My Environment"
        assert config.for_type == "kimi"
        assert config.variables["DEBUG"] == "false"
        assert len(config.secrets) == 1
        assert config.secrets[0].name == "API_KEY"
        assert config.secrets[0].source == "env"
        assert config.secrets[0].key == "MY_API_KEY"
        assert config.override_existing is False
        assert config.is_valid()


class TestPMGRoundTrip:
    """Round-trip test for PMG example."""

    def test_pmg_from_dict(self):
        data = yaml.safe_load(PMG_EXAMPLE)
        config = PMGConfig.from_dict(data)
        assert config.kind == "PMG"
        assert config.metadata.code == "my-pmg"
        assert config.metadata.name == "My Parameter Group"
        assert "kimi" in config.for_types
        assert "claude" in config.for_types
        assert len(config.parameters) == 2
        # verbose flag
        assert config.parameters[0].name == "verbose"
        assert config.parameters[0].type == "flag"
        assert config.parameters[0].enabled is True
        # model long param
        assert config.parameters[1].name == "model"
        assert config.parameters[1].type == "long"
        assert config.parameters[1].value == "moonshot-v1-8k"
        assert config.is_valid()


class TestPJobRoundTrip:
    """Round-trip test for PJob example."""

    def test_pjob_from_dict(self):
        data = yaml.safe_load(PJOB_EXAMPLE)
        config = PJobConfig.from_dict(data)
        assert config.kind == "PJob"
        assert config.metadata.code == "my-job"
        assert config.metadata.name == "My Job"
        assert "example" in config.metadata.labels
        assert config.spec.agent == "my-agent"
        assert config.spec.workflow == "my-workflow"
        assert config.spec.variable == "my-variables"
        assert config.spec.env == "my-env"
        assert config.spec.pmg == "my-pmg"
        assert config.spec.execution.work_dir == "."
        assert config.spec.execution.timeout == 600
        assert config.spec.execution.keep_temp is False
        assert config.spec.output.save_to == "./output.md"
        assert config.spec.output.format == "raw"
        assert config.spec.output.append is False
        assert config.is_valid()


class TestReviewerWorkflow:
    """Tests for the reviewer-cr workflow template."""

    def test_reviewer_workflow_exists(self):
        assert "reviewer-cr" in EXAMPLES["workflow"]

    def test_reviewer_workflow_renders(self):
        wf_yaml = EXAMPLES["workflow"]["reviewer-cr"]
        data = yaml.safe_load(wf_yaml)
        wf = WorkflowConfig.from_dict(data)

        rendered = render_workflow_template(
            wf.template,
            wf.format,
            {
                "repo": "owner/repo",
                "pr_number": "42",
                "pr_title": "Fix bug",
                "pr_diff": "+some code",
            },
            wf._get_default_values(),
        )
        assert "owner/repo" in rendered
        assert "zima-review" in rendered
        assert "<verdict>" in rendered

    def test_reviewer_workflow_has_required_variables(self):
        wf_yaml = EXAMPLES["workflow"]["reviewer-cr"]
        data = yaml.safe_load(wf_yaml)
        wf = WorkflowConfig.from_dict(data)

        var_names = {v.name for v in wf.variables}
        assert var_names == {"repo", "pr_number", "pr_title", "pr_diff"}

        for v in wf.variables:
            assert v.required is True

    def test_reviewer_workflow_is_valid(self):
        wf_yaml = EXAMPLES["workflow"]["reviewer-cr"]
        data = yaml.safe_load(wf_yaml)
        wf = WorkflowConfig.from_dict(data)
        assert wf.is_valid()

    def test_reviewer_workflow_constant_matches_dict(self):
        assert REVIEWER_WORKFLOW == EXAMPLES["workflow"]["reviewer-cr"]


class TestReviewerPJob:
    """Tests for the reviewer PJob template."""

    def test_reviewer_pjob_exists(self):
        assert "reviewer" in EXAMPLES["pjob"]

    def test_reviewer_pjob_valid(self):
        data = yaml.safe_load(REVIEWER_PJOB)
        config = PJobConfig.from_dict(data)
        assert config.kind == "PJob"
        assert config.metadata.code == "reviewer"
        assert config.metadata.name == "PR Reviewer"
        assert config.spec.agent == "kimi-standard"
        assert config.spec.workflow == "reviewer-cr"
        assert config.spec.variable == "reviewer-vars"
        assert len(config.spec.actions.pre_exec) == 1
        # Pre action: scan_pr
        assert config.spec.actions.pre_exec[0].type == "scan_pr"
        assert config.spec.actions.pre_exec[0].repo == "{{repo}}"
        assert config.spec.actions.pre_exec[0].label == "zima:needs-review"
        assert len(config.spec.actions.post_exec) == 2
        # First action: success -> add_label
        assert config.spec.actions.post_exec[0].condition == "success"
        assert config.spec.actions.post_exec[0].type == "add_label"
        assert config.spec.actions.post_exec[0].add_labels == []
        assert config.spec.actions.post_exec[0].remove_labels == [
            "zima:needs-review",
            "zima:needs-fix",
        ]
        assert config.spec.actions.post_exec[0].repo == "{{repo}}"
        assert config.spec.actions.post_exec[0].issue == "{{pr_number}}"
        # Second action: failure -> add_label
        assert config.spec.actions.post_exec[1].condition == "failure"
        assert config.spec.actions.post_exec[1].type == "add_label"
        assert "zima:needs-fix" in config.spec.actions.post_exec[1].add_labels
        assert config.spec.actions.post_exec[1].repo == "{{repo}}"
        assert config.spec.actions.post_exec[1].issue == "{{pr_number}}"
        # Both actions require a review signal (#201) — no mislabeling when
        # the agent never produced a review (e.g. E2BIG startup failure)
        assert config.spec.actions.post_exec[0].require_review is True
        assert config.spec.actions.post_exec[1].require_review is True
        assert config.is_valid()

    def test_reviewer_pjob_constant_matches_dict(self):
        assert REVIEWER_PJOB == EXAMPLES["pjob"]["reviewer"]


class TestReviewerVariables:
    """Tests for the reviewer variable template."""

    def test_reviewer_vars_exists(self):
        assert "reviewer-vars" in EXAMPLES["variable"]

    def test_reviewer_vars_valid(self):
        data = yaml.safe_load(REVIEWER_VARIABLES)
        config = VariableConfig.from_dict(data)
        assert config.kind == "Variable"
        assert config.metadata.code == "reviewer-vars"
        assert config.metadata.name == "Reviewer Variables"
        assert set(config.values.keys()) == {"repo", "pr_number", "pr_title", "pr_diff"}
        assert config.values["repo"] == ""
        assert config.values["pr_number"] == ""
        assert config.values["pr_title"] == ""
        assert config.values["pr_diff"] == ""
        assert config.is_valid()

    def test_reviewer_vars_constant_matches_dict(self):
        assert REVIEWER_VARIABLES == EXAMPLES["variable"]["reviewer-vars"]


class TestAgyAgentExample:
    """Tests for the Antigravity CLI (agy) agent example template."""

    def test_agy_example_exists_and_matches_constant(self):
        assert "my-agy-agent" in EXAMPLES["agent"]
        assert EXAMPLES["agent"]["my-agy-agent"] == AGY_AGENT_EXAMPLE

    def test_agy_example_is_valid_agent_config(self):
        data = yaml.safe_load(AGY_AGENT_EXAMPLE)
        config = AgentConfig.from_dict(data)
        assert config.type == "agy"
        assert config.parameters["mode"] == "plan"
        assert config.parameters["outputFormat"] == "text"
        assert config.is_valid()
