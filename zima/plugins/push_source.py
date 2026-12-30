"""Out-of-process Push plugin EventSource adapter and installed plugin resolvers (#368)."""

from __future__ import annotations

import os
import shutil
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

from zima.events.envelope import EventEnvelope
from zima.plugins.manifest import (
    PluginManifest,
    _looks_like_relative_path,
    resolve_safe_relative_path,
    validate_plugin_manifest,
)
from zima.plugins.push_protocol import (
    PUSH_PROTOCOL_VERSION,
    CliPushResult,
    build_cli_push_input,
    parse_cli_push_output,
)
from zima.plugins.runner import (
    build_isolated_plugin_env,
    run_bounded_subprocess,
    venv_python_path,
)
from zima.plugins.store import InstalledPluginRecord, PluginStore, PluginStoreError
from zima.sources.base import EventSource
from zima.sources.exceptions import (
    SourceAuthError,
    SourceConfigError,
    SourcePayloadError,
    SourceProtocolError,
)

DEFAULT_STDERR_MAX_BYTES: int = 65_536


def _resolve_bare_cli_executable(executable: str, *, platform: Optional[str] = None) -> str:
    """Resolve bare CLI executable names with Windows ``python3`` compatibility fallback."""
    plat = sys.platform if platform is None else platform
    if plat == "win32" and executable == "python3":
        found = shutil.which("python3")
        if found and "WindowsApps" not in found:
            return found
        fallback = shutil.which("python")
        if fallback and "WindowsApps" not in fallback:
            return fallback
        return sys.executable
    return executable


def resolve_plugin_command(
    record: InstalledPluginRecord,
    plugin_dir: Path,
    *,
    platform: Optional[str] = None,
) -> tuple[list[str], Path, Optional[Path]]:
    """Resolve executable argv, working directory, and optional venv dir for an installed plugin.

    Raises:
        SourceProtocolError: If the plugin directory, manifest, entrypoint, or ``.venv`` is broken.
    """
    plat = sys.platform if platform is None else platform
    root = Path(plugin_dir)
    if not root.is_dir():
        raise SourceProtocolError(f"Installed plugin '{record.name}' directory is missing: {root}")

    manifest = record.parsed_manifest()
    val_errors = validate_plugin_manifest(manifest, repo_root=root, require_installable=True)
    if val_errors:
        raise SourceProtocolError(
            f"Installed plugin '{record.name}' failed integrity check: {'; '.join(val_errors)}"
        )

    if manifest.runtime == "python":
        venv_dir = root / ".venv"
        venv_py = venv_python_path(venv_dir, platform=plat)
        if not venv_py.is_file():
            raise SourceProtocolError(
                f"Installed Python plugin '{record.name}' virtual environment is missing: {venv_py}"
            )
        try:
            entrypoint = resolve_safe_relative_path(root, manifest.entrypoint, forbid_venv=True)
        except ValueError as exc:
            raise SourceProtocolError(
                f"Installed plugin '{record.name}' has invalid entrypoint: {exc}"
            ) from exc
        if not entrypoint.is_file():
            raise SourceProtocolError(
                f"Installed plugin '{record.name}' entrypoint not found: {manifest.entrypoint}"
            )
        return [str(venv_py), str(entrypoint)], root, venv_dir

    if manifest.runtime == "cli":
        exe = manifest.command[0]
        if _looks_like_relative_path(exe):
            try:
                resolved_exe = resolve_safe_relative_path(root, exe, forbid_venv=True)
            except ValueError as exc:
                raise SourceProtocolError(
                    f"Installed plugin '{record.name}' has invalid command: {exc}"
                ) from exc
            if not resolved_exe.is_file():
                raise SourceProtocolError(
                    f"Installed plugin '{record.name}' executable not found: {exe}"
                )
            argv = [str(resolved_exe), *manifest.command[1:]]
        else:
            argv = [_resolve_bare_cli_executable(exe, platform=plat), *manifest.command[1:]]
        return argv, root, None

    raise SourceProtocolError(
        f"Installed plugin '{record.name}' has unsupported runtime '{manifest.runtime}'"
    )


@dataclass(frozen=True)
class InstalledPullPluginSpec:
    """Resolved execution descriptor for an installed ``pull-source`` plugin."""

    record: InstalledPluginRecord
    manifest: PluginManifest
    plugin_dir: Path
    command: tuple[str, ...]
    cwd: Path
    venv_dir: Optional[Path]
    required_env: tuple[str, ...]
    optional_env: tuple[str, ...]
    default_timeout_seconds: float
    default_max_output_bytes: int


class CliPushEventSource(EventSource):
    """Out-of-process Push webhook adapter speaking Push CLI/stdio JSON v1 (#368).

    Invokes the plugin subprocess at most ONCE per HTTP delivery:
    - ``verify()`` validates that all declared ``requiredEnv`` variables are present
      (zero subprocesses; ignores gateway ``ZIMA_WEBHOOK_SECRET``).
    - ``parse()`` spawns a single bounded subprocess and maps protocol frames:
      ``rejected(401/403) -> SourceAuthError``, ``rejected(400) -> SourcePayloadError``,
      timeout/overflow/crash/invalid wire JSON -> ``SourceProtocolError``.
    - ``normalize()`` returns the validated ``EventEnvelope`` or ``None`` for ``ignored``.
    """

    def __init__(
        self,
        *,
        source_name: str,
        command: list[str],
        cwd: Path,
        venv_dir: Optional[Path] = None,
        required_env: tuple[str, ...] = (),
        optional_env: tuple[str, ...] = (),
        default_config: Optional[Mapping[str, Any]] = None,
        timeout_seconds: float = 10.0,
        max_output_bytes: int = 1_048_576,
        stderr_max_bytes: int = DEFAULT_STDERR_MAX_BYTES,
        terminate_grace_seconds: float = 2.0,
        stop_event: Optional[threading.Event] = None,
    ) -> None:
        self._source_name = source_name.strip().lower()
        self._command = list(command)
        self._cwd = Path(cwd)
        self._venv_dir = Path(venv_dir) if venv_dir is not None else None
        self._required_env = tuple(required_env)
        self._optional_env = tuple(optional_env)
        self._default_config = dict(default_config) if default_config is not None else {}
        self._timeout_seconds = float(timeout_seconds)
        self._max_output_bytes = int(max_output_bytes)
        self._stderr_max_bytes = int(stderr_max_bytes)
        self._terminate_grace_seconds = float(terminate_grace_seconds)
        self._stop_event = stop_event

    @property
    def name(self) -> str:
        return self._source_name

    def _build_env(self) -> dict[str, str]:
        env, missing = build_isolated_plugin_env(
            os.environ,
            required_env=self._required_env,
            optional_env=self._optional_env,
            extra_env={
                "ZIMA_PUSH_PROTOCOL_VERSION": str(PUSH_PROTOCOL_VERSION),
                "ZIMA_PUSH_SOURCE": self._source_name,
            },
            venv_dir=self._venv_dir,
        )
        if missing:
            raise SourceConfigError(
                f"Push plugin '{self._source_name}' missing required environment variable(s): "
                + ", ".join(missing),
                missing_env=missing,
            )
        return env

    def verify(
        self,
        raw_body: bytes,
        headers: Mapping[str, str],
        secret: Optional[str] = None,
    ) -> bool:
        """Check runtime prerequisites (``requiredEnv``) without spawning a subprocess.

        Gateway ``ZIMA_WEBHOOK_SECRET`` (``secret``) is intentionally ignored and never
        forwarded to external plugins; request authentication is performed by the plugin
        using its declared ``requiredEnv``/``optionalEnv`` credentials.
        """
        _ = (raw_body, headers, secret)
        self._build_env()
        return True

    def parse(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
    ) -> CliPushResult:
        """Execute the Push plugin once and decode its Push CLI/stdio JSON v1 response."""
        env = self._build_env()
        stdin_bytes = build_cli_push_input(
            source_name=self._source_name,
            headers=headers,
            raw_body=raw_body,
            config=self._default_config,
        )
        run_res = run_bounded_subprocess(
            self._command,
            stdin_bytes=stdin_bytes,
            env=env,
            cwd=self._cwd,
            timeout_seconds=self._timeout_seconds,
            max_output_bytes=self._max_output_bytes,
            stderr_max_bytes=self._stderr_max_bytes,
            stop_event=self._stop_event,
            terminate_grace_seconds=self._terminate_grace_seconds,
        )

        if run_res.stderr_redacted:
            print(
                f"[push-plugin:{self._source_name}] stderr: {run_res.stderr_redacted}",
                file=sys.stderr,
            )

        if run_res.launch_error:
            raise SourceProtocolError(
                f"Failed to launch Push plugin '{self._source_name}': {run_res.launch_error}"
            )
        if run_res.stdout_overflow:
            raise SourceProtocolError(
                f"Push plugin '{self._source_name}' stdout exceeded max_output_bytes "
                f"({self._max_output_bytes})"
            )
        if run_res.interrupted:
            raise SourceProtocolError(
                f"Push plugin '{self._source_name}' interrupted by gateway shutdown"
            )
        if run_res.timed_out:
            raise SourceProtocolError(
                f"Push plugin '{self._source_name}' timed out after {self._timeout_seconds}s"
            )
        if run_res.pipes_lingered:
            raise SourceProtocolError(
                f"Push plugin '{self._source_name}' left stdout/stderr pipes open after exit "
                "(lingering descendant process terminated)"
            )
        if run_res.returncode != 0:
            detail = f": {run_res.stderr_redacted}" if run_res.stderr_redacted else ""
            raise SourceProtocolError(
                f"Push plugin '{self._source_name}' exited with code {run_res.returncode}{detail}"
            )

        result = parse_cli_push_output(run_res.stdout, source_name=self._source_name)
        if result.outcome == "rejected":
            status = result.http_status or 401
            if status in (401, 403):
                raise SourceAuthError(result.reason or "unauthorized", http_status=status)
            raise SourcePayloadError(result.reason or "invalid payload")
        return result

    def normalize(
        self,
        parsed: Any,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Optional[EventEnvelope]:
        _ = headers
        if not isinstance(parsed, CliPushResult):
            raise SourceProtocolError(
                f"CliPushEventSource.normalize expected CliPushResult (got {type(parsed).__name__})"
            )
        if parsed.outcome == "ignored":
            return None
        return parsed.envelope

    def ingest_detailed(
        self,
        raw_body: bytes,
        headers: Optional[Mapping[str, str]] = None,
        *,
        secret: Optional[str] = None,
    ) -> tuple[Optional[EventEnvelope], Optional[str]]:
        """Run the single-subprocess Push ingestion flow returning ``(envelope, ignore_reason)``."""
        hdrs: Mapping[str, str] = headers if headers is not None else {}
        self.verify(raw_body, hdrs, secret=secret)
        result = self.parse(raw_body, hdrs)
        if result.outcome == "ignored":
            return None, result.reason or None
        return self.normalize(result, hdrs), None


def resolve_installed_push_source(
    source_name: str,
    *,
    plugins_dir: Optional[Path] = None,
    stop_event: Optional[threading.Event] = None,
) -> Optional[CliPushEventSource]:
    """Resolve an installed ``push-source`` plugin into a :class:`CliPushEventSource`.

    Returns ``None`` if no installed plugin with ``source_name`` exists or if the
    installed plugin is not of kind ``push-source``. Raises :class:`SourceProtocolError`
    if a matching ``push-source`` plugin is installed but corrupted on disk.
    """
    store = PluginStore(plugins_dir=plugins_dir, read_only=True)
    try:
        record = store.get_record(source_name)
    except PluginStoreError as exc:
        raise SourceProtocolError(f"Failed to read plugin registry: {exc}") from exc

    if record is None or record.kind != "push-source":
        return None

    try:
        plugin_dir = store.resolve_plugin_dir(record.name)
    except PluginStoreError as exc:
        raise SourceProtocolError(str(exc)) from exc

    command, cwd, venv_dir = resolve_plugin_command(record, plugin_dir)
    manifest = record.parsed_manifest()
    return CliPushEventSource(
        source_name=record.name,
        command=command,
        cwd=cwd,
        venv_dir=venv_dir,
        required_env=manifest.required_env,
        optional_env=manifest.optional_env,
        default_config=manifest.default_config,
        timeout_seconds=manifest.effective_timeout_seconds,
        max_output_bytes=manifest.effective_max_output_bytes,
        stop_event=stop_event,
    )


def resolve_installed_pull_spec(
    plugin_name: str,
    *,
    plugins_dir: Optional[Path] = None,
) -> Optional[InstalledPullPluginSpec]:
    """Resolve an installed ``pull-source`` plugin for ``SourceConfig(driver='plugin')``.

    Returns ``None`` when no plugin named ``plugin_name`` is installed.
    Raises :class:`SourceProtocolError` if ``plugin_name`` exists but has a non-pull
    kind (e.g. ``push-source``) or fails on-disk integrity checks.
    """
    store = PluginStore(plugins_dir=plugins_dir, read_only=True)
    try:
        record = store.get_record(plugin_name)
    except PluginStoreError as exc:
        raise SourceProtocolError(f"Failed to read plugin registry: {exc}") from exc

    if record is None:
        return None
    if record.kind != "pull-source":
        raise SourceProtocolError(
            f"Installed plugin '{record.name}' has kind '{record.kind}' and cannot be used as a "
            "Pull polling source (expected 'pull-source')"
        )

    try:
        plugin_dir = store.resolve_plugin_dir(record.name)
    except PluginStoreError as exc:
        raise SourceProtocolError(str(exc)) from exc

    command, cwd, venv_dir = resolve_plugin_command(record, plugin_dir)
    manifest = record.parsed_manifest()
    return InstalledPullPluginSpec(
        record=record,
        manifest=manifest,
        plugin_dir=plugin_dir,
        command=tuple(command),
        cwd=cwd,
        venv_dir=venv_dir,
        required_env=manifest.required_env,
        optional_env=manifest.optional_env,
        default_timeout_seconds=manifest.effective_timeout_seconds,
        default_max_output_bytes=manifest.effective_max_output_bytes,
    )
