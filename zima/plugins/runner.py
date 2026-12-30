"""Isolated plugin environment builder and bounded subprocess executor (#368).

Shared by both out-of-process Push plugins (``CliPushEventSource``) and Pull
plugins (``CliPollingSource``) so timeout enforcement, output byte caps,
process-group teardown, and lingering descendant pipe cleanup remain identical.
"""

from __future__ import annotations

import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

from zima.execution.process_control import terminate_process
from zima.plugins.manifest import is_forbidden_plugin_env
from zima.projection.projector import redact_string

_WAIT_TICK_SECONDS: float = 0.05
_CHUNK_BYTES: int = 8_192

# Minimal cross-platform OS/runtime environment keys preserved for isolated plugins.
# Unrelated host secrets (LLM API keys, tokens, ZIMA_WEBHOOK_SECRET, etc.) are excluded.
SAFE_OS_ENV_KEYS_UPPER: frozenset[str] = frozenset(
    {
        # POSIX / general runtime
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        # Windows essentials (sockets, urandom, process launch, temp dirs)
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "SYSTEMDRIVE",
        "HOMEDRIVE",
        "HOMEPATH",
        "PROGRAMDATA",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "OS",
        "COMPUTERNAME",
    }
)


def venv_bin_dir(venv_dir: Path, *, platform: Optional[str] = None) -> Path:
    """Return the bin/Scripts directory for a virtual environment."""
    plat = sys.platform if platform is None else platform
    return Path(venv_dir) / ("Scripts" if plat == "win32" else "bin")


def venv_python_path(venv_dir: Path, *, platform: Optional[str] = None) -> Path:
    """Return the Python interpreter path inside ``venv_dir``."""
    plat = sys.platform if platform is None else platform
    return venv_bin_dir(venv_dir, platform=plat) / ("python.exe" if plat == "win32" else "python")


def build_isolated_plugin_env(
    base_env: Mapping[str, str],
    *,
    required_env: Sequence[str] = (),
    optional_env: Sequence[str] = (),
    extra_env: Optional[Mapping[str, Optional[str]]] = None,
    venv_dir: Optional[Path] = None,
    platform: Optional[str] = None,
) -> tuple[dict[str, str], list[str]]:
    """Construct a minimal allow-listed child environment for an installed plugin.

    Returns:
        ``(child_env, missing_required)`` where ``missing_required`` lists any
        ``required_env`` variables absent or empty in ``base_env``.
    """
    plat = sys.platform if platform is None else platform
    env: dict[str, str] = {}
    lookup_by_upper: dict[str, tuple[str, str]] = {}
    for key, val in base_env.items():
        lookup_by_upper[key.upper()] = (key, val)
        if key.upper() in SAFE_OS_ENV_KEYS_UPPER and not is_forbidden_plugin_env(key):
            env[key] = val

    missing_required: list[str] = []
    for var_name in required_env:
        if is_forbidden_plugin_env(var_name):
            missing_required.append(var_name)
            continue
        if var_name in base_env and base_env[var_name] != "":
            env[var_name] = base_env[var_name]
        elif plat == "win32" and var_name.upper() in lookup_by_upper:
            _, val = lookup_by_upper[var_name.upper()]
            if val != "":
                env[var_name] = val
            else:
                missing_required.append(var_name)
        else:
            missing_required.append(var_name)

    for var_name in optional_env:
        if is_forbidden_plugin_env(var_name):
            continue
        if var_name in base_env:
            env[var_name] = base_env[var_name]
        elif plat == "win32" and var_name.upper() in lookup_by_upper:
            _, val = lookup_by_upper[var_name.upper()]
            env[var_name] = val

    # Guarantee UTF-8 stdio regardless of host locale.
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"

    if venv_dir is not None:
        vdir = Path(venv_dir)
        bin_dir = str(venv_bin_dir(vdir, platform=plat))
        env["VIRTUAL_ENV"] = str(vdir)
        # Merge PATH case-insensitively on Windows while preserving POSIX 'PATH'.
        path_key = "PATH"
        if plat == "win32":
            for existing_key in list(env.keys()):
                if existing_key.upper() == "PATH":
                    path_key = existing_key
                    break
        sep = ";" if plat == "win32" else ":"
        existing_path = env.get(path_key, "")
        env[path_key] = f"{bin_dir}{sep}{existing_path}" if existing_path else bin_dir

    if extra_env:
        for key, val in extra_env.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = str(val)

    return env, missing_required


@dataclass(frozen=True)
class SubprocessRunResult:
    """Bounded outcome of running a short-lived plugin subprocess."""

    returncode: Optional[int]
    stdout: bytes
    stderr_redacted: str
    timed_out: bool = False
    interrupted: bool = False
    stdout_overflow: bool = False
    pipes_lingered: bool = False
    launch_error: str = ""


def run_bounded_subprocess(
    command: Sequence[str],
    *,
    stdin_bytes: bytes,
    env: Mapping[str, str],
    cwd: Optional[str | Path] = None,
    timeout_seconds: float = 30.0,
    max_output_bytes: int = 4_194_304,
    stderr_max_bytes: int = 65_536,
    stop_event: Optional[threading.Event] = None,
    terminate_grace_seconds: float = 2.0,
) -> SubprocessRunResult:
    """Run ``command`` in its own process group with bounded pipes, timeout, and tree kill."""
    popen_kwargs: dict[str, Any] = {
        "shell": False,
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "env": dict(env),
        "cwd": str(cwd) if cwd is not None else None,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (
            subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True

    try:
        proc = subprocess.Popen(list(command), **popen_kwargs)
    except OSError as exc:
        return SubprocessRunResult(
            returncode=None,
            stdout=b"",
            stderr_redacted="",
            launch_error=redact_string(str(exc)),
        )

    stdout_chunks: list[bytes] = []
    stderr_chunks: list[bytes] = []
    stdout_overflow = threading.Event()
    kill_lock = threading.Lock()
    killed = False

    def _kill_tree(grace: float) -> None:
        nonlocal killed
        with kill_lock:
            if killed:
                return
            killed = True
        terminate_process(proc, grace_seconds=grace, tree=True)

    def _write_stdin() -> None:
        if proc.stdin is None:
            return
        try:
            if stdin_bytes:
                proc.stdin.write(stdin_bytes)
                proc.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def _read_stdout() -> None:
        if proc.stdout is None:
            return
        read_fn = getattr(proc.stdout, "read1", proc.stdout.read)
        total = 0
        try:
            while True:
                chunk = read_fn(_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_output_bytes:
                    stdout_overflow.set()
                    _kill_tree(min(terminate_grace_seconds, 1.0))
                    break
                stdout_chunks.append(chunk)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stdout.close()
            except OSError:
                pass

    def _read_stderr() -> None:
        if proc.stderr is None:
            return
        read_fn = getattr(proc.stderr, "read1", proc.stderr.read)
        kept = 0
        try:
            while True:
                chunk = read_fn(_CHUNK_BYTES)
                if not chunk:
                    break
                if kept < stderr_max_bytes:
                    remaining = stderr_max_bytes - kept
                    piece = chunk[:remaining]
                    stderr_chunks.append(piece)
                    kept += len(piece)
        except (OSError, ValueError):
            pass
        finally:
            try:
                proc.stderr.close()
            except OSError:
                pass

    t_in = threading.Thread(target=_write_stdin, daemon=True)
    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_in.start()
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + float(timeout_seconds)
    timed_out = False
    interrupted = False
    pipes_lingered = False

    try:
        while proc.poll() is None:
            if stdout_overflow.is_set():
                break
            if stop_event is not None and stop_event.is_set():
                interrupted = True
                _kill_tree(min(terminate_grace_seconds, 1.0))
                break
            if time.monotonic() >= deadline:
                timed_out = True
                _kill_tree(terminate_grace_seconds)
                break
            time.sleep(min(_WAIT_TICK_SECONDS, max(0.0, deadline - time.monotonic())))
    finally:
        if proc.poll() is None:
            _kill_tree(min(terminate_grace_seconds, 1.0))
        t_in.join(timeout=1.0)
        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)
        if t_out.is_alive() or t_err.is_alive():
            pipes_lingered = True
            _kill_tree(min(terminate_grace_seconds, 1.0))
            if t_out.is_alive():
                t_out.join(timeout=1.0)
            if t_err.is_alive():
                t_err.join(timeout=1.0)

    stderr_text = redact_string(
        b"".join(list(stderr_chunks)).decode("utf-8", errors="replace")
    ).strip()

    return SubprocessRunResult(
        returncode=proc.returncode,
        stdout=b"".join(list(stdout_chunks)),
        stderr_redacted=stderr_text,
        timed_out=timed_out,
        interrupted=interrupted,
        stdout_overflow=stdout_overflow.is_set(),
        pipes_lingered=pipes_lingered,
    )
