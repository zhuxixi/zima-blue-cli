"""Unit tests for declarative RouteConfig YAML entity (#319)."""

from __future__ import annotations

from zima.config.manager import ConfigManager
from zima.models.pjob import PJobConfig
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.templates.examples import EXAMPLES, VALID_KINDS


class TestRouteConfigModel:
    def test_yaml_round_trip_and_example_valid(self):
        route = RouteConfig.create(
            code="github-zima-cr",
            name="Zima CR Route",
            description="Review PRs on zima-blue-cli",
            priority=10,
            stop_on_match=True,
            match=RouteMatch(
                source="github",
                event_types=["pull_request.labeled"],
                repos=["zhuxixi/zima-blue-cli"],
                payload={"label": "zima:needs-review"},
            ),
            auth=RouteAuth(allowed_actors=["elling", "zhuxixi"]),
            pjob="zima-pi-cr-job",
            variables={"repo": "{{ payload.repo }}", "pr_number": "{{ payload.pr_number }}"},
        )
        assert route.validate() == []

        yaml_text = route.to_yaml()
        loaded = RouteConfig.from_yaml(yaml_text)
        assert loaded.kind == "Route"
        assert loaded.metadata.code == "github-zima-cr"
        assert loaded.priority == 10
        assert loaded.stop_on_match is True
        assert loaded.match.source == "github"
        assert loaded.match.event_types == ["pull_request.labeled"]
        assert loaded.match.repos == ["zhuxixi/zima-blue-cli"]
        assert loaded.match.payload == {"label": "zima:needs-review"}
        assert loaded.auth.allowed_actors == ["elling", "zhuxixi"]
        assert loaded.auth.allow_any_actor is False
        assert loaded.target.pjob == "zima-pi-cr-job"
        assert loaded.target.variables == {
            "repo": "{{ payload.repo }}",
            "pr_number": "{{ payload.pr_number }}",
        }

        # Example YAML in templates/examples.py must also parse and validate cleanly
        assert "Route" in VALID_KINDS
        example = RouteConfig.from_yaml(EXAMPLES["route"]["github-cr-route"])
        assert example.validate() == []

    def test_validation_rejects_wildcard_actor_and_invalid_fields(self, isolated_zima_home):
        bad = RouteConfig.create(
            code="BAD_CODE",
            name="",
            pjob="not_valid_pjob!",
            priority=True,  # type: ignore[arg-type]
            auth=RouteAuth(allowed_actors=["*"]),
            variables={"": 123},  # type: ignore[dict-item]
        )
        errors = bad.validate()
        assert any("metadata.code" in e for e in errors)
        assert any("metadata.name" in e for e in errors)
        assert any("spec.priority" in e for e in errors)
        assert any("cannot contain wildcards" in e for e in errors)
        assert any("spec.target.pjob" in e for e in errors)
        assert any("spec.target.variables" in e for e in errors)

        # resolve_refs checks target PJob existence
        manager = ConfigManager()
        valid_route = RouteConfig.create(
            code="r-ref",
            name="Ref Check",
            pjob="missing-pjob",
        )
        assert valid_route.validate(resolve_refs=False) == []
        ref_errors = valid_route.validate(resolve_refs=True, config_store=manager)
        assert any("Target PJob 'missing-pjob' not found" in e for e in ref_errors)

        pjob = PJobConfig.create(code="missing-pjob", name="Now Exists", agent="a", workflow="w")
        manager.save_config("pjob", "missing-pjob", pjob.to_dict())
        assert valid_route.validate(resolve_refs=True, config_store=manager) == []

    def test_config_manager_crud_for_route_kind(self, isolated_zima_home):
        manager = ConfigManager()
        route = RouteConfig.create(code="my-route", name="My Route", pjob="zima-cr")
        path = manager.save_config("route", "my-route", route.to_dict())
        assert path.exists()
        assert manager.config_exists("route", "my-route")
        loaded = RouteConfig.from_dict(manager.load_config("route", "my-route"))
        assert loaded.metadata.code == "my-route"
        assert loaded.auth.allow_any_actor is False  # fail-closed default
