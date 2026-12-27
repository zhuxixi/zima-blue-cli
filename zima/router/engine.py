"""Declarative event routing rule engine with fail-closed actor allow-lists (#319)."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Optional, Sequence

from zima.config.manager import ConfigManager
from zima.events.envelope import EventEnvelope
from zima.models.route import RouteAuth, RouteConfig, RouteMatch

_MISSING = object()
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")


@dataclass(frozen=True)
class MatchedRoute:
    """A route that matched both filter predicates and actor authorization."""

    route_code: str
    priority: int
    pjob_code: str
    variables: dict[str, str] = field(default_factory=dict)
    reason: str = ""
    scope: dict[str, Any] = field(default_factory=dict)
    auto_correlate_mode: str = "observe"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "route_code": self.route_code,
            "priority": self.priority,
            "pjob_code": self.pjob_code,
            "variables": dict(self.variables),
            "reason": self.reason,
        }
        if self.scope:
            payload["scope"] = dict(self.scope)
        if self.auto_correlate_mode != "observe":
            payload["auto_correlate_mode"] = self.auto_correlate_mode
        return payload


@dataclass(frozen=True)
class ObservedRoute:
    """A route configured in ``observe`` mode: records context without dispatching execution."""

    route_code: str
    priority: int
    pjob_code: str
    reason: str
    actor_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "route_code": self.route_code,
            "priority": self.priority,
            "pjob_code": self.pjob_code,
            "reason": self.reason,
        }
        if self.actor_allowed:
            payload["actor_allowed"] = True
        return payload


@dataclass(frozen=True)
class DeniedRoute:
    """A route whose match filters succeeded but whose actor allow-list rejected the event."""

    route_code: str
    priority: int
    pjob_code: str
    actor: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_code": self.route_code,
            "priority": self.priority,
            "pjob_code": self.pjob_code,
            "actor": self.actor,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class SkippedRoute:
    """A route that did not apply to the event (disabled, filter mismatch, or stopped earlier)."""

    route_code: str
    priority: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "route_code": self.route_code,
            "priority": self.priority,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class RouteEvaluation:
    """Complete deterministic evaluation trace of an ``EventEnvelope`` against routes."""

    event_id: str
    source: str
    event_type: str
    thread_key: str
    actor: str
    matched: tuple[MatchedRoute, ...] = ()
    denied: tuple[DeniedRoute, ...] = ()
    skipped: tuple[SkippedRoute, ...] = ()
    observed: tuple[ObservedRoute, ...] = ()

    @property
    def outcome(self) -> str:
        """Overall verdict: ``'matched'``, ``'denied'``, ``'observed'``, or ``'no_match'``."""
        if self.matched:
            return "matched"
        if self.denied:
            return "denied"
        if self.observed:
            return "observed"
        return "no_match"

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event_id": self.event_id,
            "source": self.source,
            "event_type": self.event_type,
            "thread_key": self.thread_key,
            "actor": self.actor,
            "outcome": self.outcome,
            "matched": [m.to_dict() for m in self.matched],
            "denied": [d.to_dict() for d in self.denied],
            "skipped": [s.to_dict() for s in self.skipped],
        }
        if self.observed:
            payload["observed"] = [o.to_dict() for o in self.observed]
        return payload


def _glob_match_ci(value: str, pattern: str) -> bool:
    return fnmatch.fnmatchcase(value.lower(), pattern.strip().lower())


def _resolve_dotted_path(mapping: Any, dotted_path: str) -> Any:
    current = mapping
    for part in dotted_path.split("."):
        if not isinstance(current, dict) or part not in current:
            return _MISSING
        current = current[part]
    return current


def _value_matches(actual: Any, expected: Any) -> bool:
    if actual is _MISSING:
        return False
    if isinstance(expected, list):
        return any(_value_matches(actual, candidate) for candidate in expected)
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, str):
        if actual is None:
            return False
        actual_str = str(actual).lower() if isinstance(actual, bool) else str(actual)
        return _glob_match_ci(actual_str, expected)
    if isinstance(actual, bool):
        return False
    return actual == expected


def render_route_variables(
    templates: dict[str, str],
    envelope: EventEnvelope,
) -> dict[str, str]:
    """Safely interpolate ``{{ dotted.path }}`` variable templates without code execution."""
    context: dict[str, Any] = {
        "event_id": envelope.event_id,
        "source": envelope.source,
        "event_type": envelope.event_type,
        "thread_key": envelope.thread_key,
        "actor": envelope.actor,
        "idempotency_key": envelope.idempotency_key,
        "occurred_at": envelope.occurred_at,
        "received_at": envelope.received_at,
        "payload": envelope.payload,
    }

    def _replace(match: re.Match[str]) -> str:
        path = match.group(1)
        resolved = _resolve_dotted_path(context, path)
        if resolved is _MISSING or resolved is None:
            return ""
        return str(resolved)

    return {key: _TEMPLATE_VAR_RE.sub(_replace, tpl) for key, tpl in templates.items()}


def _check_match(route: RouteConfig, envelope: EventEnvelope) -> Optional[str]:
    """Return ``None`` if ``envelope`` satisfies ``route.match``, else a mismatch explanation."""
    m = route.match
    if m.source.strip() and not _glob_match_ci(envelope.source, m.source):
        return f"source '{envelope.source}' did not match '{m.source}'"

    if m.event_types and not any(_glob_match_ci(envelope.event_type, p) for p in m.event_types):
        return f"event_type '{envelope.event_type}' did not match {m.event_types}"

    if m.repos:
        raw_repo = envelope.payload.get("repo")
        repo_str = str(raw_repo).strip() if isinstance(raw_repo, str) else ""
        if not repo_str or not any(_glob_match_ci(repo_str, p) for p in m.repos):
            return f"repo '{repo_str or '<missing>'}' did not match {m.repos}"

    if m.channels:
        candidates: list[str] = []
        for field_name in ("channel", "chat_id"):
            val = envelope.payload.get(field_name)
            if isinstance(val, str) and val.strip():
                candidates.append(val.strip())
        if envelope.thread_key:
            candidates.append(envelope.thread_key)
        if not any(_glob_match_ci(c, p) for c in candidates for p in m.channels):
            return f"channel/thread '{envelope.thread_key}' did not match {m.channels}"

    if m.payload:
        for dotted_path, expected in m.payload.items():
            actual = _resolve_dotted_path(envelope.payload, dotted_path)
            if not _value_matches(actual, expected):
                shown = "<missing>" if actual is _MISSING else repr(actual)
                return f"payload.{dotted_path} ({shown}) did not match {expected!r}"

    return None


def _check_actor_auth(route: RouteConfig, actor: str) -> tuple[bool, str]:
    """Enforce fail-closed actor allow-list semantics."""
    if route.auth.allow_any_actor is True:
        return True, f"matched route '{route.metadata.code}' (allowAnyActor enabled)"

    cleaned_actor = str(actor or "").strip().lower()
    allowed = {
        a.strip().lower() for a in route.auth.allowed_actors if isinstance(a, str) and a.strip()
    }
    if not allowed:
        return (
            False,
            f"actor '{actor}' denied: route '{route.metadata.code}' has empty "
            "allowedActors (fail-closed)",
        )
    if cleaned_actor in allowed:
        return True, f"actor '{actor}' authorized by allowedActors on route '{route.metadata.code}'"
    return (
        False,
        f"actor '{actor}' not in allowedActors for route '{route.metadata.code}'",
    )


class RouteEngine:
    """Priority-ordered declarative event routing engine with fail-closed auth."""

    def __init__(self, routes: Sequence[RouteConfig]) -> None:
        self._routes: tuple[RouteConfig, ...] = tuple(
            sorted(routes, key=lambda r: (r.priority, r.metadata.code))
        )

    @property
    def routes(self) -> tuple[RouteConfig, ...]:
        return self._routes

    def evaluate(self, envelope: EventEnvelope) -> RouteEvaluation:
        """Evaluate ``envelope`` against all configured routes in priority order."""
        matched: list[MatchedRoute] = []
        denied: list[DeniedRoute] = []
        skipped: list[SkippedRoute] = []
        observed: list[ObservedRoute] = []
        stopped_by: Optional[str] = None

        for route in self._routes:
            code = route.metadata.code
            if stopped_by is not None:
                skipped.append(
                    SkippedRoute(
                        route_code=code,
                        priority=route.priority,
                        reason=f"stopped by higher-priority route '{stopped_by}' (stopOnMatch)",
                    )
                )
                continue

            if not route.enabled:
                skipped.append(
                    SkippedRoute(
                        route_code=code,
                        priority=route.priority,
                        reason="route disabled",
                    )
                )
                continue

            mismatch = _check_match(route, envelope)
            if mismatch is not None:
                skipped.append(
                    SkippedRoute(
                        route_code=code,
                        priority=route.priority,
                        reason=mismatch,
                    )
                )
                continue

            if (
                str(getattr(route.auth, "mode", "authorize") or "authorize").strip().lower()
                == "observe"
            ):
                # Fail-closed trust check (#351): observe routes never deny audit recording,
                # but only grant trusted Ticket creation when match.source is pinned,
                # allowAnyActor is False, allowedActors is non-empty, AND actor matches.
                obs_actor_allowed = False
                if (
                    route.auth.allow_any_actor is False
                    and bool(route.auth.allowed_actors)
                    and bool(isinstance(route.match.source, str) and route.match.source.strip())
                ):
                    obs_actor_allowed, _ = _check_actor_auth(route, envelope.actor)
                observed.append(
                    ObservedRoute(
                        route_code=code,
                        priority=route.priority,
                        pjob_code=route.target.pjob,
                        reason=f"route '{code}' is observe-only (context recorded, execution suppressed)",
                        actor_allowed=obs_actor_allowed,
                    )
                )
                if route.stop_on_match:
                    stopped_by = code
                continue

            allowed, auth_reason = _check_actor_auth(route, envelope.actor)
            if not allowed:
                denied.append(
                    DeniedRoute(
                        route_code=code,
                        priority=route.priority,
                        pjob_code=route.target.pjob,
                        actor=envelope.actor,
                        reason=auth_reason,
                    )
                )
                if route.stop_on_match:
                    stopped_by = code
                continue

            rendered_vars = render_route_variables(route.target.variables, envelope)
            route_scope = dict(route.auth.scope) if isinstance(route.auth.scope, dict) else {}
            raw_corr_mode = (
                str(getattr(route.auth, "auto_correlate_mode", "observe") or "observe")
                .strip()
                .lower()
            )
            # Fail closed: only allow authorize correlation when explicit allow-list holds
            can_auth_correlate = (
                raw_corr_mode == "authorize"
                and route.auth.allow_any_actor is False
                and bool(route.auth.allowed_actors)
                and bool(isinstance(route.match.source, str) and route.match.source.strip())
            )
            matched.append(
                MatchedRoute(
                    route_code=code,
                    priority=route.priority,
                    pjob_code=route.target.pjob,
                    variables=rendered_vars,
                    reason=auth_reason,
                    scope=route_scope,
                    auto_correlate_mode="authorize" if can_auth_correlate else "observe",
                )
            )
            if route.stop_on_match:
                stopped_by = code

        return RouteEvaluation(
            event_id=envelope.event_id,
            source=envelope.source,
            event_type=envelope.event_type,
            thread_key=envelope.thread_key,
            actor=envelope.actor,
            matched=tuple(matched),
            denied=tuple(denied),
            skipped=tuple(skipped),
            observed=tuple(observed),
        )


def compile_legacy_pjob_routes(routes: Iterable[Any]) -> list[RouteConfig]:
    """Compile legacy ``--pjob`` / ``--repo`` bindings into equivalent ``RouteConfig`` rules.

    Accepts ``PjobRoute`` instances (duck-typed via ``.code`` and ``.repo``) or
    ``(code, repo)`` tuples. Preserves 100% legacy behavior for both repo-bound
    routing (case-insensitive) and broadcast mode (``repo=None``).
    """
    compiled: list[RouteConfig] = []
    for idx, item in enumerate(routes):
        if isinstance(item, tuple):
            pjob_code, repo = item
        else:
            pjob_code = item.code
            repo = item.repo

        route_code = f"legacy-{idx}-{pjob_code}"[:64]
        compiled.append(
            RouteConfig.create(
                code=route_code,
                name=f"Legacy CLI route for {pjob_code}",
                pjob=pjob_code,
                priority=idx,
                match=RouteMatch(
                    source="github",
                    event_types=["pull_request.labeled"],
                    repos=[repo] if repo is not None else [],
                ),
                auth=RouteAuth(allow_any_actor=True),
                variables={
                    "repo": "{{ payload.repo }}",
                    "pr_number": "{{ payload.pr_number }}",
                    "pr": "{{ payload.pr_number }}",
                    "head_sha": "{{ payload.head_sha }}",
                },
            )
        )
    return compiled


@dataclass(frozen=True)
class RouteLoadError:
    """Structured load failure for a single broken Route YAML file."""

    code: str
    error: str


def _load_single_route(manager: ConfigManager, code: str) -> RouteConfig:
    """Load and parse one declarative ``RouteConfig`` from YAML, failing loudly on bad structure."""
    data = manager.load_config("route", code)
    if not isinstance(data, dict):
        raise ValueError(f"Route YAML must be a mapping (got {type(data).__name__})")
    if not data:
        raise ValueError("Route YAML is empty")
    return RouteConfig.from_dict(data)


def load_routes_with_errors(
    config_manager: Optional[ConfigManager] = None,
    *,
    codes: Optional[Sequence[str]] = None,
) -> tuple[list[RouteConfig], list[RouteLoadError]]:
    """Load declarative ``RouteConfig`` YAML entities, collecting per-route load errors.

    Uses ``list_config_codes("route")`` rather than ``list_configs("route")`` so that
    unparseable or structurally invalid YAML files are reported instead of silently dropped.
    """
    manager = config_manager if config_manager is not None else ConfigManager()
    target_codes = list(codes) if codes is not None else manager.list_config_codes("route")
    loaded: list[RouteConfig] = []
    errors: list[RouteLoadError] = []
    for code in target_codes:
        try:
            loaded.append(_load_single_route(manager, code))
        except Exception as exc:  # noqa: BLE001 - report corrupt YAML / schema errors per file
            errors.append(RouteLoadError(code=code, error=str(exc)))
    return loaded, errors


def load_routes_from_config(
    config_manager: Optional[ConfigManager] = None,
    *,
    codes: Optional[Sequence[str]] = None,
) -> list[RouteConfig]:
    """Load declarative ``RouteConfig`` YAML entities from ``ZIMA_HOME/configs/routes``.

    Raises:
        ValueError: if any requested (or discovered) route YAML fails to parse or deserialize.
    """
    loaded, errors = load_routes_with_errors(config_manager, codes=codes)
    if errors:
        detail = "; ".join(f"'{err.code}': {err.error}" for err in errors)
        raise ValueError(f"Failed to load route config(s): {detail}")
    return loaded
