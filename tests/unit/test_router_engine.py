"""Unit tests for RouteEngine, actor fail-closed gate, legacy compiler, and RouteAuditStore (#319)."""

from __future__ import annotations

import pytest

from zima.events.envelope import EventEnvelope, now_utc_iso
from zima.models.route import RouteAuth, RouteConfig, RouteMatch
from zima.router.audit import RouteAuditStore
from zima.router.engine import (
    RouteEngine,
    compile_legacy_pjob_routes,
    render_route_variables,
)
from zima.webhook.server import PjobRoute, _route_matches


def _make_envelope(
    *,
    source: str = "github",
    event_type: str = "pull_request.labeled",
    thread_key: str = "github:pr:zhuxixi/zima-blue-cli#42",
    actor: str = "elling",
    payload: dict | None = None,
    event_id: str | None = None,
) -> EventEnvelope:
    return EventEnvelope.create(
        event_id=event_id,
        source=source,
        event_type=event_type,
        thread_key=thread_key,
        actor=actor,
        idempotency_key=f"{source}:{event_type}:{thread_key}",
        occurred_at=now_utc_iso(),
        payload=(
            payload
            if payload is not None
            else {
                "repo": "zhuxixi/zima-blue-cli",
                "pr_number": 42,
                "head_sha": "abcdef1234567890",
                "label": "zima:needs-review",
                "meta": {"env": "prod", "draft": False},
            }
        ),
    )


class TestRouteEngineMatchingAndPriority:
    def test_priority_ordering_and_stop_on_match(self):
        r_low = RouteConfig.create(
            code="fallback",
            name="Fallback",
            pjob="generic-job",
            priority=200,
            match=RouteMatch(source="github"),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        r_high = RouteConfig.create(
            code="specific-cr",
            name="Specific CR",
            pjob="zima-cr",
            priority=10,
            stop_on_match=True,
            match=RouteMatch(
                source="github",
                event_types=["pull_request.*"],
                repos=["zhuxixi/*"],
                payload={"label": "zima:needs-review", "meta.env": "prod", "meta.draft": False},
            ),
            auth=RouteAuth(allowed_actors=["Elling"]),  # case-insensitive match
            variables={
                "repo": "{{ payload.repo }}",
                "pr_number": "{{ payload.pr_number }}",
                "summary": "{{ source }}:{{ actor }}:{{ payload.meta.env }}",
                "missing": "{{ payload.nope }}",
            },
        )
        r_disabled = RouteConfig.create(
            code="disabled-rule",
            name="Disabled",
            pjob="other",
            priority=1,
            enabled=False,
            match=RouteMatch(source="github"),
            auth=RouteAuth(allow_any_actor=True),
        )

        engine = RouteEngine([r_low, r_high, r_disabled])
        ev = _make_envelope()
        result = engine.evaluate(ev)

        assert result.outcome == "matched"
        assert [m.route_code for m in result.matched] == ["specific-cr"]
        assert result.matched[0].pjob_code == "zima-cr"
        assert result.matched[0].variables == {
            "repo": "zhuxixi/zima-blue-cli",
            "pr_number": "42",
            "summary": "github:elling:prod",
            "missing": "",
        }
        assert result.denied == ()
        skipped_map = {s.route_code: s.reason for s in result.skipped}
        assert "disabled" in skipped_map["disabled-rule"]
        assert "stopOnMatch" in skipped_map["fallback"]

    def test_fail_closed_actor_allowlist_denies_empty_and_unknown_actors(self):
        r_empty = RouteConfig.create(
            code="empty-allowlist",
            name="Empty Allowlist",
            pjob="job-a",
            priority=10,
            match=RouteMatch(source="github"),
            auth=RouteAuth(),  # empty allowedActors + allowAnyActor=False -> fail-closed
        )
        r_explicit = RouteConfig.create(
            code="explicit-allowlist",
            name="Explicit Allowlist",
            pjob="job-b",
            priority=20,
            match=RouteMatch(source="github"),
            auth=RouteAuth(allowed_actors=["elling", "maintainer"]),
        )
        engine = RouteEngine([r_empty, r_explicit])

        # Stranger rejected by BOTH routes (fail-closed)
        stranger_res = engine.evaluate(_make_envelope(actor="random-user"))
        assert stranger_res.outcome == "denied"
        assert stranger_res.matched == ()
        assert len(stranger_res.denied) == 2
        assert "empty allowedActors (fail-closed)" in stranger_res.denied[0].reason
        assert "not in allowedActors" in stranger_res.denied[1].reason

        # Authorized actor passes r_explicit while r_empty remains fail-closed
        allowed_res = engine.evaluate(_make_envelope(actor="elling"))
        assert allowed_res.outcome == "matched"
        assert [m.route_code for m in allowed_res.matched] == ["explicit-allowlist"]
        assert [d.route_code for d in allowed_res.denied] == ["empty-allowlist"]

    def test_stop_on_match_prevents_denied_actor_falling_through_to_catchall(self):
        r_prod = RouteConfig.create(
            code="prod-locked",
            name="Prod Locked",
            pjob="prod-job",
            priority=10,
            stop_on_match=True,
            match=RouteMatch(source="github", repos=["zhuxixi/zima-blue-cli"]),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        r_catchall = RouteConfig.create(
            code="catchall",
            name="Catchall",
            pjob="catchall-job",
            priority=100,
            match=RouteMatch(source="github"),
            auth=RouteAuth(allow_any_actor=True),
        )
        engine = RouteEngine([r_prod, r_catchall])
        res = engine.evaluate(_make_envelope(actor="intruder"))
        assert res.outcome == "denied"
        assert res.matched == ()
        assert [d.route_code for d in res.denied] == ["prod-locked"]
        assert any(s.route_code == "catchall" and "stopOnMatch" in s.reason for s in res.skipped)

    def test_channel_and_non_github_payload_matching(self):
        route = RouteConfig.create(
            code="feishu-ops",
            name="Feishu Ops",
            pjob="ops-agent",
            match=RouteMatch(
                source="feishu",
                event_types=["im.message.receive_v1"],
                channels=["oc_ops_*"],
                payload={"text": "*deploy*"},
            ),
            auth=RouteAuth(allowed_actors=["ou_alice"]),
            variables={"chat_id": "{{ payload.chat_id }}", "thread_key": "{{ thread_key }}"},
        )
        engine = RouteEngine([route])
        ev = _make_envelope(
            source="feishu",
            event_type="im.message.receive_v1",
            thread_key="feishu:thread:oc_ops_123:om_9",
            actor="ou_alice",
            payload={"chat_id": "oc_ops_123", "text": "please deploy staging"},
        )
        res = engine.evaluate(ev)
        assert res.outcome == "matched"
        assert res.matched[0].variables == {
            "chat_id": "oc_ops_123",
            "thread_key": "feishu:thread:oc_ops_123:om_9",
        }

        # Non-matching text -> skipped (no_match, NOT denied)
        ev2 = _make_envelope(
            source="feishu",
            event_type="im.message.receive_v1",
            thread_key="feishu:thread:oc_ops_123:om_10",
            actor="ou_stranger",
            payload={"chat_id": "oc_ops_123", "text": "hello"},
        )
        res2 = engine.evaluate(ev2)
        assert res2.outcome == "no_match"
        assert res2.denied == ()

    def test_template_renderer_is_safe_against_expression_injection(self):
        ev = _make_envelope(payload={"repo": "o/r", "evil": "{{ 7 * 7 }}"})
        rendered = render_route_variables(
            {"a": "{{ payload.evil }}", "b": "{{ __class__.__mro__ }}"},
            ev,
        )
        # Value is substituted literally without re-evaluating Jinja/Python
        assert rendered["a"] == "{{ 7 * 7 }}"
        assert rendered["b"] == ""

    def test_observe_route_sets_actor_allowed_fail_closed(self):
        strict_obs = RouteConfig.create(
            code="jira-obs-strict",
            name="Strict Observe",
            pjob="noop",
            match=RouteMatch(source="jira"),
            auth=RouteAuth(mode="observe", allowed_actors=["ops-bot"], allow_any_actor=False),
        )
        wildcard_obs = RouteConfig.create(
            code="jira-obs-any",
            name="Wildcard Observe",
            pjob="noop",
            match=RouteMatch(source="jira"),
            auth=RouteAuth(mode="observe", allow_any_actor=True),
        )
        no_source_obs = RouteConfig.create(
            code="no-src-obs",
            name="No Source Observe",
            pjob="noop",
            match=RouteMatch(event_types=["issue.created"]),
            auth=RouteAuth(mode="observe", allowed_actors=["ops-bot"], allow_any_actor=False),
        )
        engine = RouteEngine([strict_obs, wildcard_obs, no_source_obs])

        allowed_ev = _make_envelope(
            source="jira", event_type="issue.created", thread_key="jira:1", actor="ops-bot"
        )
        res_ok = engine.evaluate(allowed_ev)
        obs_by_code = {o.route_code: o.actor_allowed for o in res_ok.observed}
        assert obs_by_code == {
            "jira-obs-strict": True,
            "jira-obs-any": False,
            "no-src-obs": False,
        }

        unallowed_ev = _make_envelope(
            source="jira", event_type="issue.created", thread_key="jira:2", actor="mallory"
        )
        res_bad = engine.evaluate(unallowed_ev)
        assert {o.route_code: o.actor_allowed for o in res_bad.observed} == {
            "jira-obs-strict": False,
            "jira-obs-any": False,
            "no-src-obs": False,
        }


class TestLegacyPjobRouteCompatibility:
    @pytest.mark.parametrize(
        "legacy_routes,event_repo",
        [
            (
                [
                    PjobRoute("zima-cr", "zhuxixi/zima-blue-cli"),
                    PjobRoute("jfox-cr", "zhuxixi/jfox"),
                ],
                "zhuxixi/jfox",
            ),
            (
                [PjobRoute("zima-cr", "Zhuxixi/Zima-Blue-CLI")],
                "zhuxixi/zima-blue-cli",
            ),
            (
                [PjobRoute("zima-cr", "zhuxixi/zima-blue-cli")],
                "other/repo",
            ),
            (
                [PjobRoute("claude-cr"), PjobRoute("kimi-cr")],
                "any/repo",
            ),
        ],
    )
    def test_compiled_legacy_routes_match_pjob_route_100_percent(self, legacy_routes, event_repo):
        expected_codes = [r.code for r in legacy_routes if _route_matches(r, event_repo)]
        compiled = compile_legacy_pjob_routes(legacy_routes)
        engine = RouteEngine(compiled)

        ev = _make_envelope(
            actor="unknown",  # legacy payloads without sender still work
            payload={
                "repo": event_repo,
                "pr_number": 77,
                "head_sha": "deadbeef1234",
                "label": "zima:needs-review",
            },
        )
        res = engine.evaluate(ev)
        assert [m.pjob_code for m in res.matched] == expected_codes
        for m in res.matched:
            assert m.variables == {
                "repo": event_repo,
                "pr_number": "77",
                "pr": "77",
                "head_sha": "deadbeef1234",
            }


class TestRouteAuditStore:
    def test_record_and_query_audit_decisions_and_readonly_safety(self, tmp_path):
        db_path = tmp_path / "events.db"
        ro_empty = RouteAuditStore(db_path=db_path, read_only=True)
        assert ro_empty.list_audits() == []
        assert not db_path.exists()
        with pytest.raises(RuntimeError, match="read-only"):
            ro_empty.record_decision(
                event_id="evt_1", decision="denied_actor", reason="no", actor="bob"
            )

        store = RouteAuditStore(db_path=db_path)
        route = RouteConfig.create(
            code="locked",
            name="Locked",
            pjob="cr",
            match=RouteMatch(source="github"),
            auth=RouteAuth(allowed_actors=["elling"]),
        )
        engine = RouteEngine([route])
        denied_eval = engine.evaluate(_make_envelope(event_id="evt_denied", actor="bob"))
        written = store.record_evaluation(denied_eval)
        assert len(written) == 1
        assert written[0].decision == "denied_actor"
        assert "not in allowedActors" in written[0].reason

        ro = RouteAuditStore(db_path=db_path, read_only=True)
        rows = ro.list_audits(event_id="evt_denied", decision="denied_actor")
        assert len(rows) == 1
        assert rows[0].actor == "bob"
        assert rows[0].route_code == "locked"
        assert rows[0].target_pjob == "cr"


class TestRouteLoadingErrors:
    def test_load_routes_with_errors_reports_unparseable_and_malformed_files(
        self, isolated_zima_home
    ):
        from zima.config.manager import ConfigManager
        from zima.router.engine import load_routes_from_config, load_routes_with_errors

        manager = ConfigManager()
        routes_dir = manager.config_dir / "routes"
        routes_dir.mkdir(parents=True, exist_ok=True)
        (routes_dir / "bad-yaml.yaml").write_text("spec: [broken\n", encoding="utf-8")
        (routes_dir / "empty.yaml").write_text("", encoding="utf-8")
        (routes_dir / "scalar.yaml").write_text("just-a-string\n", encoding="utf-8")
        (routes_dir / "bad-struct.yaml").write_text(
            "apiVersion: zima.io/v1\nkind: Route\nmetadata:\n  code: bad-struct\n"
            "  name: Bad\nspec:\n  match: github\n",
            encoding="utf-8",
        )
        ok_route = RouteConfig.create(
            code="ok-route", name="OK", pjob="zima-cr", auth=RouteAuth(allowed_actors=["elling"])
        )
        manager.save_config("route", "ok-route", ok_route.to_dict())

        loaded, errors = load_routes_with_errors(manager)
        assert [r.metadata.code for r in loaded] == ["ok-route"]
        assert {e.code for e in errors} == {"bad-yaml", "empty", "scalar", "bad-struct"}

        with pytest.raises(ValueError, match="Failed to load route config"):
            load_routes_from_config(manager)
