"""Atomic JSON plugin registry and cross-platform lifecycle lock (`<ZIMA_HOME>/plugins/`, #368)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional

from zima.plugins.manifest import (
    PluginManifest,
    parse_plugin_manifest,
    redact_git_url,
    validate_plugin_name,
)
from zima.projection.projector import redact_string
from zima.utils import get_zima_home

REGISTRY_FILENAME: str = "installed.json"
LOCK_FILENAME: str = ".plugins.lock"
REGISTRY_SCHEMA_VERSION: int = 1


class PluginStoreError(Exception):
    """Raised when `<ZIMA_HOME>/plugins/installed.json` cannot be read, parsed, or mutated."""


def get_plugins_dir(zima_home: Optional[Path] = None) -> Path:
    """Return canonical `<ZIMA_HOME>/plugins` directory path without creating it."""
    base = get_zima_home() if zima_home is None else Path(zima_home)
    return base / "plugins"


@dataclass(frozen=True)
class InstalledPluginRecord:
    """Persisted metadata record for one installed plugin in ``installed.json``."""

    name: str
    manifest_code: str
    version: str
    kind: str
    runtime: str
    source_url: str
    requested_ref: Optional[str]
    commit_sha: str
    installed_at: str
    updated_at: str
    manifest: dict[str, Any] = field(default_factory=dict)

    @property
    def short_sha(self) -> str:
        return self.commit_sha[:7] if self.commit_sha else ""

    def parsed_manifest(self) -> PluginManifest:
        return parse_plugin_manifest(self.manifest)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "manifest_code": self.manifest_code,
            "version": self.version,
            "kind": self.kind,
            "runtime": self.runtime,
            "source_url": self.source_url,
            "requested_ref": self.requested_ref,
            "commit_sha": self.commit_sha,
            "installed_at": self.installed_at,
            "updated_at": self.updated_at,
            "manifest": dict(self.manifest),
        }

    @classmethod
    def from_dict(cls, data: Any) -> InstalledPluginRecord:
        if not isinstance(data, Mapping):
            raise PluginStoreError(
                f"Installed plugin record must be a JSON object (got {type(data).__name__})"
            )
        required = (
            "name",
            "manifest_code",
            "version",
            "kind",
            "runtime",
            "source_url",
            "commit_sha",
            "installed_at",
            "updated_at",
        )
        for key in required:
            val = data.get(key)
            if not isinstance(val, str) or not val.strip():
                raise PluginStoreError(f"Installed plugin record missing valid string '{key}'")

        req_ref = data.get("requested_ref")
        if req_ref is not None and not isinstance(req_ref, str):
            raise PluginStoreError(
                "Installed plugin record field 'requested_ref' must be string|null"
            )

        manifest_raw = data.get("manifest", {})
        if not isinstance(manifest_raw, Mapping):
            raise PluginStoreError("Installed plugin record field 'manifest' must be a JSON object")

        ok_name, name_err = validate_plugin_name(data["name"])
        if not ok_name:
            raise PluginStoreError(f"Invalid installed plugin name '{data['name']}': {name_err}")

        return cls(
            name=data["name"],
            manifest_code=data["manifest_code"],
            version=data["version"],
            kind=data["kind"],
            runtime=data["runtime"],
            source_url=data["source_url"],
            requested_ref=req_ref,
            commit_sha=data["commit_sha"],
            installed_at=data["installed_at"],
            updated_at=data["updated_at"],
            manifest=dict(manifest_raw),
        )


def _acquire_file_lock(fh: Any, *, timeout_seconds: float) -> None:
    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    while True:
        try:
            if sys.platform == "win32":
                import msvcrt

                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except OSError:
            if time.monotonic() >= deadline:
                raise PluginStoreError(
                    "Timed out waiting for plugin lifecycle lock (.plugins.lock); "
                    "another plugin operation may be running"
                )
            time.sleep(0.05)


def _release_file_lock(fh: Any) -> None:
    try:
        if sys.platform == "win32":
            import msvcrt

            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


class PluginStore:
    """Manages `<ZIMA_HOME>/plugins/installed.json` with read-only zero-write guarantees."""

    def __init__(
        self,
        plugins_dir: Optional[Path] = None,
        *,
        read_only: bool = False,
    ) -> None:
        self._plugins_dir = get_plugins_dir() if plugins_dir is None else Path(plugins_dir)
        self._read_only = bool(read_only)

    @property
    def plugins_dir(self) -> Path:
        return self._plugins_dir

    @property
    def installed_file(self) -> Path:
        return self._plugins_dir / REGISTRY_FILENAME

    def _require_writable(self) -> None:
        if self._read_only:
            raise PluginStoreError("PluginStore was opened in read-only mode")

    def resolve_plugin_dir(self, name: str) -> Path:
        """Return `<plugins_dir>/<name>` after strict name validation (blocks path traversal)."""
        ok, err = validate_plugin_name(name)
        if not ok:
            raise PluginStoreError(err)
        return self._plugins_dir / name

    @contextmanager
    def lifecycle_lock(self, *, timeout_seconds: float = 30.0) -> Iterator[None]:
        """Acquire exclusive advisory lock around install/update/remove operations."""
        self._require_writable()
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        lock_path = self._plugins_dir / LOCK_FILENAME
        fh = lock_path.open("a+b")
        acquired = False
        try:
            # Ensure file has at least 1 byte for Windows msvcrt.locking
            fh.seek(0, os.SEEK_END)
            if fh.tell() == 0:
                fh.write(b"\n")
                fh.flush()
            _acquire_file_lock(fh, timeout_seconds=timeout_seconds)
            acquired = True
            yield
        finally:
            if acquired:
                _release_file_lock(fh)
            try:
                fh.close()
            except OSError:
                pass

    def _read_registry_map(self) -> dict[str, InstalledPluginRecord]:
        if not self.installed_file.is_file():
            return {}
        try:
            raw_text = self.installed_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise PluginStoreError(
                f"Failed to read plugin registry '{self.installed_file}': {exc}"
            ) from exc

        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise PluginStoreError(
                f"Corrupt plugin registry '{self.installed_file}': {exc}"
            ) from exc

        if not isinstance(payload, Mapping):
            raise PluginStoreError(f"Plugin registry '{self.installed_file}' must be a JSON object")

        plugins_raw = payload.get("plugins")
        if plugins_raw is None:
            return {}
        if not isinstance(plugins_raw, Mapping):
            raise PluginStoreError(
                f"Plugin registry '{self.installed_file}' field 'plugins' must be a JSON object"
            )

        records: dict[str, InstalledPluginRecord] = {}
        for key, item in plugins_raw.items():
            rec = InstalledPluginRecord.from_dict(item)
            if rec.name != str(key):
                raise PluginStoreError(
                    f"Plugin registry key '{key}' does not match record name '{rec.name}'"
                )
            records[rec.name] = rec
        return records

    def _write_registry_map(self, records: Mapping[str, InstalledPluginRecord]) -> None:
        self._require_writable()
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema_version": REGISTRY_SCHEMA_VERSION,
            "plugins": {name: records[name].to_dict() for name in sorted(records.keys())},
        }
        encoded = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        tmp_path: Optional[Path] = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(self._plugins_dir),
                prefix=".installed.",
                suffix=".tmp",
                delete=False,
            ) as fh:
                tmp_path = Path(fh.name)
                fh.write(encoded)
                fh.flush()
                os.fsync(fh.fileno())
            for attempt in range(5):
                try:
                    os.replace(str(tmp_path), str(self.installed_file))
                    tmp_path = None
                    break
                except PermissionError:
                    if attempt == 4:
                        raise
                    time.sleep(0.05)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def list_records(self) -> list[InstalledPluginRecord]:
        """Return all installed plugin records sorted by name (raises on corrupt JSON)."""
        records = self._read_registry_map()
        return [records[name] for name in sorted(records.keys())]

    def list_records_with_error(self) -> tuple[list[InstalledPluginRecord], str]:
        """Return ``(records, error_message)`` for resilient read-only observers."""
        try:
            return self.list_records(), ""
        except (PluginStoreError, OSError) as exc:
            return [], redact_string(redact_git_url(str(exc)))

    def get_record(self, name: str) -> Optional[InstalledPluginRecord]:
        """Look up one installed plugin record by installed alias (returns None if absent)."""
        cleaned = str(name or "").strip().lower()
        if not cleaned:
            return None
        return self._read_registry_map().get(cleaned)

    def upsert_record(self, record: InstalledPluginRecord) -> None:
        """Atomically insert or replace ``record`` in ``installed.json``."""
        self._require_writable()
        records = self._read_registry_map()
        records[record.name] = record
        self._write_registry_map(records)

    def delete_record(self, name: str) -> Optional[InstalledPluginRecord]:
        """Atomically delete ``name`` from ``installed.json`` and return the removed record."""
        self._require_writable()
        records = self._read_registry_map()
        removed = records.pop(name.strip().lower(), None)
        if removed is not None:
            self._write_registry_map(records)
        return removed
