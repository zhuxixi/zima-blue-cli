"""Declarative Pull event source configuration model (`kind: Source`, #350)."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Optional

from zima.models.base import BaseConfig, Metadata
from zima.utils import generate_timestamp, validate_code

VALID_SOURCE_DRIVERS: frozenset[str] = frozenset({"plugin", "cli"})
DEFAULT_POLL_INTERVAL_SECONDS: float = 30.0
MIN_POLL_INTERVAL_SECONDS: float = 0.1
MAX_POLL_INTERVAL_SECONDS: float = 86_400.0

DEFAULT_POLL_TIMEOUT_SECONDS: float = 30.0
MIN_POLL_TIMEOUT_SECONDS: float = 0.1
MAX_POLL_TIMEOUT_SECONDS: float = 3_600.0

DEFAULT_MAX_EVENTS_PER_POLL: int = 200
MIN_MAX_EVENTS_PER_POLL: int = 1
MAX_MAX_EVENTS_PER_POLL: int = 5_000

DEFAULT_MAX_OUTPUT_BYTES: int = 4_194_304  # 4 MiB
MIN_MAX_OUTPUT_BYTES: int = 1_024
MAX_MAX_OUTPUT_BYTES: int = 33_554_432  # 32 MiB

DEFAULT_BACKOFF_BASE_SECONDS: float = 5.0
MIN_BACKOFF_BASE_SECONDS: float = 0.1
MAX_BACKOFF_BASE_SECONDS: float = 3_600.0

DEFAULT_BACKOFF_MAX_SECONDS: float = 300.0
MAX_BACKOFF_MAX_SECONDS: float = 86_400.0

_SOURCE_CODE_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_PLUGIN_NAME_RE = re.compile(r"^[a-z][a-z0-9._-]{0,63}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")


def _is_valid_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_valid_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


@dataclass
class SourceConfig(BaseConfig):
    """Declarative Pull event source (`apiVersion: zima.io/v1`, `kind: Source`).

    Supports two driver modes:
    - ``plugin``: In-process Python ``PollingSource`` discovered via ``zima.polling_sources``.
    - ``cli``: Out-of-process cross-language executable speaking the CLI/stdio JSONL v1 protocol.
    """

    SPEC_FIELD_ALIASES = {
        "interval_seconds": "intervalSeconds",
        "timeout_seconds": "timeoutSeconds",
        "max_events_per_poll": "maxEventsPerPoll",
        "max_output_bytes": "maxOutputBytes",
        "backoff_base_seconds": "backoffBaseSeconds",
        "backoff_max_seconds": "backoffMaxSeconds",
    }

    kind: str = "Source"
    metadata: Metadata = field(default_factory=Metadata)
    enabled: bool = True
    driver: str = "plugin"
    plugin: str = ""
    command: list[str] = field(default_factory=list)
    cwd: Optional[str] = None
    interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS
    timeout_seconds: Optional[float] = None
    max_events_per_poll: int = DEFAULT_MAX_EVENTS_PER_POLL
    max_output_bytes: Optional[int] = None
    backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS
    backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS
    config: dict[str, Any] = field(default_factory=dict)

    @property
    def source_name(self) -> str:
        """Canonical source identifier persisted in ``EventEnvelope.source`` and ``source_cursors``."""
        return self.metadata.code.strip().lower()

    @property
    def effective_timeout_seconds(self) -> float:
        """Effective poll timeout (explicit override or system default)."""
        return (
            float(self.timeout_seconds)
            if self.timeout_seconds is not None
            else DEFAULT_POLL_TIMEOUT_SECONDS
        )

    @property
    def effective_max_output_bytes(self) -> int:
        """Effective stdout cap in bytes (explicit override or system default)."""
        return (
            int(self.max_output_bytes)
            if self.max_output_bytes is not None
            else DEFAULT_MAX_OUTPUT_BYTES
        )

    @classmethod
    def create(
        cls,
        *,
        code: str,
        name: str,
        driver: str,
        description: str = "",
        enabled: bool = True,
        plugin: str = "",
        command: Optional[list[str]] = None,
        cwd: Optional[str] = None,
        interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        timeout_seconds: Optional[float] = None,
        max_events_per_poll: int = DEFAULT_MAX_EVENTS_PER_POLL,
        max_output_bytes: Optional[int] = None,
        backoff_base_seconds: float = DEFAULT_BACKOFF_BASE_SECONDS,
        backoff_max_seconds: float = DEFAULT_BACKOFF_MAX_SECONDS,
        config: Optional[dict[str, Any]] = None,
    ) -> SourceConfig:
        """Create a new ``SourceConfig`` with safe default limits."""
        now = generate_timestamp()
        return cls(
            metadata=Metadata(code=code, name=name, description=description),
            enabled=enabled,
            driver=driver,
            plugin=plugin,
            command=list(command) if command is not None else [],
            cwd=cwd,
            interval_seconds=interval_seconds,
            timeout_seconds=timeout_seconds,
            max_events_per_poll=max_events_per_poll,
            max_output_bytes=max_output_bytes,
            backoff_base_seconds=backoff_base_seconds,
            backoff_max_seconds=backoff_max_seconds,
            config=dict(config) if config is not None else {},
            created_at=now,
            updated_at=now,
        )

    def validate(self) -> list[str]:
        """Validate source metadata, driver config, and execution guardrails fail-closed."""
        errors: list[str] = []

        code = self.metadata.code
        if not code or not isinstance(code, str):
            errors.append("metadata.code is required")
        elif not validate_code(code) or not _SOURCE_CODE_RE.match(code):
            errors.append(
                f"metadata.code '{code}' must start with a lowercase letter and use only "
                "lowercase letters, digits, and hyphens (max 64 chars)"
            )

        if not self.metadata.name or not isinstance(self.metadata.name, str):
            errors.append("metadata.name is required")

        if not isinstance(self.enabled, bool):
            errors.append("spec.enabled must be a boolean")

        driver_norm = self.driver.strip().lower() if isinstance(self.driver, str) else ""
        if driver_norm not in VALID_SOURCE_DRIVERS:
            errors.append(f"spec.driver must be one of {sorted(VALID_SOURCE_DRIVERS)}")
        elif driver_norm == "plugin":
            if not isinstance(self.plugin, str) or not self.plugin.strip():
                errors.append("spec.plugin is required when spec.driver is 'plugin'")
            elif not _PLUGIN_NAME_RE.match(self.plugin.strip()):
                errors.append(f"spec.plugin '{self.plugin}' has invalid plugin name format")
            if self.command:
                errors.append("spec.command cannot be set when spec.driver is 'plugin'")
        elif driver_norm == "cli":
            if not isinstance(self.command, list) or not self.command:
                errors.append(
                    "spec.command must be a non-empty list of strings when spec.driver is 'cli'"
                )
            else:
                for idx, arg in enumerate(self.command):
                    if not isinstance(arg, str):
                        errors.append(f"spec.command[{idx}] must be a string")
                    elif idx == 0 and not arg.strip():
                        errors.append("spec.command[0] (executable) cannot be empty")
                    elif "\x00" in arg or (idx == 0 and _CONTROL_CHARS_RE.search(arg)):
                        errors.append(f"spec.command[{idx}] contains invalid control characters")
            if self.plugin:
                errors.append("spec.plugin cannot be set when spec.driver is 'cli'")

        if self.cwd is not None:
            if not isinstance(self.cwd, str) or not self.cwd.strip():
                errors.append("spec.cwd must be a non-empty string when provided")
            elif "\x00" in self.cwd or _CONTROL_CHARS_RE.search(self.cwd):
                errors.append("spec.cwd contains invalid control characters")

        if not _is_valid_number(self.interval_seconds) or not (
            MIN_POLL_INTERVAL_SECONDS <= float(self.interval_seconds) <= MAX_POLL_INTERVAL_SECONDS
        ):
            errors.append(
                f"spec.intervalSeconds must be a number between "
                f"{MIN_POLL_INTERVAL_SECONDS} and {MAX_POLL_INTERVAL_SECONDS}"
            )

        if self.timeout_seconds is not None and (
            not _is_valid_number(self.timeout_seconds)
            or not (
                MIN_POLL_TIMEOUT_SECONDS <= float(self.timeout_seconds) <= MAX_POLL_TIMEOUT_SECONDS
            )
        ):
            errors.append(
                f"spec.timeoutSeconds must be a number between "
                f"{MIN_POLL_TIMEOUT_SECONDS} and {MAX_POLL_TIMEOUT_SECONDS}"
            )

        if not _is_valid_int(self.max_events_per_poll) or not (
            MIN_MAX_EVENTS_PER_POLL <= self.max_events_per_poll <= MAX_MAX_EVENTS_PER_POLL
        ):
            errors.append(
                f"spec.maxEventsPerPoll must be an integer between "
                f"{MIN_MAX_EVENTS_PER_POLL} and {MAX_MAX_EVENTS_PER_POLL}"
            )

        if self.max_output_bytes is not None and (
            not _is_valid_int(self.max_output_bytes)
            or not (MIN_MAX_OUTPUT_BYTES <= self.max_output_bytes <= MAX_MAX_OUTPUT_BYTES)
        ):
            errors.append(
                f"spec.maxOutputBytes must be an integer between "
                f"{MIN_MAX_OUTPUT_BYTES} and {MAX_MAX_OUTPUT_BYTES}"
            )

        base_valid = _is_valid_number(self.backoff_base_seconds) and (
            MIN_BACKOFF_BASE_SECONDS <= float(self.backoff_base_seconds) <= MAX_BACKOFF_BASE_SECONDS
        )
        if not base_valid:
            errors.append(
                f"spec.backoffBaseSeconds must be a number between "
                f"{MIN_BACKOFF_BASE_SECONDS} and {MAX_BACKOFF_BASE_SECONDS}"
            )

        max_valid = _is_valid_number(self.backoff_max_seconds) and (
            MIN_BACKOFF_BASE_SECONDS <= float(self.backoff_max_seconds) <= MAX_BACKOFF_MAX_SECONDS
        )
        if not max_valid:
            errors.append(
                f"spec.backoffMaxSeconds must be a number between "
                f"{MIN_BACKOFF_BASE_SECONDS} and {MAX_BACKOFF_MAX_SECONDS}"
            )
        elif base_valid and float(self.backoff_max_seconds) < float(self.backoff_base_seconds):
            errors.append("spec.backoffMaxSeconds must be >= spec.backoffBaseSeconds")

        if not isinstance(self.config, dict):
            errors.append("spec.config must be a mapping")

        return errors
