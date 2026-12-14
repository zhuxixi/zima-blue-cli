"""Stdin-to-argv wrapper for Antigravity CLI (``agy -p <prompt>``).

Zima's ``PJobExecutor`` delivers rendered prompts via stdin pipe for agents with
``needs_stdin_pipe=True``, whereas ``agy -p/--print`` accepts the prompt only as
a flag value argument (it does not read stdin).  This module bridges the two
without modifying ``PJobExecutor``:

1. Reads UTF-8 prompt text from stdin.
2. Validates non-empty content and enforces a safe single-argv byte limit
   (Linux ``MAX_ARG_STRLEN`` is 128 KiB; Windows CreateProcess limit is 32 KiB).
3. Rejects duplicate prompt flags (``-p`` / ``--print`` / ``--prompt``) in
   passthrough arguments (fail-closed).
4. Invokes ``agy`` via ``os.execvp`` on POSIX (so executor PID tracking and
   ``killpg`` timeouts hit ``agy`` directly) or ``subprocess.run`` on Windows.
"""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import sys
from typing import Callable, Mapping, Optional, Sequence

POSIX_MAX_PROMPT_BYTES = 124 * 1024  # 124 KiB safety margin under Linux 128 KiB MAX_ARG_STRLEN
WINDOWS_MAX_PROMPT_BYTES = 28 * 1024  # 28 KiB safety margin under Windows 32 KiB CreateProcess cap
_WINDOWS_ERROR_FILENAME_EXCED_RANGE = 206  # CreateProcessW >32,767-char command-line limit
_PROMPT_FLAG_NAMES = ("-p", "--print", "--prompt")
_PROMPT_FLAG_PREFIXES = ("-p=", "--print=", "--prompt=")


def default_max_prompt_bytes(
    platform_name: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
) -> int:
    """Return the maximum permitted UTF-8 prompt byte length for argv delivery.

    Checks ``ZIMA_AGY_MAX_PROMPT_BYTES`` first; otherwise picks a platform-safe
    default under the OS single-argument / command-line limit.
    """
    env_map = os.environ if env is None else env
    raw_override = env_map.get("ZIMA_AGY_MAX_PROMPT_BYTES")
    if raw_override is not None and raw_override.strip() != "":
        try:
            parsed = int(raw_override.strip())
        except ValueError as exc:
            raise ValueError(
                f"agy_wrapper: invalid ZIMA_AGY_MAX_PROMPT_BYTES={raw_override!r}; "
                "must be a positive integer"
            ) from exc
        if parsed <= 0:
            raise ValueError(
                f"agy_wrapper: invalid ZIMA_AGY_MAX_PROMPT_BYTES={raw_override!r}; "
                "must be a positive integer"
            )
        return parsed

    resolved_platform = os.name if platform_name is None else platform_name
    return WINDOWS_MAX_PROMPT_BYTES if resolved_platform == "nt" else POSIX_MAX_PROMPT_BYTES


def validate_prompt_payload(prompt: str, max_bytes: int) -> str:
    """Validate that prompt is non-empty and fits within ``max_bytes`` UTF-8 bytes."""
    if max_bytes <= 0:
        raise ValueError(f"agy_wrapper: max_bytes must be positive, got {max_bytes}")

    if not prompt or not prompt.strip():
        raise ValueError("agy_wrapper: empty prompt on stdin")

    if "\x00" in prompt:
        raise ValueError("agy_wrapper: prompt contains embedded NUL byte")

    byte_len = len(prompt.encode("utf-8"))
    if byte_len > max_bytes:
        raise ValueError(
            f"agy_wrapper: prompt size ({byte_len} bytes) exceeds safe argv limit "
            f"({max_bytes} bytes); reduce prompt size or set ZIMA_AGY_MAX_PROMPT_BYTES"
        )
    return prompt


def build_agy_argv(
    agy_bin: str,
    prompt: str,
    passthrough_args: Sequence[str],
) -> list[str]:
    """Assemble the final ``agy`` argv with passthrough flags placed before ``-p <prompt>``."""
    for arg in passthrough_args:
        if arg in _PROMPT_FLAG_NAMES or arg.startswith(_PROMPT_FLAG_PREFIXES):
            raise ValueError(
                f"agy_wrapper: duplicate prompt flag {arg!r} in passthrough arguments; "
                "prompt is supplied via stdin"
            )
    return [agy_bin, *passthrough_args, "-p", prompt]


def resolve_agy_binary(
    env: Optional[Mapping[str, str]] = None,
    which_fn: Callable[[str], Optional[str]] = shutil.which,
) -> str:
    """Locate the ``agy`` executable (overridable via ``ZIMA_AGY_BIN``)."""
    env_map = os.environ if env is None else env
    candidate = (env_map.get("ZIMA_AGY_BIN") or "").strip() or "agy"
    resolved = which_fn(candidate)
    if not resolved:
        raise FileNotFoundError(
            f"agy_wrapper: executable {candidate!r} not found in PATH "
            "(install agy or set ZIMA_AGY_BIN)"
        )
    return resolved


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entry point: read stdin prompt, validate, and invoke ``agy -p``."""
    passthrough_args = list(sys.argv[1:] if argv is None else argv)

    try:
        raw_bytes = sys.stdin.buffer.read()
        prompt = raw_bytes.decode("utf-8")
        max_bytes = default_max_prompt_bytes()
        validated_prompt = validate_prompt_payload(prompt, max_bytes)
        agy_bin = resolve_agy_binary()
        cmd = build_agy_argv(agy_bin, validated_prompt, passthrough_args)
    except UnicodeDecodeError as exc:
        print(f"agy_wrapper: stdin is not valid UTF-8: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 127

    if os.name == "nt":
        try:
            completed = subprocess.run(cmd, check=False)
            return completed.returncode
        except OSError as exc:
            if (
                exc.errno == errno.E2BIG
                or getattr(exc, "winerror", None) == _WINDOWS_ERROR_FILENAME_EXCED_RANGE
            ):
                print(
                    f"agy_wrapper: OS rejected argv as too long (E2BIG/winerror 206): {exc}",
                    file=sys.stderr,
                )
                return 2
            print(f"agy_wrapper: failed to launch {agy_bin!r}: {exc}", file=sys.stderr)
            return 127 if exc.errno == errno.ENOENT else 126

    try:
        os.execvp(agy_bin, cmd)
    except OSError as exc:
        if exc.errno == errno.E2BIG:
            print(
                f"agy_wrapper: OS rejected argv as too long (E2BIG): {exc}",
                file=sys.stderr,
            )
            return 2
        print(f"agy_wrapper: failed to exec {agy_bin!r}: {exc}", file=sys.stderr)
        return 127 if exc.errno == errno.ENOENT else 126


if __name__ == "__main__":
    sys.exit(main())
