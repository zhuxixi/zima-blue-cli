"""Thin OS host-service wrappers for `zima serve --foreground` (#314).

Supports Linux (`systemd --user`) and macOS (`launchd` LaunchAgent) without
duplicating runtime logic: both platforms invoke ``zima serve --foreground``
and share a single ``0600`` environment file (default ``~/.zima/serve.env``).

Side effects (file IO, ``systemctl``, ``launchctl``) are isolated behind
injectable ``home_dir`` and ``runner`` parameters so unit tests run identically
on Linux, macOS, and Windows.
"""

from __future__ import annotations

import os
import plistlib
import re
import shutil
import stat
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from zima.config.manager import ConfigManager
from zima.serve.process import DEFAULT_SERVE_PORT, GatewayProbe, probe_gateway
from zima.serve.runtime import GatewayConfig, validate_gateway_config
from zima.utils import get_zima_home
from zima.webhook.server import PjobRoute

DEFAULT_LINUX_SERVICE_NAME: str = "zima-serve"
DEFAULT_MACOS_LABEL: str = "io.zima.serve"
DEFAULT_RESTART_SECONDS: int = 5
DEFAULT_STOP_TIMEOUT_SECONDS: int = 35

#: Legacy hand-maintained service identifiers that `zima service` must NEVER touch.
PROTECTED_SERVICE_STEMS: frozenset[str] = frozenset({"zima-webhook", "io.zima.webhook"})

_LINUX_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MACOS_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_CONTROL_CHARS_RE = re.compile(r"[\x00\r\n]")

CommandRunner = Callable[..., subprocess.CompletedProcess]


@dataclass
class ServiceSpec:
    """Validated specification for rendering/installing a host OS service."""

    platform: str  # "linux" | "macos"
    service_name: str
    zima_cmd: list[str]
    env_file: Path
    zima_home: Path
    port: int = DEFAULT_SERVE_PORT
    host: str = "127.0.0.1"
    routes: list[PjobRoute] = field(default_factory=list)
    smee_url: Optional[str] = None
    schedule: Optional[str] = None
    skip_draft: bool = True
    allow_no_secret: bool = False
    log_file: Optional[Path] = None

    @property
    def webhook_enabled(self) -> bool:
        """Return True when at least one webhook PJob route is configured."""
        return bool(self.routes)


@dataclass
class InstallResult:
    """Result of ``install_service()``."""

    ok: bool
    platform: str
    service_name: str
    service_file: Optional[Path] = None
    env_file: Optional[Path] = None
    env_file_created: bool = False
    started: bool = False
    pending_secret: bool = False
    commands_run: list[list[str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class UninstallResult:
    """Result of ``uninstall_service()``."""

    ok: bool
    platform: str
    service_name: str
    service_file: Optional[Path] = None
    removed: bool = False
    commands_run: list[list[str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str = ""


@dataclass
class ServiceStatus:
    """Aggregated status for ``zima service status``."""

    platform: str
    service_name: str
    service_file: Path
    installed: bool
    manager_enabled: Optional[bool] = None
    manager_active: Optional[bool] = None
    manager_detail: str = ""
    env_file: Optional[Path] = None
    env_file_ok: Optional[bool] = None
    env_file_message: str = ""
    gateway_healthy: bool = False
    gateway_pid: Optional[int] = None
    gateway_port: int = DEFAULT_SERVE_PORT
    health: Optional[dict[str, Any]] = None


def detect_platform(explicit: str = "auto", *, sys_platform: str = sys.platform) -> str:
    """Resolve target host service platform to ``'linux'`` or ``'macos'``."""
    raw = (explicit or "auto").strip().lower()
    if raw in {"linux"}:
        return "linux"
    if raw in {"macos", "darwin", "osx"}:
        return "macos"
    if raw != "auto":
        raise ValueError(f"Unsupported platform '{explicit}': expected 'auto', 'linux', or 'macos'")
    if sys_platform.startswith("linux"):
        return "linux"
    if sys_platform == "darwin":
        return "macos"
    raise ValueError(
        f"Host OS service management is not supported on '{sys_platform}'. "
        "Use `zima serve start` for self-hosted background mode or Docker (#313); "
        "use `zima service render --platform linux|macos` to preview templates cross-platform."
    )


def default_service_name(platform: str) -> str:
    """Return the default managed service name for ``platform``."""
    if platform == "linux":
        return DEFAULT_LINUX_SERVICE_NAME
    if platform == "macos":
        return DEFAULT_MACOS_LABEL
    raise ValueError(f"Unsupported platform '{platform}'")


def normalize_service_name(name: str, platform: str) -> str:
    """Strip a redundant platform suffix (``.service`` / ``.plist``) for canonical storage."""
    if platform == "linux" and name.endswith(".service"):
        return name[: -len(".service")]
    if platform == "macos" and name.endswith(".plist"):
        return name[: -len(".plist")]
    return name


def validate_service_name(name: str, platform: str) -> tuple[bool, str]:
    """Validate service name and refuse protected legacy service identifiers."""
    if not isinstance(name, str) or not name or any(ch.isspace() for ch in name):
        return False, "Service name must be non-empty and contain no whitespace"
    if "/" in name or "\\" in name or ".." in name or "\x00" in name:
        return False, "Service name must not contain path separators or '..'"

    canonical = normalize_service_name(name, platform)
    if not canonical:
        return False, "Service name cannot be empty after removing suffix"

    lowered_stem = canonical.lower().removesuffix(".service").removesuffix(".plist")
    if lowered_stem in PROTECTED_SERVICE_STEMS:
        return (
            False,
            f"Refusing to manage protected legacy service '{name}'. "
            "Keep your existing zima-webhook.service intact and use an independent name "
            f"(default: '{default_service_name(platform)}').",
        )

    pattern = _LINUX_NAME_RE if platform == "linux" else _MACOS_LABEL_RE
    if not pattern.match(canonical):
        return (
            False,
            f"Invalid service name '{name}' for {platform}: "
            "must start with an alphanumeric character and use only letters, digits, '.', '_', '-'",
        )
    return True, ""


def get_default_env_file(zima_home: Optional[Path] = None) -> Path:
    """Return the default ``0600`` environment file path (``<ZIMA_HOME>/serve.env``)."""
    base = get_zima_home() if zima_home is None else zima_home
    return base / "serve.env"


def get_default_service_log_file(zima_home: Optional[Path] = None) -> Path:
    """Return the default service log file path for macOS launchd."""
    base = get_zima_home() if zima_home is None else zima_home
    return base / "serve" / "service.log"


def get_service_file_path(
    platform: str,
    service_name: str,
    *,
    home_dir: Optional[Path] = None,
) -> Path:
    """Return the canonical OS unit/plist path for ``platform`` and ``service_name``."""
    home = Path.home() if home_dir is None else home_dir
    canonical = normalize_service_name(service_name, platform)
    if platform == "linux":
        return home / ".config" / "systemd" / "user" / f"{canonical}.service"
    if platform == "macos":
        return home / "Library" / "LaunchAgents" / f"{canonical}.plist"
    raise ValueError(f"Unsupported platform '{platform}'")


def resolve_zima_command(
    zima_bin: Optional[str] = None,
    *,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
    python_executable: str = sys.executable,
) -> list[str]:
    """Resolve an absolute-path command prefix to invoke ``zima`` from an OS service.

    Preserves explicit POSIX paths verbatim (even when rendering cross-platform
    templates on a Windows host) instead of normalizing separators through the
    host ``pathlib.Path``.
    """
    if zima_bin is not None:
        cleaned = zima_bin.strip()
        if not cleaned:
            raise ValueError("--zima-bin cannot be empty")
        if cleaned.startswith("~"):
            return [os.path.expanduser(cleaned)]
        return [cleaned]
    found = which_fn("zima")
    if found:
        return [found]
    return [python_executable, "-m", "zima"]


def parse_env_file_content(text: str) -> dict[str, str]:
    """Parse a systemd-compatible ``KEY=VALUE`` environment file (pure function).

    Ignores blank lines and comments starting with ``#`` or ``;``.
    Raises ``ValueError`` on malformed lines so broken secret files fail closed.
    """
    result: dict[str, str] = {}
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if "=" not in line:
            raise ValueError(f"Line {line_no}: expected KEY=VALUE")
        key, raw_val = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"Line {line_no}: invalid environment variable name '{key}'")
        val = raw_val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            quote = val[0]
            inner = val[1:-1]
            if quote == '"':
                inner = inner.replace('\\"', '"').replace("\\\\", "\\")
            val = inner
        result[key] = val
    return result


def check_env_file_permissions(
    path: Path,
    *,
    platform_name: str = sys.platform,
) -> tuple[bool, str]:
    """Verify ``path`` exists, is a regular file, and enforces POSIX ``0600`` (or stricter)."""
    if not path.exists():
        return False, f"Environment file not found: {path}"
    try:
        st = os.stat(path)
    except OSError as exc:
        return False, f"Cannot stat environment file {path}: {exc}"
    if not stat.S_ISREG(st.st_mode):
        return False, f"Environment file must be a regular file: {path}"
    if platform_name != "win32":
        mode = stat.S_IMODE(st.st_mode)
        if mode & 0o077 != 0:
            return (
                False,
                f"Insecure permissions ({oct(mode)}) on {path}: group/other access is not allowed. "
                f"Fix with: chmod 600 {path}",
            )
    return True, ""


def _sanitize_single_line(value: str) -> str:
    return value.replace("\r", "").replace("\n", "").replace("\x00", "")


def build_env_file_template(default_path_env: Optional[str] = None) -> str:
    """Build a starter ``0600`` ``serve.env`` template without embedding secrets."""
    raw_path = (
        default_path_env
        if default_path_env is not None
        else os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    )
    safe_path = _sanitize_single_line(raw_path).strip() or "/usr/local/bin:/usr/bin:/bin"
    return (
        "# Zima unified gateway environment file (keep mode 0600).\n"
        "# Shared by Linux systemd EnvironmentFile and macOS launchd (`zima serve --env-file`).\n"
        "# Store PATH, ZIMA_WEBHOOK_SECRET, and provider keys here instead of editing service units.\n"
        "#\n"
        "# Required when webhook (--pjob / --smee-url) is enabled:\n"
        "# ZIMA_WEBHOOK_SECRET=replace-with-strong-webhook-secret\n"
        "#\n"
        "# Optional port/host overrides (keep 127.0.0.1 for smee mode):\n"
        "# ZIMA_SERVE_PORT=8765\n"
        "# ZIMA_SERVE_HOST=127.0.0.1\n"
        f"PATH={safe_path}\n"
    )


def ensure_env_file(
    path: Path,
    *,
    default_path_env: Optional[str] = None,
    platform_name: str = sys.platform,
) -> tuple[bool, str]:
    """Ensure ``path`` exists with safe ``0600`` permissions.

    Returns ``(True, 'existing')``, ``(True, 'created')``, or ``(False, error_message)``.
    """
    if path.exists():
        ok, err = check_env_file_permissions(path, platform_name=platform_name)
        return (True, "existing") if ok else (False, err)

    content = build_env_file_template(default_path_env=default_path_env)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if platform_name != "win32":
            fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            fd_owned = False
            try:
                os.fchmod(fd, 0o600)
                fh = os.fdopen(fd, "w", encoding="utf-8")
                fd_owned = True
                with fh:
                    fh.write(content)
            except BaseException:
                if not fd_owned:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                raise
        else:
            with open(path, "x", encoding="utf-8") as fh:
                fh.write(content)
    except FileExistsError:
        ok, err = check_env_file_permissions(path, platform_name=platform_name)
        return (True, "existing") if ok else (False, err)
    except OSError as exc:
        return False, f"Failed to create environment file {path}: {exc}"
    return True, "created"


def load_serve_env_file(
    path: Path,
    *,
    enforce_permissions: bool = True,
    platform_name: str = sys.platform,
) -> dict[str, str]:
    """Validate permissions (on POSIX) and parse a ``serve.env`` file into a dict."""
    if enforce_permissions:
        ok, err = check_env_file_permissions(path, platform_name=platform_name)
        if not ok:
            raise ValueError(err)
    elif not path.exists():
        raise ValueError(f"Environment file not found: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"Failed to read environment file {path}: {exc}") from exc
    return parse_env_file_content(raw)


def _check_no_control_chars(label: str, value: str) -> Optional[str]:
    if _CONTROL_CHARS_RE.search(value):
        return f"{label} must not contain newline or NUL characters"
    return None


def validate_service_spec(
    spec: ServiceSpec,
    *,
    config_store: Optional[ConfigManager] = None,
) -> list[str]:
    """Validate a :class:`ServiceSpec` fail-closed before rendering or installing."""
    errors: list[str] = []

    if spec.platform not in {"linux", "macos"}:
        errors.append(f"Unsupported platform '{spec.platform}': expected 'linux' or 'macos'")
    else:
        name_ok, name_err = validate_service_name(spec.service_name, spec.platform)
        if not name_ok:
            errors.append(name_err)

    if not spec.zima_cmd or not spec.zima_cmd[0]:
        errors.append("Executable command (--zima-bin) cannot be empty")
    else:
        first_token = spec.zima_cmd[0]
        if not (first_token.startswith("/") or (len(first_token) >= 3 and first_token[1] == ":")):
            errors.append(
                f"Executable '{first_token}' must be an absolute path for OS service managers"
            )
        for idx, tok in enumerate(spec.zima_cmd):
            ctrl_err = _check_no_control_chars(f"zima_cmd[{idx}]", tok)
            if ctrl_err:
                errors.append(ctrl_err)

    for label, path_val in (
        ("--env-file", str(spec.env_file)),
        ("ZIMA_HOME", str(spec.zima_home)),
        ("log_file", str(spec.log_file)) if spec.log_file is not None else ("", ""),
    ):
        if label:
            ctrl_err = _check_no_control_chars(label, path_val)
            if ctrl_err:
                errors.append(ctrl_err)

    # Delegate gateway option validation to the single source of truth.
    # For offline render/install, webhook secret comes from serve.env at runtime
    # (unless the caller explicitly asked for --allow-no-secret, which must still
    # be checked against --smee-url and non-loopback --host guards).
    placeholder_secret = (
        "env-file-runtime-secret" if (spec.routes and not spec.allow_no_secret) else None
    )
    gw_cfg = GatewayConfig(
        port=spec.port,
        host=spec.host,
        routes=list(spec.routes),
        secret=placeholder_secret,
        allow_no_secret=spec.allow_no_secret,
        skip_draft=spec.skip_draft,
        smee_url=spec.smee_url,
        schedule=spec.schedule,
    )
    errors.extend(validate_gateway_config(gw_cfg, config_store=config_store))
    return errors


def build_serve_exec_argv(spec: ServiceSpec, *, include_env_file_arg: bool) -> list[str]:
    """Build ``zima serve --foreground`` argv without ever embedding secrets."""
    argv: list[str] = [
        *spec.zima_cmd,
        "serve",
        "--foreground",
    ]
    if include_env_file_arg:
        argv.extend(["--env-file", str(spec.env_file)])
    argv.extend(["--port", str(spec.port)])
    if spec.host and spec.host != "127.0.0.1":
        argv.extend(["--host", spec.host])
    for route in spec.routes:
        argv.extend(["--pjob", route.code])
        if route.repo is not None:
            argv.extend(["--repo", route.repo])
    if spec.smee_url:
        argv.extend(["--smee-url", spec.smee_url])
    if spec.allow_no_secret:
        argv.append("--allow-no-secret")
    if not spec.skip_draft:
        argv.append("--no-skip-draft")
    if spec.schedule:
        argv.extend(["--schedule", spec.schedule])
    return argv


def _systemd_escape_arg(token: str) -> str:
    """Escape a single systemd ExecStart/EnvironmentFile argument safely."""
    if _CONTROL_CHARS_RE.search(token):
        raise ValueError("systemd directive values cannot contain newlines or NUL")
    # Double '%' so systemd does not treat literal '%' in paths/args as specifiers.
    escaped = token.replace("%", "%%")
    needs_quotes = any(ch.isspace() or ch in {'"', "'", "\\", ";", "$"} for ch in escaped)
    if not needs_quotes:
        return escaped
    escaped = escaped.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _systemd_escape_env_assignment(key: str, value: str) -> str:
    """Format a systemd ``Environment="KEY=VALUE"`` assignment safely."""
    if _CONTROL_CHARS_RE.search(value):
        raise ValueError(f"Environment value for {key} cannot contain newlines or NUL")
    escaped = value.replace("%", "%%").replace("\\", "\\\\").replace('"', '\\"')
    return f'"{key}={escaped}"'


def render_systemd_unit(spec: ServiceSpec) -> str:
    """Render a Linux ``systemd --user`` unit file for ``zima serve --foreground``."""
    argv = build_serve_exec_argv(spec, include_env_file_arg=False)
    exec_start = " ".join(_systemd_escape_arg(tok) for tok in argv)
    env_file_val = _systemd_escape_arg(str(spec.env_file))
    zima_home_env = _systemd_escape_env_assignment("ZIMA_HOME", str(spec.zima_home))

    lines = [
        "# Managed by `zima service` — runs `zima serve --foreground`.",
        "# Keep PATH, ZIMA_WEBHOOK_SECRET, and provider keys in EnvironmentFile (mode 0600).",
        "[Unit]",
        "Description=Zima Blue Unified Gateway (zima serve)",
        "After=network-online.target",
        "Wants=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        f"EnvironmentFile={env_file_val}",
        'Environment="PYTHONUNBUFFERED=1"',
        f"Environment={zima_home_env}",
        f"ExecStart={exec_start}",
        "Restart=on-failure",
        f"RestartSec={DEFAULT_RESTART_SECONDS}",
        f"TimeoutStopSec={DEFAULT_STOP_TIMEOUT_SECONDS}",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines)


def render_launchd_plist(spec: ServiceSpec) -> str:
    """Render a macOS ``launchd`` LaunchAgent XML plist parseable by ``plistlib.loads()``."""
    canonical_label = normalize_service_name(spec.service_name, "macos")
    argv = build_serve_exec_argv(spec, include_env_file_arg=True)
    log_path = (
        spec.log_file if spec.log_file is not None else get_default_service_log_file(spec.zima_home)
    )
    payload: dict[str, Any] = {
        "Label": canonical_label,
        "ProgramArguments": argv,
        "EnvironmentVariables": {
            "PYTHONUNBUFFERED": "1",
            "ZIMA_HOME": str(spec.zima_home),
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": DEFAULT_RESTART_SECONDS,
        "ExitTimeOut": DEFAULT_STOP_TIMEOUT_SECONDS,
        "StandardOutPath": str(log_path),
        "StandardErrorPath": str(log_path),
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True).decode("utf-8")


def render_service_config(
    spec: ServiceSpec,
    *,
    config_store: Optional[ConfigManager] = None,
) -> str:
    """Validate ``spec`` and render the target platform's service configuration."""
    errors = validate_service_spec(spec, config_store=config_store)
    if errors:
        raise ValueError("; ".join(errors))
    if spec.platform == "linux":
        return render_systemd_unit(spec)
    if spec.platform == "macos":
        return render_launchd_plist(spec)
    raise ValueError(f"Unsupported platform '{spec.platform}'")


def _write_text_atomic(path: Path, content: str, *, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp_path, mode)
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def _run_manager_cmd(
    cmd: list[str],
    *,
    runner: CommandRunner,
    timeout: float = 15.0,
) -> tuple[bool, int, str, str]:
    try:
        res = runner(
            cmd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError:
        return False, 127, "", f"Command not found: {cmd[0]}"
    except (subprocess.TimeoutExpired, OSError) as exc:
        return False, 1, "", str(exc)
    return (
        res.returncode == 0,
        res.returncode,
        (res.stdout or "").strip(),
        (res.stderr or "").strip(),
    )


def _current_uid() -> int:
    getuid = getattr(os, "getuid", None)
    return int(getuid()) if callable(getuid) else 0


def _env_file_has_webhook_secret(env_file: Path) -> bool:
    try:
        parsed = parse_env_file_content(env_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return bool((parsed.get("ZIMA_WEBHOOK_SECRET") or "").strip())


def install_service(
    spec: ServiceSpec,
    *,
    force: bool = False,
    start: bool = True,
    home_dir: Optional[Path] = None,
    config_store: Optional[ConfigManager] = None,
    runner: CommandRunner = subprocess.run,
    platform_name: str = sys.platform,
) -> InstallResult:
    """Render and install the OS service unit/plist with permission and anti-clobber guards."""
    canonical = normalize_service_name(spec.service_name, spec.platform)
    errors = validate_service_spec(spec, config_store=config_store)
    if errors:
        return InstallResult(
            ok=False,
            platform=spec.platform,
            service_name=canonical,
            env_file=spec.env_file,
            error="\n".join(errors),
        )

    service_file = get_service_file_path(spec.platform, canonical, home_dir=home_dir)
    existed_before = service_file.exists()
    if existed_before and not force:
        return InstallResult(
            ok=False,
            platform=spec.platform,
            service_name=canonical,
            service_file=service_file,
            env_file=spec.env_file,
            error=(
                f"Service file already exists: {service_file}. " "Re-run with --force to overwrite."
            ),
        )

    env_ok, env_state = ensure_env_file(spec.env_file, platform_name=platform_name)
    if not env_ok:
        return InstallResult(
            ok=False,
            platform=spec.platform,
            service_name=canonical,
            service_file=service_file,
            env_file=spec.env_file,
            error=env_state,
        )
    env_created = env_state == "created"

    # Parse existing env file syntax up front so broken KEY=VALUE files fail closed.
    try:
        parse_env_file_content(spec.env_file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return InstallResult(
            ok=False,
            platform=spec.platform,
            service_name=canonical,
            service_file=service_file,
            env_file=spec.env_file,
            env_file_created=env_created,
            error=f"Invalid environment file {spec.env_file}: {exc}",
        )

    rendered = render_service_config(spec, config_store=config_store)
    if spec.platform == "macos":
        log_path = (
            spec.log_file
            if spec.log_file is not None
            else get_default_service_log_file(spec.zima_home)
        )
        log_path.parent.mkdir(parents=True, exist_ok=True)

    try:
        _write_text_atomic(service_file, rendered, mode=0o644)
    except OSError as exc:
        return InstallResult(
            ok=False,
            platform=spec.platform,
            service_name=canonical,
            service_file=service_file,
            env_file=spec.env_file,
            env_file_created=env_created,
            error=f"Failed to write service file {service_file}: {exc}",
        )

    warnings: list[str] = []
    commands_run: list[list[str]] = []
    needs_secret = spec.webhook_enabled and not spec.allow_no_secret
    pending_secret = needs_secret and not _env_file_has_webhook_secret(spec.env_file)
    should_start = start and not pending_secret

    if pending_secret:
        warnings.append(
            f"ZIMA_WEBHOOK_SECRET is not set in {spec.env_file}; service was installed but not "
            "started. Set ZIMA_WEBHOOK_SECRET and then start the service."
        )

    if spec.platform == "linux":
        unit = f"{canonical}.service"
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        commands_run.append(reload_cmd)
        ok, _, _, err = _run_manager_cmd(reload_cmd, runner=runner)
        if not ok:
            return InstallResult(
                ok=False,
                platform=spec.platform,
                service_name=canonical,
                service_file=service_file,
                env_file=spec.env_file,
                env_file_created=env_created,
                commands_run=commands_run,
                warnings=warnings,
                error=f"systemctl --user daemon-reload failed: {err}",
            )

        if should_start and existed_before:
            enable_cmd = ["systemctl", "--user", "enable", unit]
            commands_run.append(enable_cmd)
            ok, _, _, err = _run_manager_cmd(enable_cmd, runner=runner)
            if not ok:
                return InstallResult(
                    ok=False,
                    platform=spec.platform,
                    service_name=canonical,
                    service_file=service_file,
                    env_file=spec.env_file,
                    env_file_created=env_created,
                    commands_run=commands_run,
                    warnings=warnings,
                    error=f"systemctl --user enable failed: {err}",
                )
            restart_cmd = ["systemctl", "--user", "restart", unit]
            commands_run.append(restart_cmd)
            ok, _, _, err = _run_manager_cmd(restart_cmd, runner=runner)
            if not ok:
                return InstallResult(
                    ok=False,
                    platform=spec.platform,
                    service_name=canonical,
                    service_file=service_file,
                    env_file=spec.env_file,
                    env_file_created=env_created,
                    commands_run=commands_run,
                    warnings=warnings,
                    error=f"systemctl --user restart failed: {err}",
                )
        else:
            enable_cmd = ["systemctl", "--user", "enable"]
            if should_start:
                enable_cmd.append("--now")
            enable_cmd.append(unit)
            commands_run.append(enable_cmd)
            ok, _, _, err = _run_manager_cmd(enable_cmd, runner=runner)
            if not ok:
                return InstallResult(
                    ok=False,
                    platform=spec.platform,
                    service_name=canonical,
                    service_file=service_file,
                    env_file=spec.env_file,
                    env_file_created=env_created,
                    commands_run=commands_run,
                    warnings=warnings,
                    error=f"systemctl --user enable failed: {err}",
                )

        return InstallResult(
            ok=True,
            platform=spec.platform,
            service_name=canonical,
            service_file=service_file,
            env_file=spec.env_file,
            env_file_created=env_created,
            started=should_start,
            pending_secret=pending_secret,
            commands_run=commands_run,
            warnings=warnings,
        )

    # macOS launchd
    domain = f"gui/{_current_uid()}"
    if should_start:
        if existed_before:
            bootout_cmd = ["launchctl", "bootout", domain, str(service_file)]
            commands_run.append(bootout_cmd)
            # Ignore non-zero when the previous LaunchAgent was not loaded.
            _run_manager_cmd(bootout_cmd, runner=runner)
        bootstrap_cmd = ["launchctl", "bootstrap", domain, str(service_file)]
        commands_run.append(bootstrap_cmd)
        ok, _, _, err = _run_manager_cmd(bootstrap_cmd, runner=runner)
        if not ok:
            return InstallResult(
                ok=False,
                platform=spec.platform,
                service_name=canonical,
                service_file=service_file,
                env_file=spec.env_file,
                env_file_created=env_created,
                commands_run=commands_run,
                warnings=warnings,
                error=f"launchctl bootstrap failed: {err}",
            )

    return InstallResult(
        ok=True,
        platform=spec.platform,
        service_name=canonical,
        service_file=service_file,
        env_file=spec.env_file,
        env_file_created=env_created,
        started=should_start,
        pending_secret=pending_secret,
        commands_run=commands_run,
        warnings=warnings,
    )


def uninstall_service(
    platform: str,
    service_name: str,
    *,
    home_dir: Optional[Path] = None,
    runner: CommandRunner = subprocess.run,
) -> UninstallResult:
    """Stop, unregister, and remove a managed host service (never deletes ``serve.env``)."""
    name_ok, name_err = validate_service_name(service_name, platform)
    if not name_ok:
        return UninstallResult(
            ok=False,
            platform=platform,
            service_name=service_name,
            error=name_err,
        )

    canonical = normalize_service_name(service_name, platform)
    service_file = get_service_file_path(platform, canonical, home_dir=home_dir)
    if not service_file.exists():
        return UninstallResult(
            ok=True,
            platform=platform,
            service_name=canonical,
            service_file=service_file,
            removed=False,
        )

    commands_run: list[list[str]] = []
    warnings: list[str] = []

    if platform == "linux":
        unit = f"{canonical}.service"
        disable_cmd = ["systemctl", "--user", "disable", "--now", unit]
        commands_run.append(disable_cmd)
        ok, _, _, err = _run_manager_cmd(disable_cmd, runner=runner)
        if not ok and err:
            warnings.append(f"systemctl disable warning: {err}")
        try:
            service_file.unlink(missing_ok=True)
        except OSError as exc:
            return UninstallResult(
                ok=False,
                platform=platform,
                service_name=canonical,
                service_file=service_file,
                commands_run=commands_run,
                warnings=warnings,
                error=f"Failed to remove {service_file}: {exc}",
            )
        reload_cmd = ["systemctl", "--user", "daemon-reload"]
        commands_run.append(reload_cmd)
        ok, _, _, err = _run_manager_cmd(reload_cmd, runner=runner)
        if not ok and err:
            warnings.append(f"systemctl daemon-reload warning: {err}")
        return UninstallResult(
            ok=True,
            platform=platform,
            service_name=canonical,
            service_file=service_file,
            removed=True,
            commands_run=commands_run,
            warnings=warnings,
        )

    if platform == "macos":
        domain = f"gui/{_current_uid()}"
        bootout_cmd = ["launchctl", "bootout", domain, str(service_file)]
        commands_run.append(bootout_cmd)
        ok, _, _, err = _run_manager_cmd(bootout_cmd, runner=runner)
        if not ok and err:
            warnings.append(f"launchctl bootout warning: {err}")
        try:
            service_file.unlink(missing_ok=True)
        except OSError as exc:
            return UninstallResult(
                ok=False,
                platform=platform,
                service_name=canonical,
                service_file=service_file,
                commands_run=commands_run,
                warnings=warnings,
                error=f"Failed to remove {service_file}: {exc}",
            )
        return UninstallResult(
            ok=True,
            platform=platform,
            service_name=canonical,
            service_file=service_file,
            removed=True,
            commands_run=commands_run,
            warnings=warnings,
        )

    return UninstallResult(
        ok=False,
        platform=platform,
        service_name=canonical,
        error=f"Unsupported platform '{platform}'",
    )


def get_service_status(
    platform: str,
    service_name: str,
    *,
    port: Optional[int] = None,
    env_file: Optional[Path] = None,
    home_dir: Optional[Path] = None,
    runner: CommandRunner = subprocess.run,
    probe_fn: Optional[Callable[..., Optional[GatewayProbe]]] = None,
    platform_name: str = sys.platform,
) -> ServiceStatus:
    """Inspect OS service registration, ``serve.env`` permissions, and live ``/health``."""
    canonical = normalize_service_name(service_name, platform)
    service_file = get_service_file_path(platform, canonical, home_dir=home_dir)
    installed = service_file.exists()

    resolved_env = get_default_env_file() if env_file is None else env_file
    env_ok, env_msg = check_env_file_permissions(resolved_env, platform_name=platform_name)

    manager_enabled: Optional[bool] = None
    manager_active: Optional[bool] = None
    manager_detail = ""

    if platform == "linux":
        unit = f"{canonical}.service"
        ok_en, _, out_en, err_en = _run_manager_cmd(
            ["systemctl", "--user", "is-enabled", unit], runner=runner
        )
        manager_enabled = ok_en or out_en == "enabled"
        ok_act, _, out_act, err_act = _run_manager_cmd(
            ["systemctl", "--user", "is-active", unit], runner=runner
        )
        manager_active = ok_act or out_act == "active"
        manager_detail = out_act or err_act or out_en or err_en
    elif platform == "macos":
        target = f"gui/{_current_uid()}/{canonical}"
        ok_pr, _, out_pr, err_pr = _run_manager_cmd(["launchctl", "print", target], runner=runner)
        manager_enabled = installed
        manager_active = ok_pr and ("state = running" in out_pr or "pid =" in out_pr)
        manager_detail = "running" if manager_active else (err_pr or "not loaded")

    target_port = DEFAULT_SERVE_PORT if port is None else port
    active_probe = probe_gateway if probe_fn is None else probe_fn
    probe = active_probe(port=target_port, clean_stale_pid=False)
    return ServiceStatus(
        platform=platform,
        service_name=canonical,
        service_file=service_file,
        installed=installed,
        manager_enabled=manager_enabled,
        manager_active=manager_active,
        manager_detail=manager_detail,
        env_file=resolved_env,
        env_file_ok=env_ok,
        env_file_message=env_msg or "ok (0600)",
        gateway_healthy=probe is not None,
        gateway_pid=probe.pid if probe is not None else None,
        gateway_port=probe.port if probe is not None else target_port,
        health=probe.health if probe is not None else None,
    )
