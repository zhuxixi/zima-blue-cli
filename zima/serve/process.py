"""Self-hosted background lifecycle management for `zima serve` (#312).

Mirrors JFox's systemd-free daemon architecture while eliminating dual-probe
semantics: ``probe_gateway()`` is the single source of truth for ``start``,
``stop``, and ``status``, querying ``GET /health`` directly over loopback with
proxies explicitly disabled.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

from zima.config.manager import ConfigManager
from zima.execution.history import _is_pid_alive
from zima.execution.process_control import terminate_pid, terminate_process
from zima.serve.runtime import (
    GatewayConfig,
    read_pid_file,
    remove_pid_file_if_owned,
    validate_gateway_config,
    write_pid_file_atomic,
)
from zima.utils import get_zima_home

DEFAULT_SERVE_PORT: int = 8765
DEFAULT_STARTUP_TIMEOUT: float = 15.0
DEFAULT_STOP_TIMEOUT: float = 10.0
_POLL_INTERVAL_SECONDS: float = 0.1


@dataclass
class GatewayProbe:
    """Result of a successful loopback ``GET /health`` probe."""

    host: str
    port: int
    pid: int
    health: dict[str, Any]
    pid_data: Optional[dict[str, Any]] = None


@dataclass
class GatewayStatus:
    """Structured gateway status for ``zima serve status``."""

    running: bool
    host: str
    port: int
    pid: Optional[int] = None
    health: Optional[dict[str, Any]] = None
    pid_data: Optional[dict[str, Any]] = None
    stale_pid_cleaned: bool = False
    unreachable_pid: Optional[int] = None


@dataclass
class StartResult:
    """Result of ``start_gateway()``."""

    ok: bool
    pid: Optional[int] = None
    port: int = DEFAULT_SERVE_PORT
    log_file: Optional[Path] = None
    health: Optional[dict[str, Any]] = None
    error: str = ""
    already_running: bool = False


@dataclass
class StopResult:
    """Result of ``stop_gateway()``."""

    ok: bool
    stopped: bool
    method: str  # "http" | "signal" | "not_running" | "timeout"
    pid: Optional[int] = None
    stale_pid_cleaned: bool = False
    error: str = ""


def get_serve_dir() -> Path:
    """Return the runtime state directory for ``zima serve`` (isolated from legacy daemon/)."""
    return get_zima_home() / "serve"


def get_pid_file() -> Path:
    """Return the path to the gateway PID metadata file."""
    return get_serve_dir() / "serve.pid"


def get_log_file() -> Path:
    """Return the path to the detached background gateway log file."""
    return get_serve_dir() / "serve.log"


def _no_proxy_opener() -> urllib.request.OpenerDirector:
    """Return a urllib opener that bypasses HTTP_PROXY / ALL_PROXY for loopback control calls."""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _basename_any_os(path: str) -> str:
    """Return the lowercased basename for either POSIX or Windows paths."""
    return path.replace("\\", "/").rsplit("/", 1)[-1].lower()


def _is_zima_bin(token: str) -> bool:
    return _basename_any_os(token) in {"zima", "zima.exe", "zima-script.py"}


def _is_python_bin(token: str) -> bool:
    name = _basename_any_os(token)
    return name.startswith("python") or name.startswith("pypy")


def _argv_is_zima_serve(tokens: list[str]) -> bool:
    """Return True iff an argv token list represents a ``zima serve`` process.

    Recognizes all canonical launch forms consistently across platforms:
    - Detached background child: ``python -m zima.serve ...``
    - Direct foreground CLI: ``zima serve --foreground ...`` (or ``zima.exe``)
    - Shebang console script on POSIX: ``python [flags] /path/to/zima serve --foreground ...``
    - Module foreground CLI: ``python -m zima serve --foreground ...``
    """
    if not tokens:
        return False

    # 1. Detached background child: `python ... -m zima.serve ...`
    for idx, token in enumerate(tokens):
        if token == "-mzima.serve":
            return True
        if token == "-m" and idx + 1 < len(tokens) and tokens[idx + 1] == "zima.serve":
            return True

    # 2. Direct foreground CLI: `zima serve ... --foreground ...`
    if _is_zima_bin(tokens[0]):
        return len(tokens) >= 3 and tokens[1] == "serve" and "--foreground" in tokens[2:]

    # 3. Module foreground CLI: `python ... -m zima serve ... --foreground ...`
    for idx, token in enumerate(tokens):
        sub_idx: Optional[int] = None
        if token == "-mzima":
            sub_idx = idx + 1
        elif token == "-m" and idx + 1 < len(tokens) and tokens[idx + 1] == "zima":
            sub_idx = idx + 2
        if sub_idx is not None:
            return (
                sub_idx < len(tokens)
                and tokens[sub_idx] == "serve"
                and "--foreground" in tokens[sub_idx + 1 :]
            )

    # 4. POSIX shebang console script: `<python> [flags] <.../zima> serve ... --foreground ...`
    if _is_python_bin(tokens[0]):
        i = 1
        while i < len(tokens) and tokens[i].startswith("-"):
            flag = tokens[i]
            if flag == "-c":
                return False
            if flag in {"-W", "-X"}:
                i += 2
                continue
            i += 1
        if (
            i < len(tokens)
            and _is_zima_bin(tokens[i])
            and i + 1 < len(tokens)
            and tokens[i + 1] == "serve"
            and "--foreground" in tokens[i + 2 :]
        ):
            return True

    return False


def _strip_outer_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in {"'", '"'}:
        return token[1:-1]
    return token


def _cmdline_is_zima_serve(cmdline: str) -> bool:
    """Return True iff a flat command line string represents a ``zima serve`` process."""
    if not cmdline or not cmdline.strip():
        return False
    try:
        raw_tokens = shlex.split(cmdline, posix=False)
    except ValueError:
        raw_tokens = cmdline.split()
    tokens = [_strip_outer_quotes(t) for t in raw_tokens if t]
    return _argv_is_zima_serve(tokens)


def _identify_gateway_process(pid: int) -> Optional[bool]:
    """Verify whether ``pid`` is a live ``zima serve`` gateway process.

    Returns:
        ``True``  — process is alive and its command line matches ``zima serve``.
        ``False`` — process is dead, owned by another user, or confirmed to be an
                    unrelated process (PID reuse).
        ``None``  — process is alive, but OS command-line inspection failed
                    unexpectedly (fail-closed: callers must NOT signal ``pid``).
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not _is_pid_alive(pid):
        return False

    if sys.platform == "win32":
        try:
            ps_cmd = f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10.0,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
            return None
        if res.returncode != 0:
            return None
        text = res.stdout.strip()
        if not text:
            # Empty CommandLine on Windows means the process exited or belongs
            # to an elevated/different account — not our gateway.
            return False
        return _cmdline_is_zima_serve(text)

    if Path("/proc").is_dir():
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            return False
        except OSError:
            return None
        if not raw:
            return False
        tokens = [part.decode("utf-8", errors="replace") for part in raw.split(b"\x00") if part]
        return _argv_is_zima_serve(tokens)

    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "command="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError):
        return None
    if res.returncode != 0:
        return False
    text = res.stdout.strip()
    if not text:
        return False
    return _cmdline_is_zima_serve(text)


def _is_zima_health_payload(payload: Any) -> bool:
    """Verify a JSON payload matches the ``zima serve`` ``GET /health`` contract."""
    if not isinstance(payload, dict):
        return False
    if payload.get("status") != "ok":
        return False
    if payload.get("service") != "zima-serve":
        return False
    pid = payload.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    return "version" in payload and "routes_count" in payload


def http_health_check(
    host: str = "127.0.0.1",
    port: int = DEFAULT_SERVE_PORT,
    *,
    timeout: float = 2.0,
) -> Optional[dict[str, Any]]:
    """Query ``GET http://{host}:{port}/health`` directly (no proxy).

    Returns the validated JSON dict when a Zima gateway answers 200 OK, else None.
    """
    url = f"http://{host}:{port}/health"
    try:
        opener = _no_proxy_opener()
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            data = json.loads(resp.read().decode("utf-8"))
        return data if _is_zima_health_payload(data) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def http_shutdown(
    host: str = "127.0.0.1",
    port: int = DEFAULT_SERVE_PORT,
    *,
    timeout: float = 3.0,
) -> bool:
    """Send ``POST http://{host}:{port}/shutdown`` directly (no proxy)."""
    url = f"http://{host}:{port}/shutdown"
    req = urllib.request.Request(url, method="POST", data=b"")
    try:
        opener = _no_proxy_opener()
        with opener.open(req, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return False
            data = json.loads(resp.read().decode("utf-8"))
        return isinstance(data, dict) and data.get("status") == "shutting_down"
    except (OSError, ValueError, urllib.error.URLError):
        return False


def _resolve_target(port: Optional[int], pid_data: Optional[dict[str, Any]]) -> tuple[str, int]:
    """Resolve the canonical ``(host, port)`` target for control-plane probing."""
    if port is not None:
        return "127.0.0.1", port
    if pid_data is not None:
        return pid_data["host"], pid_data["port"]
    return "127.0.0.1", DEFAULT_SERVE_PORT


def probe_gateway(
    *,
    port: Optional[int] = None,
    clean_stale_pid: bool = False,
    timeout: float = 2.0,
    pid_file: Optional[Path] = None,
) -> Optional[GatewayProbe]:
    """Probe the running gateway using ``GET /health`` as the single source of truth.

    Args:
        port: Explicit port override; when provided, only ``127.0.0.1:<port>`` is probed.
        clean_stale_pid: When True and ``/health`` fails, delete ``serve.pid`` if it is
            corrupt or references a dead process for the target port.
        timeout: HTTP timeout in seconds.
        pid_file: Optional override path for the PID metadata file.
    """
    pid_path = get_pid_file() if pid_file is None else pid_file
    pid_exists = pid_path.exists()
    pid_data = read_pid_file(pid_path)

    if pid_exists and pid_data is None and clean_stale_pid:
        pid_path.unlink(missing_ok=True)

    host, target_port = _resolve_target(port, pid_data)
    health = http_health_check(host, target_port, timeout=timeout)
    if health is not None:
        matched_pid_data = (
            pid_data if (pid_data is not None and pid_data["port"] == target_port) else None
        )
        return GatewayProbe(
            host=host,
            port=target_port,
            pid=health["pid"],
            health=health,
            pid_data=matched_pid_data,
        )

    if (
        clean_stale_pid
        and pid_data is not None
        and (port is None or pid_data["port"] == port)
        and _identify_gateway_process(pid_data["pid"]) is False
    ):
        remove_pid_file_if_owned(pid_path, pid_data["pid"])

    return None


def get_gateway_status(
    *,
    port: Optional[int] = None,
    clean_stale_pid: bool = True,
    timeout: float = 2.0,
    pid_file: Optional[Path] = None,
) -> GatewayStatus:
    """Return structured status for ``zima serve status``, cleaning dead stale PIDs."""
    pid_path = get_pid_file() if pid_file is None else pid_file
    had_pid_before = pid_path.exists()
    pid_data_before = read_pid_file(pid_path)
    host, target_port = _resolve_target(port, pid_data_before)

    probe = probe_gateway(
        port=port,
        clean_stale_pid=clean_stale_pid,
        timeout=timeout,
        pid_file=pid_path,
    )
    if probe is not None:
        return GatewayStatus(
            running=True,
            host=probe.host,
            port=probe.port,
            pid=probe.pid,
            health=probe.health,
            pid_data=probe.pid_data,
        )

    stale_cleaned = had_pid_before and not pid_path.exists()
    remaining_pid_data = read_pid_file(pid_path)
    unreachable_pid: Optional[int] = None
    if remaining_pid_data is not None and (port is None or remaining_pid_data["port"] == port):
        if _identify_gateway_process(remaining_pid_data["pid"]) is not False:
            unreachable_pid = remaining_pid_data["pid"]

    return GatewayStatus(
        running=False,
        host=host,
        port=target_port,
        stale_pid_cleaned=stale_cleaned,
        unreachable_pid=unreachable_pid,
    )


def _build_child_argv(cfg: GatewayConfig, *, pid_file: Path) -> list[str]:
    """Build argv for detached ``python -m zima.serve`` without leaking secrets on argv."""
    argv: list[str] = [
        sys.executable,
        "-m",
        "zima.serve",
        "--port",
        str(cfg.port),
        "--pid-file",
        str(pid_file),
    ]
    for route in cfg.routes:
        argv.extend(["--pjob", route.code])
        if route.repo is not None:
            argv.extend(["--repo", route.repo])
    for route_code in cfg.route_codes:
        argv.extend(["--route", route_code])
    for source_code in cfg.poll_sources:
        argv.extend(["--poll-source", source_code])
    if cfg.smee_url:
        argv.extend(["--smee-url", cfg.smee_url])
    if cfg.allow_no_secret:
        argv.append("--allow-no-secret")
    if not cfg.skip_draft:
        argv.append("--no-skip-draft")
    if cfg.schedule:
        argv.extend(["--schedule", cfg.schedule])
    if cfg.max_concurrency is not None:
        argv.extend(["--max-concurrency", str(cfg.max_concurrency)])
    return argv


def _build_child_env(cfg: GatewayConfig) -> dict[str, str]:
    """Build child environment passing webhook secret via env var rather than argv."""
    env = os.environ.copy()
    if cfg.secret:
        env["ZIMA_WEBHOOK_SECRET"] = cfg.secret
    else:
        env.pop("ZIMA_WEBHOOK_SECRET", None)
    return env


def start_gateway(
    cfg: GatewayConfig,
    *,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    config_store: Optional[ConfigManager] = None,
    pid_file: Optional[Path] = None,
    log_file: Optional[Path] = None,
) -> StartResult:
    """Start the unified gateway as a detached background process and wait for ``/health``."""
    errors = validate_gateway_config(cfg, config_store=config_store)
    if errors:
        return StartResult(ok=False, port=cfg.port, error="\n".join(errors))

    pid_path = get_pid_file() if pid_file is None else pid_file
    log_path = get_log_file() if log_file is None else log_file

    existing = probe_gateway(port=cfg.port, clean_stale_pid=True, pid_file=pid_path)
    if existing is not None:
        return StartResult(
            ok=False,
            pid=existing.pid,
            port=existing.port,
            health=existing.health,
            already_running=True,
            error=f"Gateway already running (PID {existing.pid}, port {existing.port})",
        )

    pid_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)

    argv = _build_child_argv(cfg, pid_file=pid_path)
    env = _build_child_env(cfg)

    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NEW_PROCESS_GROUP
            | subprocess.DETACHED_PROCESS
            | subprocess.CREATE_NO_WINDOW
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        with open(log_path, "a", encoding="utf-8") as log_fh:
            proc = subprocess.Popen(argv, stdout=log_fh, **popen_kwargs)
    except OSError as exc:
        return StartResult(ok=False, port=cfg.port, log_file=log_path, error=str(exc))

    deadline = time.monotonic() + max(0.1, startup_timeout)
    while time.monotonic() < deadline:
        rc = proc.poll()
        if rc is not None:
            remove_pid_file_if_owned(pid_path, proc.pid)
            return StartResult(
                ok=False,
                port=cfg.port,
                log_file=log_path,
                error=f"Gateway exited immediately (code {rc}). Check log: {log_path}",
            )
        health = http_health_check("127.0.0.1", cfg.port, timeout=1.0)
        if health is not None:
            real_pid = health["pid"]
            if read_pid_file(pid_path) is None:
                write_pid_file_atomic(
                    pid_path,
                    {
                        "pid": real_pid,
                        "host": "127.0.0.1",
                        "port": cfg.port,
                        "started_at": datetime.now(timezone.utc).astimezone().isoformat(),
                        "webhook_enabled": cfg.webhook_enabled,
                        "poll_sources": list(cfg.poll_sources),
                        "schedule": cfg.schedule,
                    },
                )
            return StartResult(
                ok=True,
                pid=real_pid,
                port=cfg.port,
                log_file=log_path,
                health=health,
            )
        time.sleep(min(_POLL_INTERVAL_SECONDS, max(0.0, deadline - time.monotonic())))

    terminate_process(proc, grace_seconds=3.0, tree=True)
    remove_pid_file_if_owned(pid_path, proc.pid)
    return StartResult(
        ok=False,
        port=cfg.port,
        log_file=log_path,
        error=f"Gateway failed to become healthy within {startup_timeout}s. Check log: {log_path}",
    )


def _wait_stopped(host: str, port: int, pid: Optional[int], timeout: float) -> bool:
    """Wait until both ``/health`` is unreachable and ``pid`` has exited."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        health_gone = http_health_check(host, port, timeout=0.5) is None
        pid_gone = (pid is None or pid <= 0) or (not _is_pid_alive(pid))
        if health_gone and pid_gone:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(_POLL_INTERVAL_SECONDS, remaining))


def stop_gateway(
    *,
    port: Optional[int] = None,
    timeout: float = DEFAULT_STOP_TIMEOUT,
    pid_file: Optional[Path] = None,
) -> StopResult:
    """Stop the running gateway: prefer ``POST /shutdown``, fall back to ``terminate_pid``."""
    pid_path = get_pid_file() if pid_file is None else pid_file
    had_pid_before = pid_path.exists()
    probe = probe_gateway(port=port, clean_stale_pid=True, pid_file=pid_path)

    if probe is None:
        stale_cleaned = had_pid_before and not pid_path.exists()
        remaining_pid_data = read_pid_file(pid_path)
        # Handle a hung gateway whose PID is still alive even though /health failed,
        # ONLY after verifying the PID still belongs to a zima.serve process.
        if remaining_pid_data is not None and (port is None or remaining_pid_data["port"] == port):
            hung_pid = remaining_pid_data["pid"]
            identity = _identify_gateway_process(hung_pid)
            if identity is True:
                terminate_pid(hung_pid, grace_seconds=min(timeout, 5.0), tree=True)
                if _wait_stopped(
                    remaining_pid_data["host"],
                    remaining_pid_data["port"],
                    hung_pid,
                    timeout=2.0,
                ):
                    remove_pid_file_if_owned(pid_path, hung_pid)
                    return StopResult(ok=True, stopped=True, method="signal", pid=hung_pid)
                return StopResult(
                    ok=False,
                    stopped=False,
                    method="timeout",
                    pid=hung_pid,
                    error=f"Unresponsive gateway (PID {hung_pid}) did not exit after force kill",
                )
            if identity is None:
                return StopResult(
                    ok=False,
                    stopped=False,
                    method="timeout",
                    pid=hung_pid,
                    error=(
                        f"Refusing to terminate PID {hung_pid}: "
                        "unable to verify it belongs to a zima serve gateway"
                    ),
                )
            # identity is False (process exited or PID reused between probe and check)
            remove_pid_file_if_owned(pid_path, hung_pid)
            stale_cleaned = had_pid_before and not pid_path.exists()
        return StopResult(
            ok=True,
            stopped=False,
            method="not_running",
            stale_pid_cleaned=stale_cleaned,
        )

    host, target_port, pid = probe.host, probe.port, probe.pid
    if http_shutdown(host, target_port, timeout=3.0):
        if _wait_stopped(host, target_port, pid, timeout=timeout):
            remove_pid_file_if_owned(pid_path, pid)
            return StopResult(ok=True, stopped=True, method="http", pid=pid)

    identity = _identify_gateway_process(pid)
    if identity is False:
        if http_health_check(host, target_port, timeout=0.5) is None:
            remove_pid_file_if_owned(pid_path, pid)
            return StopResult(ok=True, stopped=True, method="http", pid=pid)
        return StopResult(
            ok=False,
            stopped=False,
            method="timeout",
            pid=pid,
            error=f"Refusing to terminate PID {pid}: process no longer matches zima serve",
        )
    if identity is None:
        return StopResult(
            ok=False,
            stopped=False,
            method="timeout",
            pid=pid,
            error=(
                f"Refusing to terminate PID {pid}: "
                "unable to verify it belongs to a zima serve gateway"
            ),
        )

    terminate_pid(pid, grace_seconds=min(timeout, 5.0), tree=True)
    if _wait_stopped(host, target_port, pid, timeout=2.0):
        remove_pid_file_if_owned(pid_path, pid)
        return StopResult(ok=True, stopped=True, method="signal", pid=pid)

    return StopResult(
        ok=False,
        stopped=False,
        method="timeout",
        pid=pid,
        error=f"Gateway (PID {pid}) did not stop within timeout",
    )


def read_gateway_logs(tail: int = 50, *, log_file: Optional[Path] = None) -> list[str]:
    """Read the trailing ``tail`` lines from the detached gateway log file."""
    path = get_log_file() if log_file is None else log_file
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    if tail <= 0:
        return []
    return lines[-tail:]
