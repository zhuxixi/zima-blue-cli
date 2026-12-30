"""Pure manifest parsing, validation, path safety, and Git URL checks for Zima plugins (#368).

Zero network or subprocess side effects live in this module so every validation
and security invariant can be unit-tested deterministically across Python 3.10+.
"""

from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Optional
from urllib.parse import urlsplit

from zima.utils import validate_code

MANIFEST_FILENAME: str = "zima-plugin.yaml"
PLUGIN_API_VERSION: str = "zima.io/v1"
PLUGIN_KIND_HEADER: str = "Plugin"

VALID_PLUGIN_KINDS: frozenset[str] = frozenset({"pull-source", "push-source", "action-provider"})
INSTALLABLE_PLUGIN_KINDS: frozenset[str] = frozenset({"pull-source", "push-source"})
VALID_PLUGIN_RUNTIMES: frozenset[str] = frozenset({"cli", "python"})

# Built-in source names and root webhook path that installed plugins may never shadow.
RESERVED_PLUGIN_CODES: frozenset[str] = frozenset(
    {"github", "generic-webhook", "file-jsonl", "webhook"}
)

# Arbitrary install-time shell hooks are strictly forbidden in v1 (fail-closed).
FORBIDDEN_MANIFEST_KEYS: frozenset[str] = frozenset(
    {
        "postInstall",
        "preInstall",
        "installScript",
        "installScripts",
        "hooks",
        "post_install",
        "pre_install",
        "install_script",
        "install_scripts",
    }
)

FORBIDDEN_ENV_EXACT: frozenset[str] = frozenset({"ZIMA_WEBHOOK_SECRET"})
FORBIDDEN_ENV_PREFIXES: tuple[str, ...] = (
    "ZIMA_THREAD_",
    "ZIMA_MANDATE_",
    "ZIMA_TICKET_",
    "ZIMA_POLL_",
    "ZIMA_PUSH_",
)

DEFAULT_PULL_TIMEOUT_SECONDS: float = 30.0
MIN_PULL_TIMEOUT_SECONDS: float = 0.1
MAX_PULL_TIMEOUT_SECONDS: float = 3_600.0
DEFAULT_PULL_MAX_OUTPUT_BYTES: int = 4_194_304  # 4 MiB
MIN_OUTPUT_BYTES: int = 1_024
MAX_PULL_OUTPUT_BYTES: int = 33_554_432  # 32 MiB

DEFAULT_PUSH_TIMEOUT_SECONDS: float = 10.0
MIN_PUSH_TIMEOUT_SECONDS: float = 0.1
MAX_PUSH_TIMEOUT_SECONDS: float = 30.0
DEFAULT_PUSH_MAX_OUTPUT_BYTES: int = 1_048_576  # 1 MiB
MAX_PUSH_OUTPUT_BYTES: int = 4_194_304  # 4 MiB

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}\Z")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,63}\Z")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_SCP_GIT_URL_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:[^\s]+\Z")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_URL_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s@'\"<>]+)@")
_ALLOWED_GIT_SCHEMES: frozenset[str] = frozenset({"http", "https", "ssh", "git", "file"})


def _is_valid_number(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _is_valid_int(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, int)


def validate_plugin_name(name: Any) -> tuple[bool, str]:
    """Validate a plugin code or install alias against Zima's code and reserved-name rules."""
    if not isinstance(name, str) or not name:
        return False, "Plugin name is required"
    if not name[0].islower() or not name[0].isalpha():
        return (
            False,
            f"Plugin name '{name}' must start with a lowercase letter (a-z)",
        )
    if not validate_code(name):
        return (
            False,
            f"Plugin name '{name}' must use lowercase letters, digits, and hyphens only "
            "(max 64 chars, cannot start or end with a hyphen)",
        )
    if name in RESERVED_PLUGIN_CODES:
        return (
            False,
            f"Plugin name '{name}' is reserved for a built-in Zima source and cannot be overridden",
        )
    return True, ""


def is_forbidden_plugin_env(var_name: str) -> bool:
    """Return True if ``var_name`` is a gateway/context secret forbidden from plugin manifests."""
    upper = var_name.upper()
    if upper in FORBIDDEN_ENV_EXACT:
        return True
    return any(upper.startswith(prefix) for prefix in FORBIDDEN_ENV_PREFIXES)


def validate_git_source_url(source: Any) -> tuple[bool, str]:
    """Validate a Git URL or local repository path fail-closed.

    Security invariants:
    - Rejects leading ``-`` to block git flag injection (e.g. ``--upload-pack=...``).
    - Rejects git ``ext::`` remote helpers and unknown schemes.
    - Rejects any HTTP(S) ``userinfo`` (``user:pass@`` or ``token@``) so credentials
      are never stored in ``installed.json`` or leaked via process arguments.
    - Allows SSH ``git@host:org/repo.git`` and ``ssh://git@host/...`` (no password),
      ``git://``, ``file://``, and local filesystem paths.
    """
    if not isinstance(source, str) or not source.strip():
        return False, "Plugin source URL or path is required"
    cleaned = source.strip()
    if cleaned != source:
        return False, "Plugin source URL or path must not have leading or trailing whitespace"
    if _CONTROL_CHARS_RE.search(cleaned):
        return False, "Plugin source URL or path contains control characters"
    if cleaned.startswith("-"):
        return False, "Plugin source URL or path cannot start with '-'"
    if cleaned.lower().startswith("ext::"):
        return False, "Git 'ext::' remote helper URLs are forbidden"

    if "://" in cleaned:
        if any(ch.isspace() for ch in cleaned):
            return False, "Plugin source URL must not contain whitespace"
        try:
            parsed = urlsplit(cleaned)
            _ = parsed.port
        except ValueError as exc:
            return False, f"Malformed Git URL: {exc}"
        scheme = (parsed.scheme or "").lower()
        if scheme not in _ALLOWED_GIT_SCHEMES:
            return (
                False,
                f"Unsupported Git URL scheme '{scheme}'; allowed: "
                f"{', '.join(sorted(_ALLOWED_GIT_SCHEMES))}, SSH SCP syntax, or local path",
            )
        if scheme in {"http", "https"}:
            if parsed.username is not None or parsed.password is not None:
                return (
                    False,
                    "Embedded credentials in HTTP(S) URLs are forbidden; configure a git "
                    "credential helper or use SSH authentication instead",
                )
            if not parsed.hostname:
                return False, "HTTP(S) Git URL must include a hostname"
            if not parsed.path or parsed.path == "/":
                return False, "HTTP(S) Git URL must include a repository path"
            return True, ""
        if scheme == "ssh":
            if parsed.password is not None:
                return (
                    False,
                    "Embedded passwords in SSH URLs are forbidden; use SSH keys instead",
                )
            if parsed.username is not None and parsed.username.startswith("-"):
                return False, "SSH username cannot start with '-'"
            if not parsed.hostname:
                return False, "SSH Git URL must include a hostname"
            if parsed.hostname.startswith("-"):
                return False, "SSH hostname cannot start with '-'"
            if not parsed.path or parsed.path == "/":
                return False, "SSH Git URL must include a repository path"
            return True, ""
        if scheme == "git":
            if parsed.username is not None or parsed.password is not None:
                return False, "Embedded credentials in git:// URLs are forbidden"
            if not parsed.hostname or not parsed.path or parsed.path == "/":
                return False, "git:// URL must include both hostname and repository path"
            if parsed.hostname.startswith("-"):
                return False, "git:// hostname cannot start with '-'"
            return True, ""
        # file:// local URI
        if parsed.username is not None or parsed.password is not None:
            return False, "Embedded credentials in file:// URLs are forbidden"
        if not parsed.path:
            return False, "file:// Git URL must include a local path"
        return True, ""

    # SCP-style SSH URL: git@gitlab.corp.internal:group/repo.git
    if _SCP_GIT_URL_RE.match(cleaned):
        user_host, repo_path = cleaned.split(":", 1)
        if ":" in user_host:
            return False, "Embedded passwords in SSH URLs are forbidden"
        ssh_user, ssh_host = user_host.split("@", 1)
        if ssh_user.startswith("-") or ssh_host.startswith("-"):
            return False, "SSH username and hostname cannot start with '-'"
        if not repo_path or repo_path.startswith("-"):
            return False, "Invalid SSH repository path"
        return True, ""

    # Reject non-Windows-drive `user:pass@host:...` or `scheme:...` forms.
    if not _WINDOWS_DRIVE_RE.match(cleaned) and ":" in cleaned:
        prefix = cleaned.split(":", 1)[0]
        if "@" in prefix:
            return (
                False,
                "Embedded credentials in SSH URLs are forbidden; use SSH keys instead",
            )
        if "/" not in prefix and "\\" not in prefix:
            return False, f"Unsupported or malformed plugin source '{redact_git_url(cleaned)}'"

    # Local filesystem path
    return True, ""


def redact_git_url(url: str) -> str:
    """Redact any ``scheme://userinfo@`` credentials inside a URL or arbitrary error text."""
    if not isinstance(url, str):
        return ""
    return _URL_USERINFO_RE.sub(r"\1[REDACTED]@", url)


def _is_path_within(candidate: Path, root: Path) -> bool:
    try:
        candidate.relative_to(root)
        return True
    except ValueError:
        return False


def resolve_safe_relative_path(
    repo_root: Path,
    rel_path: str,
    *,
    forbid_venv: bool = True,
) -> Path:
    """Resolve ``rel_path`` strictly inside ``repo_root``, rejecting traversal and escapes.

    Raises:
        ValueError: If ``rel_path`` is absolute, traverses outside ``repo_root``,
            references ``.git``/``.venv`` (when ``forbid_venv=True``), or resolves
            via symlink outside ``repo_root``.
    """
    if not isinstance(rel_path, str) or not rel_path.strip():
        raise ValueError("Path must be a non-empty relative path string")
    if _CONTROL_CHARS_RE.search(rel_path):
        raise ValueError(f"Path '{rel_path}' contains control characters")
    if rel_path.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(rel_path):
        raise ValueError(f"Absolute paths are forbidden in plugin manifests: '{rel_path}'")

    normalized = rel_path.replace("\\", "/")
    parts = [p for p in normalized.split("/") if p not in ("", ".")]
    if not parts:
        raise ValueError(f"Path '{rel_path}' must point to a file inside the plugin repository")
    for part in parts:
        if part == "..":
            raise ValueError(f"Parent traversal ('..') is forbidden in plugin path: '{rel_path}'")
        if part == ".git":
            raise ValueError(f"Referencing '.git' is forbidden in plugin path: '{rel_path}'")
        if forbid_venv and part == ".venv":
            raise ValueError(f"Referencing '.venv' is forbidden in plugin path: '{rel_path}'")

    root_resolved = Path(repo_root).resolve()
    joined = root_resolved.joinpath(*parts)
    if joined.is_absolute():
        resolved = joined.resolve(strict=False)
    else:
        resolved = (root_resolved / joined).resolve(strict=False)

    if resolved == root_resolved or not _is_path_within(resolved, root_resolved):
        raise ValueError(f"Path '{rel_path}' escapes plugin repository root")

    # Also inspect resolved path components so internal symlinks cannot target .git/.venv.
    resolved_rel_parts = resolved.relative_to(root_resolved).parts
    for part in resolved_rel_parts:
        if part == ".git":
            raise ValueError(f"Resolved path '{rel_path}' cannot target '.git'")
        if forbid_venv and part == ".venv":
            raise ValueError(f"Resolved path '{rel_path}' cannot target '.venv'")
    return resolved


def scan_escaping_symlinks(
    repo_root: Path,
    *,
    skip_dirs: frozenset[str] = frozenset({".git"}),
) -> list[str]:
    """Recursively detect symlinks in ``repo_root`` resolving outside ``repo_root``.

    Args:
        repo_root: Root directory of the plugin repository.
        skip_dirs: Top-level non-symlink directory names to skip (e.g. ``{".git"}``
            during pre-install staging scan, or ``{".git", ".venv"}`` during
            post-install validation).

    Returns:
        Sorted list of human-readable violation strings (empty when safe).
    """
    root_resolved = Path(repo_root).resolve()
    violations: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root_resolved, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dirname in sorted(dirnames):
            cand = current_dir / dirname
            if cand.is_symlink():
                target = cand.resolve(strict=False)
                if not _is_path_within(target, root_resolved):
                    rel = cand.relative_to(root_resolved).as_posix()
                    violations.append(f"Symlink directory '{rel}' escapes plugin repository root")
                # Never recurse into symlinked directories regardless of target.
                continue
            if current_dir == root_resolved and dirname in skip_dirs:
                continue
            kept_dirs.append(dirname)
        dirnames[:] = kept_dirs

        for filename in sorted(filenames):
            cand = current_dir / filename
            if cand.is_symlink():
                target = cand.resolve(strict=False)
                if not _is_path_within(target, root_resolved):
                    rel = cand.relative_to(root_resolved).as_posix()
                    violations.append(f"Symlink '{rel}' escapes plugin repository root")

    return violations


def _strip_toml_comment(line: str) -> str:
    """Strip unquoted ``# ...`` comments from a single TOML line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double and ch == "\\":
            escaped = True
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "'" and not in_double:
            in_single = not in_single
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def pyproject_has_dependencies(toml_text: str) -> bool:
    """Return True iff ``pyproject.toml`` declares non-empty ``[project].dependencies``.

    Uses stdlib ``tomllib`` on Python 3.11+ and a strict section-scoped fallback
    parser on Python 3.10 so zero third-party TOML dependencies are required.
    """
    if not isinstance(toml_text, str) or not toml_text.strip():
        return False
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        tomllib = None  # type: ignore[assignment]

    if tomllib is not None:
        try:
            data = tomllib.loads(toml_text)
        except Exception:  # noqa: BLE001
            return False
        project = data.get("project")
        if not isinstance(project, dict):
            return False
        deps = project.get("dependencies")
        return isinstance(deps, list) and any(isinstance(d, str) and d.strip() for d in deps)

    # Python 3.10 fallback: locate [project] section and parse dependencies = [...]
    in_project = False
    collecting = False
    buf: list[str] = []
    bracket_depth = 0

    for raw_line in toml_text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if not collecting and line.startswith("[") and line.endswith("]"):
            header = line[1:-1].strip()
            in_project = header == "project"
            continue
        if not in_project:
            continue
        if not collecting:
            match = re.match(r"^dependencies\s*=\s*(.*)$", line)
            if not match:
                continue
            rest = match.group(1).strip()
            if not rest.startswith("["):
                continue
            collecting = True
            buf.append(rest)
            bracket_depth += rest.count("[") - rest.count("]")
            if bracket_depth <= 0:
                break
        else:
            buf.append(line)
            bracket_depth += line.count("[") - line.count("]")
            if bracket_depth <= 0:
                break

    if not buf:
        return False
    array_text = " ".join(buf)
    inner_match = re.search(r"\[(.*)\]", array_text, re.DOTALL)
    if not inner_match:
        return False
    inner = inner_match.group(1).strip()
    if not inner:
        return False
    return bool(re.search(r"""(['"])[^'"]+\1""", inner))


@dataclass(frozen=True)
class PluginManifest:
    """Declarative Zima plugin repository manifest (``zima-plugin.yaml``)."""

    api_version: str
    header_kind: str
    code: str
    name: str
    version: str
    description: str
    kind: str
    runtime: str
    entrypoint: str = ""
    command: tuple[str, ...] = ()
    requirements_file: str = ""
    timeout_seconds: Optional[float] = None
    max_output_bytes: Optional[int] = None
    required_env: tuple[str, ...] = ()
    optional_env: tuple[str, ...] = ()
    default_config: dict[str, Any] = field(default_factory=dict)
    sample_configs: dict[str, str] = field(default_factory=dict)
    forbidden_keys_found: tuple[str, ...] = ()
    raw_errors: tuple[str, ...] = ()

    @property
    def effective_timeout_seconds(self) -> float:
        if self.timeout_seconds is not None:
            return float(self.timeout_seconds)
        if self.kind == "push-source":
            return DEFAULT_PUSH_TIMEOUT_SECONDS
        return DEFAULT_PULL_TIMEOUT_SECONDS

    @property
    def effective_max_output_bytes(self) -> int:
        if self.max_output_bytes is not None:
            return int(self.max_output_bytes)
        if self.kind == "push-source":
            return DEFAULT_PUSH_MAX_OUTPUT_BYTES
        return DEFAULT_PULL_MAX_OUTPUT_BYTES

    def to_dict(self) -> dict[str, Any]:
        spec: dict[str, Any] = {
            "kind": self.kind,
            "runtime": self.runtime,
        }
        if self.entrypoint:
            spec["entrypoint"] = self.entrypoint
        if self.command:
            spec["command"] = list(self.command)
        if self.requirements_file:
            spec["requirementsFile"] = self.requirements_file
        if self.timeout_seconds is not None:
            spec["timeoutSeconds"] = self.timeout_seconds
        if self.max_output_bytes is not None:
            spec["maxOutputBytes"] = self.max_output_bytes
        if self.required_env:
            spec["requiredEnv"] = list(self.required_env)
        if self.optional_env:
            spec["optionalEnv"] = list(self.optional_env)
        if self.default_config:
            spec["defaultConfig"] = dict(self.default_config)
        if self.sample_configs:
            spec["sampleConfigs"] = dict(self.sample_configs)
        return {
            "apiVersion": self.api_version,
            "kind": self.header_kind,
            "metadata": {
                "code": self.code,
                "name": self.name,
                "version": self.version,
                "description": self.description,
            },
            "spec": spec,
        }


def parse_plugin_manifest(raw: Any) -> PluginManifest:
    """Parse a raw YAML mapping into a :class:`PluginManifest` without raising on field errors."""
    raw_errors: list[str] = []
    if not isinstance(raw, Mapping):
        return PluginManifest(
            api_version="",
            header_kind="",
            code="",
            name="",
            version="",
            description="",
            kind="",
            runtime="",
            raw_errors=(f"Manifest root must be a YAML mapping (got {type(raw).__name__})",),
        )

    forbidden: list[str] = []
    for key in raw:
        if str(key) in FORBIDDEN_MANIFEST_KEYS:
            forbidden.append(str(key))

    metadata = raw.get("metadata")
    if metadata is None:
        metadata = {}
    elif not isinstance(metadata, Mapping):
        raw_errors.append(f"metadata must be a mapping (got {type(metadata).__name__})")
        metadata = {}

    spec = raw.get("spec")
    if spec is None:
        spec = {}
    elif not isinstance(spec, Mapping):
        raw_errors.append(f"spec must be a mapping (got {type(spec).__name__})")
        spec = {}
    else:
        for key in spec:
            if str(key) in FORBIDDEN_MANIFEST_KEYS:
                forbidden.append(f"spec.{key}")

    def _str_field(mapping: Mapping[str, Any], key: str, default: str = "") -> str:
        val = mapping.get(key, default)
        if val is None:
            return default
        if not isinstance(val, str):
            raw_errors.append(f"{key} must be a string (got {type(val).__name__})")
            return default
        return val

    api_version = _str_field(raw, "apiVersion")
    header_kind = _str_field(raw, "kind")
    code = _str_field(metadata, "code")
    name = _str_field(metadata, "name")
    version = _str_field(metadata, "version")
    description = _str_field(metadata, "description")

    spec_kind = _str_field(spec, "kind").strip().lower()
    runtime = _str_field(spec, "runtime").strip().lower()
    entrypoint = _str_field(spec, "entrypoint")
    requirements_file = _str_field(spec, "requirementsFile") or _str_field(
        spec, "requirements_file"
    )

    command_raw = spec.get("command")
    command: tuple[str, ...] = ()
    if command_raw is not None:
        if not isinstance(command_raw, list):
            raw_errors.append("spec.command must be a list of strings")
        else:
            parsed_cmd: list[str] = []
            for idx, item in enumerate(command_raw):
                if not isinstance(item, str):
                    raw_errors.append(f"spec.command[{idx}] must be a string")
                else:
                    parsed_cmd.append(item)
            command = tuple(parsed_cmd)

    def _env_list(camel_key: str, snake_key: str) -> tuple[str, ...]:
        raw_val = spec.get(camel_key)
        if raw_val is None:
            raw_val = spec.get(snake_key)
        if raw_val is None:
            return ()
        if not isinstance(raw_val, list):
            raw_errors.append(f"spec.{camel_key} must be a list of environment variable names")
            return ()
        items: list[str] = []
        for idx, item in enumerate(raw_val):
            if not isinstance(item, str):
                raw_errors.append(f"spec.{camel_key}[{idx}] must be a string")
            else:
                items.append(item)
        return tuple(items)

    required_env = _env_list("requiredEnv", "required_env")
    optional_env = _env_list("optionalEnv", "optional_env")

    timeout_raw = spec.get("timeoutSeconds", spec.get("timeout_seconds"))
    timeout_seconds: Optional[float] = None
    if timeout_raw is not None:
        if _is_valid_number(timeout_raw):
            timeout_seconds = float(timeout_raw)
        else:
            raw_errors.append("spec.timeoutSeconds must be a finite number")

    max_bytes_raw = spec.get("maxOutputBytes", spec.get("max_output_bytes"))
    max_output_bytes: Optional[int] = None
    if max_bytes_raw is not None:
        if _is_valid_int(max_bytes_raw):
            max_output_bytes = int(max_bytes_raw)
        else:
            raw_errors.append("spec.maxOutputBytes must be an integer")

    default_cfg_raw = spec.get("defaultConfig", spec.get("default_config"))
    default_config: dict[str, Any] = {}
    if default_cfg_raw is not None:
        if isinstance(default_cfg_raw, Mapping):
            default_config = dict(default_cfg_raw)
        else:
            raw_errors.append("spec.defaultConfig must be a mapping")

    sample_raw = spec.get("sampleConfigs", spec.get("sample_configs"))
    sample_configs: dict[str, str] = {}
    if sample_raw is not None:
        if not isinstance(sample_raw, Mapping):
            raw_errors.append("spec.sampleConfigs must be a mapping of name -> relative path")
        else:
            for k, v in sample_raw.items():
                if not isinstance(k, str) or not isinstance(v, str):
                    raw_errors.append("spec.sampleConfigs keys and values must be strings")
                else:
                    sample_configs[k] = v

    return PluginManifest(
        api_version=api_version,
        header_kind=header_kind,
        code=code,
        name=name,
        version=version,
        description=description,
        kind=spec_kind,
        runtime=runtime,
        entrypoint=entrypoint,
        command=command,
        requirements_file=requirements_file,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        required_env=required_env,
        optional_env=optional_env,
        default_config=default_config,
        sample_configs=sample_configs,
        forbidden_keys_found=tuple(sorted(set(forbidden))),
        raw_errors=tuple(raw_errors),
    )


def _looks_like_relative_path(arg: str) -> bool:
    return (
        arg.startswith(".") or "/" in arg or "\\" in arg or _WINDOWS_DRIVE_RE.match(arg) is not None
    )


def validate_plugin_manifest(
    manifest: PluginManifest,
    *,
    repo_root: Optional[Path] = None,
    require_installable: bool = False,
) -> list[str]:
    """Validate a :class:`PluginManifest` fail-closed, optionally checking files in ``repo_root``."""
    errors: list[str] = list(manifest.raw_errors)

    if manifest.forbidden_keys_found:
        errors.append(
            "Arbitrary install-time hooks are forbidden in v1: "
            + ", ".join(manifest.forbidden_keys_found)
        )

    if manifest.api_version != PLUGIN_API_VERSION:
        errors.append(f"apiVersion must be '{PLUGIN_API_VERSION}' (got '{manifest.api_version}')")
    if manifest.header_kind != PLUGIN_KIND_HEADER:
        errors.append(f"kind must be '{PLUGIN_KIND_HEADER}' (got '{manifest.header_kind}')")

    ok_code, code_err = validate_plugin_name(manifest.code)
    if not ok_code:
        errors.append(f"metadata.code: {code_err}")

    if not manifest.name.strip():
        errors.append("metadata.name is required")
    elif _CONTROL_CHARS_RE.search(manifest.name):
        errors.append("metadata.name must not contain control characters")

    if not manifest.version.strip():
        errors.append("metadata.version is required")
    elif not _VERSION_RE.match(manifest.version.strip()):
        errors.append(f"metadata.version '{manifest.version}' has invalid format")

    if manifest.kind not in VALID_PLUGIN_KINDS:
        errors.append(
            f"spec.kind must be one of {sorted(VALID_PLUGIN_KINDS)} (got '{manifest.kind}')"
        )
    elif require_installable and manifest.kind not in INSTALLABLE_PLUGIN_KINDS:
        errors.append(
            f"Plugin kind '{manifest.kind}' is reserved for a future release and cannot be "
            "installed yet"
        )

    if manifest.runtime not in VALID_PLUGIN_RUNTIMES:
        errors.append(
            f"spec.runtime must be one of {sorted(VALID_PLUGIN_RUNTIMES)} "
            f"(got '{manifest.runtime}')"
        )
    elif manifest.runtime == "python":
        if not manifest.entrypoint.strip():
            errors.append("spec.entrypoint is required when spec.runtime is 'python'")
        if manifest.command:
            errors.append("spec.command cannot be set when spec.runtime is 'python'")
    elif manifest.runtime == "cli":
        if not manifest.command:
            errors.append("spec.command must be a non-empty list when spec.runtime is 'cli'")
        else:
            exe = manifest.command[0]
            if not exe.strip():
                errors.append("spec.command[0] (executable) cannot be empty")
            elif _CONTROL_CHARS_RE.search(exe):
                errors.append("spec.command[0] contains invalid control characters")
            elif exe.startswith(("/", "\\")) or _WINDOWS_DRIVE_RE.match(exe):
                errors.append(
                    "spec.command[0] must be a bare executable name or a repo-relative path "
                    f"(absolute paths are forbidden: '{exe}')"
                )
            for idx, arg in enumerate(manifest.command[1:], start=1):
                if "\x00" in arg:
                    errors.append(f"spec.command[{idx}] contains NUL byte")
        if manifest.entrypoint.strip():
            errors.append("spec.entrypoint cannot be set when spec.runtime is 'cli'")

    # Timeout and byte caps vary by push vs pull
    if manifest.timeout_seconds is not None:
        if manifest.kind == "push-source":
            min_t, max_t = MIN_PUSH_TIMEOUT_SECONDS, MAX_PUSH_TIMEOUT_SECONDS
        else:
            min_t, max_t = MIN_PULL_TIMEOUT_SECONDS, MAX_PULL_TIMEOUT_SECONDS
        if not (min_t <= manifest.timeout_seconds <= max_t):
            errors.append(f"spec.timeoutSeconds must be between {min_t} and {max_t}")

    if manifest.max_output_bytes is not None:
        max_b = MAX_PUSH_OUTPUT_BYTES if manifest.kind == "push-source" else MAX_PULL_OUTPUT_BYTES
        if not (MIN_OUTPUT_BYTES <= manifest.max_output_bytes <= max_b):
            errors.append(f"spec.maxOutputBytes must be between {MIN_OUTPUT_BYTES} and {max_b}")

    # Validate env var names and block gateway/context secrets
    for field_name, env_tuple in (
        ("spec.requiredEnv", manifest.required_env),
        ("spec.optionalEnv", manifest.optional_env),
    ):
        for var_name in env_tuple:
            if not _ENV_NAME_RE.match(var_name):
                errors.append(f"{field_name}: invalid environment variable name '{var_name}'")
            elif is_forbidden_plugin_env(var_name):
                errors.append(
                    f"{field_name}: environment variable '{var_name}' is reserved/forbidden "
                    "for plugin access"
                )

    overlap = set(manifest.required_env) & set(manifest.optional_env)
    if overlap:
        errors.append(
            "Environment variables cannot appear in both requiredEnv and optionalEnv: "
            + ", ".join(sorted(overlap))
        )

    if manifest.default_config:
        import json as _json

        try:
            _json.dumps(manifest.default_config, allow_nan=False)
        except (TypeError, ValueError) as exc:
            errors.append(f"spec.defaultConfig must be JSON-serializable: {exc}")

    # Validate relative path safety even without repo_root using a synthetic anchor
    anchor = Path(repo_root).resolve() if repo_root is not None else Path.cwd().resolve()

    if manifest.entrypoint.strip():
        try:
            resolved_ep = resolve_safe_relative_path(anchor, manifest.entrypoint, forbid_venv=True)
            if repo_root is not None and not resolved_ep.is_file():
                errors.append(f"spec.entrypoint file not found: '{manifest.entrypoint}'")
        except ValueError as exc:
            errors.append(f"spec.entrypoint: {exc}")

    if manifest.runtime == "cli" and manifest.command:
        exe = manifest.command[0]
        if exe.strip() and _looks_like_relative_path(exe):
            try:
                resolved_exe = resolve_safe_relative_path(anchor, exe, forbid_venv=True)
                if repo_root is not None and not resolved_exe.is_file():
                    errors.append(f"spec.command[0] file not found: '{exe}'")
            except ValueError as exc:
                errors.append(f"spec.command[0]: {exc}")

    if manifest.requirements_file.strip():
        try:
            resolved_req = resolve_safe_relative_path(
                anchor, manifest.requirements_file, forbid_venv=True
            )
            if repo_root is not None and not resolved_req.is_file():
                errors.append(
                    f"spec.requirementsFile file not found: '{manifest.requirements_file}'"
                )
        except ValueError as exc:
            errors.append(f"spec.requirementsFile: {exc}")

    for cfg_key, cfg_rel in sorted(manifest.sample_configs.items()):
        try:
            resolved_sample = resolve_safe_relative_path(anchor, cfg_rel, forbid_venv=True)
            if repo_root is not None and not resolved_sample.is_file():
                errors.append(f"spec.sampleConfigs.{cfg_key} file not found: '{cfg_rel}'")
        except ValueError as exc:
            errors.append(f"spec.sampleConfigs.{cfg_key}: {exc}")

    return errors
