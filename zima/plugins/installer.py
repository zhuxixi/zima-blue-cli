"""Plugin Git installation, isolated .venv setup, validation, update, and removal (#368)."""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional

import yaml

from zima.events.envelope import now_utc_iso
from zima.plugins.manifest import (
    MANIFEST_FILENAME,
    PluginManifest,
    parse_plugin_manifest,
    pyproject_has_dependencies,
    redact_git_url,
    resolve_safe_relative_path,
    scan_escaping_symlinks,
    validate_git_source_url,
    validate_plugin_manifest,
    validate_plugin_name,
)
from zima.plugins.runner import venv_python_path
from zima.plugins.store import InstalledPluginRecord, PluginStore, PluginStoreError
from zima.projection.projector import redact_string
from zima.utils import get_zima_home

DEFAULT_GIT_TIMEOUT_SECONDS: float = 120.0
DEFAULT_VENV_TIMEOUT_SECONDS: float = 300.0
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_UNSAFE_REF_RE = re.compile(r"[\s~^:?*\[\\]|\.\.|@\{")


class PluginInstallError(Exception):
    """Raised when installing, updating, removing, or validating a plugin fails."""


@dataclass(frozen=True)
class InstallOutcome:
    """Result of installing or updating a plugin."""

    record: InstalledPluginRecord
    plugin_dir: Path
    venv_created: bool
    deps_installed: bool
    previous_commit_sha: Optional[str] = None


@dataclass(frozen=True)
class ValidationReport:
    """Structured result of offline ``zima plugin validate``."""

    target: str
    valid: bool
    manifest: Optional[PluginManifest]
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    missing_env: tuple[str, ...] = ()


@dataclass(frozen=True)
class RemoveOutcome:
    """Result of removing an installed plugin."""

    name: str
    record: InstalledPluginRecord
    referencing_sources: tuple[str, ...] = ()


def validate_git_ref(ref: str) -> tuple[bool, str]:
    """Validate an optional Git ref (tag, branch, or commit SHA) fail-closed."""
    if not isinstance(ref, str) or not ref.strip():
        return False, "Git ref must be a non-empty string"
    if ref != ref.strip():
        return False, "Git ref must not have leading or trailing whitespace"
    if ref.startswith("-"):
        return False, "Git ref cannot start with '-'"
    if _CONTROL_CHARS_RE.search(ref) or _UNSAFE_REF_RE.search(ref):
        return False, f"Git ref '{ref}' contains forbidden characters"
    return True, ""


def build_git_clone_args(source: str, dest: Path) -> list[str]:
    """Build argument-injection-safe ``git clone`` argv (``--`` separates positional args)."""
    return ["git", "clone", "--", source, str(dest)]


def parse_requirements_has_entries(text: str) -> bool:
    """Return True iff a requirements.txt file declares at least one non-comment package entry."""
    if not isinstance(text, str):
        return False
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if line:
            return True
    return False


def remove_tree_readonly_safe(path: Path) -> None:
    """Remove a directory tree even when Windows marks ``.git/objects/*`` files read-only."""
    target = Path(path)
    if not target.exists() and not target.is_symlink():
        return
    if target.is_symlink() or target.is_file():
        target.unlink(missing_ok=True)
        return

    def _clear_readonly(func: Callable[..., Any], p: str, _exc: Any) -> None:
        try:
            if not os.path.islink(p):
                os.chmod(p, stat.S_IRWXU)
            parent = os.path.dirname(p)
            if parent and not os.path.islink(parent):
                os.chmod(parent, stat.S_IRWXU)
        except OSError:
            pass
        func(p)

    # Python 3.12+ deprecated ``onerror`` in favor of ``onexc``.
    if sys.version_info >= (3, 12):
        shutil.rmtree(target, onexc=_clear_readonly)
    else:
        shutil.rmtree(target, onerror=_clear_readonly)


def _scrub_host_zima_secrets(env: dict[str, str]) -> dict[str, str]:
    """Strip gateway-only and nested-context secrets before spawning install subprocesses."""
    env.pop("ZIMA_WEBHOOK_SECRET", None)
    for key in list(env.keys()):
        if key.startswith(("ZIMA_THREAD_", "ZIMA_MANDATE_", "ZIMA_TICKET_")):
            env.pop(key, None)
    return env


def _git_env() -> dict[str, str]:
    env = _scrub_host_zima_secrets(dict(os.environ))
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _run_git(
    args: list[str], *, cwd: Optional[Path] = None, timeout: float = DEFAULT_GIT_TIMEOUT_SECONDS
) -> str:
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd) if cwd is not None else None,
            env=_git_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise PluginInstallError(
            f"Git command timed out after {timeout:g}s: {' '.join(args[:2])}"
        ) from exc
    except OSError as exc:
        raise PluginInstallError(f"Failed to invoke git: {redact_string(str(exc))}") from exc

    if proc.returncode != 0:
        detail = redact_string(redact_git_url((proc.stderr or proc.stdout or "").strip()))
        raise PluginInstallError(
            f"Git command failed (exit {proc.returncode})" + (f": {detail}" if detail else "")
        )
    return (proc.stdout or "").strip()


def _load_manifest_from_dir(repo_dir: Path) -> tuple[Optional[PluginManifest], list[str]]:
    manifest_path = Path(repo_dir) / MANIFEST_FILENAME
    if not manifest_path.is_file():
        return None, [f"Missing required manifest file '{MANIFEST_FILENAME}' in repository root"]
    if manifest_path.is_symlink():
        try:
            resolve_safe_relative_path(repo_dir, MANIFEST_FILENAME, forbid_venv=True)
        except ValueError as exc:
            return None, [f"{MANIFEST_FILENAME}: {exc}"]
    try:
        raw_text = manifest_path.read_text(encoding="utf-8")
        raw_data = yaml.safe_load(raw_text)
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        return None, [f"Failed to parse {MANIFEST_FILENAME}: {redact_string(str(exc))}"]
    if raw_data is None:
        return None, [f"{MANIFEST_FILENAME} is empty"]
    manifest = parse_plugin_manifest(raw_data)
    return manifest, []


def _create_python_venv_and_install_deps(
    plugin_dir: Path,
    manifest: PluginManifest,
    *,
    timeout: float = DEFAULT_VENV_TIMEOUT_SECONDS,
) -> tuple[bool, bool]:
    """Create `<plugin_dir>/.venv` and install declared dependencies if any (zero net when empty)."""
    venv_dir = plugin_dir / ".venv"
    uv_bin = shutil.which("uv")
    env = _scrub_host_zima_secrets(dict(os.environ))

    if uv_bin:
        venv_cmd = [uv_bin, "venv", "--python", sys.executable, str(venv_dir)]
    else:
        venv_cmd = [sys.executable, "-m", "venv", str(venv_dir)]

    try:
        proc = subprocess.run(
            venv_cmd,
            cwd=str(plugin_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PluginInstallError(
            f"Failed to create Python virtual environment: {redact_string(str(exc))}"
        ) from exc

    if proc.returncode != 0:
        detail = redact_string((proc.stderr or proc.stdout or "").strip())
        raise PluginInstallError(
            f"Failed to create Python virtual environment (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )

    venv_py = venv_python_path(venv_dir)
    if not venv_py.is_file():
        raise PluginInstallError(f"Created virtual environment is missing Python binary: {venv_py}")

    # Determine whether external dependencies need installation.
    req_path: Optional[Path] = None
    if manifest.requirements_file.strip():
        req_path = resolve_safe_relative_path(
            plugin_dir, manifest.requirements_file, forbid_venv=True
        )
    elif (plugin_dir / "requirements.txt").is_file():
        req_path = resolve_safe_relative_path(plugin_dir, "requirements.txt", forbid_venv=True)

    install_mode: Optional[str] = None
    if req_path is not None and req_path.is_file():
        try:
            req_text = req_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PluginInstallError(
                f"Failed to read requirements file '{req_path.name}': {redact_string(str(exc))}"
            ) from exc
        if parse_requirements_has_entries(req_text):
            install_mode = "requirements"

    if install_mode is None:
        pyproject_cand = plugin_dir / "pyproject.toml"
        if pyproject_cand.exists():
            try:
                pyproject_path = resolve_safe_relative_path(
                    plugin_dir, "pyproject.toml", forbid_venv=True
                )
                pyproject_text = pyproject_path.read_text(encoding="utf-8")
            except (ValueError, OSError, UnicodeDecodeError) as exc:
                raise PluginInstallError(
                    f"Failed to read pyproject.toml: {redact_string(str(exc))}"
                ) from exc
            if pyproject_has_dependencies(pyproject_text):
                install_mode = "pyproject"

    if install_mode is None:
        return True, False

    if install_mode == "requirements":
        assert req_path is not None
        if uv_bin:
            pip_cmd = [uv_bin, "pip", "install", "--python", str(venv_py), "-r", str(req_path)]
        else:
            pip_cmd = [str(venv_py), "-m", "pip", "install", "-r", str(req_path)]
    else:
        if uv_bin:
            pip_cmd = [uv_bin, "pip", "install", "--python", str(venv_py), str(plugin_dir)]
        else:
            pip_cmd = [str(venv_py), "-m", "pip", "install", str(plugin_dir)]

    try:
        proc = subprocess.run(
            pip_cmd,
            cwd=str(plugin_dir),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise PluginInstallError(
            f"Failed to install plugin dependencies: {redact_string(str(exc))}"
        ) from exc

    if proc.returncode != 0:
        detail = redact_string((proc.stderr or proc.stdout or "").strip())
        raise PluginInstallError(
            f"Failed to install plugin dependencies (exit {proc.returncode})"
            + (f": {detail}" if detail else "")
        )

    return True, True


def _clone_and_validate_into_staging(
    source: str,
    *,
    ref: Optional[str],
    staging_root: Path,
) -> tuple[Path, PluginManifest, str]:
    """Clone ``source`` into a unique staging dir, checkout ``ref``, and validate fail-closed."""
    staging_root.mkdir(parents=True, exist_ok=True)
    staging_dir = staging_root / f"stage-{uuid.uuid4().hex[:12]}"
    try:
        _run_git(build_git_clone_args(source, staging_dir))

        if ref is not None:
            try:
                _run_git(["git", "-C", str(staging_dir), "checkout", "--detach", ref])
            except PluginInstallError:
                _run_git(["git", "-C", str(staging_dir), "fetch", "origin", "--", ref])
                _run_git(["git", "-C", str(staging_dir), "checkout", "--detach", "FETCH_HEAD"])

        commit_sha = _run_git(["git", "-C", str(staging_dir), "rev-parse", "HEAD"])
        if not commit_sha:
            raise PluginInstallError("Failed to resolve HEAD commit SHA from cloned repository")

        if (staging_dir / ".venv").exists() or (staging_dir / ".venv").is_symlink():
            raise PluginInstallError(
                "Plugin repository must not ship a pre-built '.venv' directory"
            )

        symlink_errors = scan_escaping_symlinks(staging_dir, skip_dirs=frozenset({".git"}))
        if symlink_errors:
            raise PluginInstallError("; ".join(symlink_errors))

        manifest, load_errors = _load_manifest_from_dir(staging_dir)
        if load_errors or manifest is None:
            raise PluginInstallError("; ".join(load_errors))

        val_errors = validate_plugin_manifest(
            manifest, repo_root=staging_dir, require_installable=True
        )
        if val_errors:
            raise PluginInstallError(f"Invalid {MANIFEST_FILENAME}: " + "; ".join(val_errors))

        return staging_dir, manifest, commit_sha
    except Exception:
        remove_tree_readonly_safe(staging_dir)
        raise


def _find_sources_referencing_plugin(plugin_name: str, config_dir: Optional[Path]) -> list[str]:
    """Read-only scan of `<ZIMA_HOME>/configs/sources/*.yaml` for Pull sources referencing ``plugin_name``."""
    cfg_dir = (get_zima_home() / "configs") if config_dir is None else Path(config_dir)
    sources_dir = cfg_dir / "sources"
    if not sources_dir.is_dir():
        return []
    refs: list[str] = []
    target = plugin_name.strip().lower()
    for path in sorted(sources_dir.glob("*.yaml")):
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError):
            continue
        if not isinstance(raw, dict):
            continue
        spec = raw.get("spec")
        if not isinstance(spec, dict):
            continue
        if (
            str(spec.get("driver") or "").strip().lower() == "plugin"
            and str(spec.get("plugin") or "").strip().lower() == target
        ):
            refs.append(path.stem)
    return refs


def install_plugin(
    source: str,
    *,
    ref: Optional[str] = None,
    name_override: Optional[str] = None,
    plugins_dir: Optional[Path] = None,
) -> InstallOutcome:
    """Install a plugin from a Git URL or local path into `<ZIMA_HOME>/plugins/<name>/`."""
    ok_url, url_err = validate_git_source_url(source)
    if not ok_url:
        raise PluginInstallError(url_err)

    if ref is not None:
        ok_ref, ref_err = validate_git_ref(ref)
        if not ok_ref:
            raise PluginInstallError(ref_err)

    if name_override is not None:
        ok_name, name_err = validate_plugin_name(name_override)
        if not ok_name:
            raise PluginInstallError(f"Invalid --name override: {name_err}")

    # Resolve existing local filesystem paths to absolute so `zima plugin update`
    # works regardless of the user's current working directory later.
    canonical_source = source
    if "://" not in source and "@" not in source:
        local_candidate = Path(source)
        if local_candidate.exists():
            canonical_source = str(local_candidate.resolve())

    store = PluginStore(plugins_dir=plugins_dir, read_only=False)
    staging_root = store.plugins_dir / ".staging"

    with store.lifecycle_lock():
        staging_dir, manifest, commit_sha = _clone_and_validate_into_staging(
            canonical_source, ref=ref, staging_root=staging_root
        )
        plugin_name = name_override if name_override is not None else manifest.code
        ok_final, final_err = validate_plugin_name(plugin_name)
        if not ok_final:
            remove_tree_readonly_safe(staging_dir)
            raise PluginInstallError(final_err)

        try:
            existing = store.get_record(plugin_name)
            final_dir = store.resolve_plugin_dir(plugin_name)
        except PluginStoreError as exc:
            remove_tree_readonly_safe(staging_dir)
            raise PluginInstallError(str(exc)) from exc

        if existing is not None:
            remove_tree_readonly_safe(staging_dir)
            raise PluginInstallError(
                f"Plugin '{plugin_name}' is already installed (commit {existing.short_sha}); "
                f"run `zima plugin update {plugin_name}` to upgrade or choose a different --name"
            )
        if final_dir.exists() or final_dir.is_symlink():
            remove_tree_readonly_safe(staging_dir)
            raise PluginInstallError(
                f"Target plugin directory already exists on disk (orphan): {final_dir}; "
                "remove it manually before reinstalling"
            )

        venv_created = False
        deps_installed = False
        moved = False
        try:
            shutil.move(str(staging_dir), str(final_dir))
            moved = True
            if manifest.runtime == "python":
                venv_created, deps_installed = _create_python_venv_and_install_deps(
                    final_dir, manifest
                )
            now = now_utc_iso()
            record = InstalledPluginRecord(
                name=plugin_name,
                manifest_code=manifest.code,
                version=manifest.version,
                kind=manifest.kind,
                runtime=manifest.runtime,
                source_url=canonical_source,
                requested_ref=ref,
                commit_sha=commit_sha,
                installed_at=now,
                updated_at=now,
                manifest=manifest.to_dict(),
            )
            store.upsert_record(record)
            return InstallOutcome(
                record=record,
                plugin_dir=final_dir,
                venv_created=venv_created,
                deps_installed=deps_installed,
            )
        except Exception as exc:
            try:
                if moved:
                    remove_tree_readonly_safe(final_dir)
                else:
                    remove_tree_readonly_safe(staging_dir)
            except OSError:
                pass
            if isinstance(exc, (PluginInstallError, PluginStoreError)):
                raise
            raise PluginInstallError(
                f"Failed to install plugin '{plugin_name}': {redact_string(str(exc))}"
            ) from exc


def update_plugin(
    name: str,
    *,
    ref: Optional[str] = None,
    plugins_dir: Optional[Path] = None,
) -> InstallOutcome:
    """Explicitly update an installed plugin to a new commit/ref with automatic rollback."""
    ok_name, name_err = validate_plugin_name(name)
    if not ok_name:
        raise PluginInstallError(name_err)
    if ref is not None:
        ok_ref, ref_err = validate_git_ref(ref)
        if not ok_ref:
            raise PluginInstallError(ref_err)

    store = PluginStore(plugins_dir=plugins_dir, read_only=False)
    staging_root = store.plugins_dir / ".staging"
    backup_root = store.plugins_dir / ".backup"

    with store.lifecycle_lock():
        try:
            existing = store.get_record(name)
            final_dir = store.resolve_plugin_dir(name)
        except PluginStoreError as exc:
            raise PluginInstallError(str(exc)) from exc

        if existing is None:
            raise PluginInstallError(f"Plugin '{name}' is not installed")

        effective_ref = ref if ref is not None else existing.requested_ref
        ok_url, url_err = validate_git_source_url(existing.source_url)
        if not ok_url:
            raise PluginInstallError(f"Stored source URL is invalid: {url_err}")

        staging_dir, manifest, commit_sha = _clone_and_validate_into_staging(
            existing.source_url, ref=effective_ref, staging_root=staging_root
        )

        backup_dir: Optional[Path] = None
        moved_new = False
        try:
            if final_dir.exists() or final_dir.is_symlink():
                backup_root.mkdir(parents=True, exist_ok=True)
                backup_dir = backup_root / f"{name}-{uuid.uuid4().hex[:12]}"
                shutil.move(str(final_dir), str(backup_dir))

            shutil.move(str(staging_dir), str(final_dir))
            moved_new = True

            venv_created = False
            deps_installed = False
            if manifest.runtime == "python":
                venv_created, deps_installed = _create_python_venv_and_install_deps(
                    final_dir, manifest
                )

            now = now_utc_iso()
            updated_record = InstalledPluginRecord(
                name=existing.name,
                manifest_code=manifest.code,
                version=manifest.version,
                kind=manifest.kind,
                runtime=manifest.runtime,
                source_url=existing.source_url,
                requested_ref=effective_ref,
                commit_sha=commit_sha,
                installed_at=existing.installed_at,
                updated_at=now,
                manifest=manifest.to_dict(),
            )
            store.upsert_record(updated_record)
        except Exception as exc:
            try:
                if moved_new:
                    remove_tree_readonly_safe(final_dir)
                else:
                    remove_tree_readonly_safe(staging_dir)
            except OSError:
                pass
            if backup_dir is not None and backup_dir.exists():
                try:
                    shutil.move(str(backup_dir), str(final_dir))
                except OSError:
                    pass
            if isinstance(exc, (PluginInstallError, PluginStoreError)):
                raise
            raise PluginInstallError(
                f"Failed to update plugin '{name}': {redact_string(str(exc))}"
            ) from exc

        # Best-effort cleanup of backup AFTER the new version is durably committed:
        # never roll back a committed update if removing the old backup fails (e.g. AV lock).
        if backup_dir is not None:
            try:
                remove_tree_readonly_safe(backup_dir)
            except OSError as cleanup_exc:
                print(
                    f"Warning: plugin '{name}' updated, but failed to clean backup "
                    f"'{backup_dir}': {redact_string(str(cleanup_exc))}",
                    file=sys.stderr,
                )

        return InstallOutcome(
            record=updated_record,
            plugin_dir=final_dir,
            venv_created=venv_created,
            deps_installed=deps_installed,
            previous_commit_sha=existing.commit_sha,
        )


def remove_plugin(
    name: str,
    *,
    plugins_dir: Optional[Path] = None,
    config_dir: Optional[Path] = None,
) -> RemoveOutcome:
    """Remove an installed plugin without touching `<ZIMA_HOME>/configs/`."""
    ok_name, name_err = validate_plugin_name(name)
    if not ok_name:
        raise PluginInstallError(name_err)

    store = PluginStore(plugins_dir=plugins_dir, read_only=False)
    with store.lifecycle_lock():
        try:
            existing = store.get_record(name)
            final_dir = store.resolve_plugin_dir(name)
        except PluginStoreError as exc:
            raise PluginInstallError(str(exc)) from exc

        if existing is None:
            raise PluginInstallError(f"Plugin '{name}' is not installed")

        # Move directory out of the live slot first so a locked-file failure aborts
        # cleanly without leaving an orphan directory after deleting the registry record.
        trash_dir: Optional[Path] = None
        if final_dir.exists() or final_dir.is_symlink():
            backup_root = store.plugins_dir / ".backup"
            backup_root.mkdir(parents=True, exist_ok=True)
            trash_dir = backup_root / f"rm-{name}-{uuid.uuid4().hex[:12]}"
            try:
                shutil.move(str(final_dir), str(trash_dir))
            except OSError as exc:
                raise PluginInstallError(
                    f"Failed to stage plugin directory '{final_dir}' for removal: "
                    f"{redact_string(str(exc))}"
                ) from exc

        try:
            store.delete_record(name)
        except Exception:
            if trash_dir is not None and trash_dir.exists():
                try:
                    shutil.move(str(trash_dir), str(final_dir))
                except OSError:
                    pass
            raise

        if trash_dir is not None:
            try:
                remove_tree_readonly_safe(trash_dir)
            except OSError as cleanup_exc:
                print(
                    f"Warning: removed plugin '{name}' from registry, but failed to delete "
                    f"staged directory '{trash_dir}': {redact_string(str(cleanup_exc))}",
                    file=sys.stderr,
                )

        refs = _find_sources_referencing_plugin(name, config_dir)
        return RemoveOutcome(
            name=name,
            record=existing,
            referencing_sources=tuple(refs),
        )


def validate_plugin_target(
    target: str,
    *,
    plugins_dir: Optional[Path] = None,
    check_env: bool = False,
) -> ValidationReport:
    """Validate a local plugin directory OR an installed plugin name offline (read-only)."""
    cleaned = str(target or "").strip()
    if not cleaned:
        return ValidationReport(
            target=cleaned,
            valid=False,
            manifest=None,
            errors=("Validation target path or installed plugin name is required",),
        )

    candidate_path = Path(cleaned)
    is_installed_lookup = False
    repo_dir: Optional[Path] = None

    if candidate_path.is_dir():
        repo_dir = candidate_path.resolve()
    else:
        store = PluginStore(plugins_dir=plugins_dir, read_only=True)
        try:
            rec = store.get_record(cleaned)
        except PluginStoreError as exc:
            return ValidationReport(
                target=cleaned,
                valid=False,
                manifest=None,
                errors=(str(exc),),
            )
        if rec is not None:
            is_installed_lookup = True
            try:
                repo_dir = store.resolve_plugin_dir(rec.name)
            except PluginStoreError as exc:
                return ValidationReport(
                    target=cleaned,
                    valid=False,
                    manifest=rec.parsed_manifest(),
                    errors=(str(exc),),
                )
            if not repo_dir.is_dir():
                return ValidationReport(
                    target=cleaned,
                    valid=False,
                    manifest=rec.parsed_manifest(),
                    errors=(f"Installed plugin directory is missing: {repo_dir}",),
                )
        else:
            return ValidationReport(
                target=cleaned,
                valid=False,
                manifest=None,
                errors=(f"Plugin path or installed plugin '{cleaned}' not found",),
            )

    manifest, load_errors = _load_manifest_from_dir(repo_dir)
    if load_errors or manifest is None:
        return ValidationReport(
            target=cleaned,
            valid=False,
            manifest=None,
            errors=tuple(load_errors),
        )

    errors = validate_plugin_manifest(manifest, repo_root=repo_dir, require_installable=False)
    warnings: list[str] = []

    if manifest.kind == "action-provider":
        warnings.append(
            "Plugin kind 'action-provider' is reserved for a future release and cannot be "
            "installed yet."
        )

    # Post-install and local dev repos legitimately contain `.venv/` symlinks to host Python.
    symlink_errors = scan_escaping_symlinks(repo_dir, skip_dirs=frozenset({".git", ".venv"}))
    errors.extend(symlink_errors)

    if is_installed_lookup and manifest.runtime == "python":
        venv_py = venv_python_path(repo_dir / ".venv")
        if not venv_py.is_file():
            errors.append(f"Installed Python plugin virtual environment is missing: {venv_py}")

    missing_env: list[str] = []
    if check_env:
        for var_name in manifest.required_env:
            if not os.environ.get(var_name):
                missing_env.append(var_name)
        if missing_env:
            errors.append("Missing required environment variable(s): " + ", ".join(missing_env))

    return ValidationReport(
        target=cleaned,
        valid=len(errors) == 0,
        manifest=manifest,
        errors=tuple(errors),
        warnings=tuple(warnings),
        missing_env=tuple(missing_env),
    )
