"""Declarative event routing configuration model (`kind: Route`, #319)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from zima.models.base import BaseConfig, Metadata
from zima.models.ports import ConfigStore
from zima.models.serialization import YamlSerializable
from zima.utils import generate_timestamp, validate_code

MIN_ROUTE_PRIORITY = -10_000
MAX_ROUTE_PRIORITY = 10_000


@dataclass
class RouteMatch(YamlSerializable):
    """Match conditions evaluated against a normalized ``EventEnvelope``."""

    FIELD_ALIASES = {
        "event_types": "eventTypes",
    }

    source: str = ""
    event_types: list[str] = field(default_factory=list)
    repos: list[str] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Any) -> RouteMatch:
        if not isinstance(data, dict):
            return cls()
        raw_types = data.get("eventTypes", data.get("event_types", []))
        raw_repos = data.get("repos", [])
        raw_channels = data.get("channels", [])
        raw_payload = data.get("payload", {})
        return cls(
            source=data.get("source", "") if data.get("source") is not None else "",
            event_types=list(raw_types) if isinstance(raw_types, list) else raw_types,
            repos=list(raw_repos) if isinstance(raw_repos, list) else raw_repos,
            channels=list(raw_channels) if isinstance(raw_channels, list) else raw_channels,
            payload=dict(raw_payload) if isinstance(raw_payload, dict) else raw_payload,
        )


VALID_ROUTE_AUTH_MODES: frozenset[str] = frozenset({"authorize", "observe"})


@dataclass
class RouteAuth(YamlSerializable):
    """Fail-closed actor authorization gate for a declarative route."""

    FIELD_ALIASES = {
        "allowed_actors": "allowedActors",
        "allow_any_actor": "allowAnyActor",
        "auto_correlate_mode": "autoCorrelateMode",
    }

    allowed_actors: list[str] = field(default_factory=list)
    allow_any_actor: bool = False
    mode: str = "authorize"
    auto_correlate_mode: str = "observe"
    scope: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Any) -> RouteAuth:
        if not isinstance(data, dict):
            return cls()
        raw_actors = data.get("allowedActors", data.get("allowed_actors", []))
        raw_allow_any = data.get("allowAnyActor", data.get("allow_any_actor", False))
        raw_mode = data.get("mode", "authorize")
        raw_auto_corr = data.get("autoCorrelateMode", data.get("auto_correlate_mode", "observe"))
        raw_scope = data.get("scope", {})
        return cls(
            allowed_actors=list(raw_actors) if isinstance(raw_actors, list) else raw_actors,
            allow_any_actor=raw_allow_any,
            mode=raw_mode if raw_mode is not None else "authorize",
            auto_correlate_mode=raw_auto_corr if raw_auto_corr is not None else "observe",
            scope=dict(raw_scope) if isinstance(raw_scope, dict) else raw_scope,
        )


@dataclass
class RouteTarget(YamlSerializable):
    """Target PJob and variable mapping templates rendered on route match."""

    pjob: str = ""
    variables: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: Any) -> RouteTarget:
        if not isinstance(data, dict):
            return cls()
        raw_vars = data.get("variables", {})
        return cls(
            pjob=data.get("pjob", "") if data.get("pjob") is not None else "",
            variables=dict(raw_vars) if isinstance(raw_vars, dict) else raw_vars,
        )


@dataclass
class RouteConfig(BaseConfig):
    """Declarative event route (`apiVersion: zima.io/v1`, `kind: Route`)."""

    SPEC_FIELD_ALIASES = {
        "stop_on_match": "stopOnMatch",
    }

    kind: str = "Route"
    metadata: Metadata = field(default_factory=Metadata)
    enabled: bool = True
    priority: int = 100
    stop_on_match: bool = False
    match: RouteMatch = field(default_factory=RouteMatch)
    auth: RouteAuth = field(default_factory=RouteAuth)
    target: RouteTarget = field(default_factory=RouteTarget)

    @classmethod
    def create(
        cls,
        *,
        code: str,
        name: str,
        pjob: str,
        description: str = "",
        enabled: bool = True,
        priority: int = 100,
        stop_on_match: bool = False,
        match: RouteMatch | None = None,
        auth: RouteAuth | None = None,
        variables: dict[str, str] | None = None,
    ) -> RouteConfig:
        """Create a new ``RouteConfig`` with fail-closed auth defaults."""
        now = generate_timestamp()
        return cls(
            metadata=Metadata(code=code, name=name, description=description),
            enabled=enabled,
            priority=priority,
            stop_on_match=stop_on_match,
            match=match if match is not None else RouteMatch(),
            auth=auth if auth is not None else RouteAuth(),
            target=RouteTarget(pjob=pjob, variables=dict(variables or {})),
            created_at=now,
            updated_at=now,
        )

    def validate(
        self,
        resolve_refs: bool = False,
        *,
        config_store: ConfigStore | None = None,
    ) -> list[str]:
        """Validate route metadata, match filters, fail-closed auth, and target."""
        errors: list[str] = []

        if not self.metadata.code:
            errors.append("metadata.code is required")
        elif not validate_code(self.metadata.code):
            errors.append(f"metadata.code '{self.metadata.code}' has invalid format")

        if not self.metadata.name or not isinstance(self.metadata.name, str):
            errors.append("metadata.name is required")

        if not isinstance(self.enabled, bool):
            errors.append("spec.enabled must be a boolean")

        if not isinstance(self.stop_on_match, bool):
            errors.append("spec.stopOnMatch must be a boolean")

        if (
            isinstance(self.priority, bool)
            or not isinstance(self.priority, int)
            or not (MIN_ROUTE_PRIORITY <= self.priority <= MAX_ROUTE_PRIORITY)
        ):
            errors.append(
                f"spec.priority must be an integer between {MIN_ROUTE_PRIORITY} "
                f"and {MAX_ROUTE_PRIORITY}"
            )

        # Match validation
        if not isinstance(self.match, RouteMatch):
            errors.append("spec.match must be a mapping")
        else:
            if not isinstance(self.match.source, str):
                errors.append("spec.match.source must be a string")
            for field_label, seq in (
                ("spec.match.eventTypes", self.match.event_types),
                ("spec.match.repos", self.match.repos),
                ("spec.match.channels", self.match.channels),
            ):
                if not isinstance(seq, list) or any(
                    not isinstance(item, str) or not item.strip() for item in seq
                ):
                    errors.append(f"{field_label} must be a list of non-empty strings")
            if not isinstance(self.match.payload, dict):
                errors.append("spec.match.payload must be a mapping")
            else:
                for path_key in self.match.payload:
                    if not isinstance(path_key, str) or not path_key.strip():
                        errors.append("spec.match.payload keys must be non-empty strings")

        # Auth validation (fail-closed guard)
        if not isinstance(self.auth, RouteAuth):
            errors.append("spec.auth must be a mapping")
        else:
            if not isinstance(self.auth.allow_any_actor, bool):
                errors.append("spec.auth.allowAnyActor must be a boolean")
            if (
                not isinstance(self.auth.mode, str)
                or self.auth.mode.strip().lower() not in VALID_ROUTE_AUTH_MODES
            ):
                errors.append(f"spec.auth.mode must be one of {sorted(VALID_ROUTE_AUTH_MODES)}")
            if (
                not isinstance(self.auth.auto_correlate_mode, str)
                or self.auth.auto_correlate_mode.strip().lower() not in VALID_ROUTE_AUTH_MODES
            ):
                errors.append(
                    f"spec.auth.autoCorrelateMode must be one of {sorted(VALID_ROUTE_AUTH_MODES)}"
                )
            elif self.auth.auto_correlate_mode.strip().lower() == "authorize":
                # Fail-closed guard (#351): upgrading cross-channel correlation to authorize
                # requires explicit source + explicit non-empty actor allow-list + authorize mode.
                if (
                    not isinstance(self.auth.mode, str)
                    or self.auth.mode.strip().lower() != "authorize"
                ):
                    errors.append(
                        "spec.auth.autoCorrelateMode='authorize' requires spec.auth.mode='authorize'"
                    )
                if self.auth.allow_any_actor is True:
                    errors.append(
                        "spec.auth.autoCorrelateMode='authorize' cannot be combined with "
                        "spec.auth.allowAnyActor=true"
                    )
                if not isinstance(self.auth.allowed_actors, list) or not self.auth.allowed_actors:
                    errors.append(
                        "spec.auth.autoCorrelateMode='authorize' requires a non-empty "
                        "spec.auth.allowedActors allow-list"
                    )
                if not isinstance(self.match, RouteMatch) or not (
                    isinstance(self.match.source, str) and self.match.source.strip()
                ):
                    errors.append(
                        "spec.auth.autoCorrelateMode='authorize' requires an explicit "
                        "non-empty spec.match.source"
                    )
            if not isinstance(self.auth.scope, dict):
                errors.append("spec.auth.scope must be a mapping")
            if not isinstance(self.auth.allowed_actors, list):
                errors.append("spec.auth.allowedActors must be a list of strings")
            else:
                for actor in self.auth.allowed_actors:
                    if not isinstance(actor, str) or not actor.strip():
                        errors.append("spec.auth.allowedActors entries must be non-empty strings")
                    elif "*" in actor or "?" in actor:
                        errors.append(
                            f"spec.auth.allowedActors cannot contain wildcards ({actor!r}); "
                            "set spec.auth.allowAnyActor: true explicitly to disable allow-list"
                        )

        # Target validation
        if not isinstance(self.target, RouteTarget):
            errors.append("spec.target must be a mapping")
        else:
            if not isinstance(self.target.pjob, str) or not self.target.pjob.strip():
                errors.append("spec.target.pjob is required")
            elif not validate_code(self.target.pjob):
                errors.append(f"spec.target.pjob '{self.target.pjob}' has invalid code format")
            elif resolve_refs and config_store is not None:
                if not config_store.config_exists("pjob", self.target.pjob):
                    errors.append(f"Target PJob '{self.target.pjob}' not found")

            if not isinstance(self.target.variables, dict):
                errors.append("spec.target.variables must be a mapping")
            else:
                for var_name, var_tpl in self.target.variables.items():
                    if not isinstance(var_name, str) or not var_name.strip():
                        errors.append("spec.target.variables keys must be non-empty strings")
                    if not isinstance(var_tpl, str):
                        errors.append(
                            f"spec.target.variables['{var_name}'] must be a string template"
                        )

        return errors
