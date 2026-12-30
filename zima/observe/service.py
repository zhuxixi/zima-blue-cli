"""Strict read-only observation query service (`ReadOnlyObserver`, #348).

Guarantees zero write side effects:
- Every SQLite store is opened with ``read_only=True`` and short-circuits when
  ``events.db`` does not exist (never implicitly creating a database).
- Gateway probing uses ``clean_stale_pid=False`` (never unlinking ``serve.pid``).
- Route loading reads ``configs/routes/*.yaml`` directly without invoking
  ``ConfigManager._get_kind_dir`` (never implicitly creating config directories).
- PJob history scanning uses ``ExecutionHistory(read_only=True)`` (never
  running legacy migration or rewriting dead-PID JSON files).
- Payloads, route debug outputs, mandates, tasks, logs, and projections are
  all redacted via ``ThreadProjector`` redaction utilities.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import sqlite3
import urllib.error
import urllib.request
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

import yaml

from zima.events.envelope import EventEnvelope
from zima.events.ledger import MAX_LIST_LIMIT, EventLedger, get_events_db_path
from zima.execution.history import ExecutionHistory, _is_pid_alive
from zima.models.route import RouteConfig
from zima.models.source import SourceConfig
from zima.observe.models import (
    EventFilter,
    EventSummary,
    GatewaySnapshot,
    InstalledPluginSnapshot,
    LivePJobItem,
    QueueAndJobsSnapshot,
    RouteDebugResult,
    SourceSnapshot,
    TicketDetailSnapshot,
    TicketListItem,
)
from zima.plugins.manifest import redact_git_url
from zima.plugins.push_source import resolve_plugin_command
from zima.plugins.store import PluginStore
from zima.projection.projector import (
    _SENSITIVE_KEY_RE,
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_EVENTS,
    ThreadProjector,
    redact_string,
    redact_value,
    truncate_utf8_bytes,
)
from zima.queue.store import (
    DEFAULT_LIST_LIMIT as QUEUE_DEFAULT_LIMIT,
)
from zima.queue.store import (
    DispatchQueueStore,
    DispatchTask,
    QueueStats,
)
from zima.router.audit import RouteAuditRecord, RouteAuditStore
from zima.router.engine import (
    DeniedRoute,
    MatchedRoute,
    ObservedRoute,
    RouteEngine,
    RouteLoadError,
    SkippedRoute,
)
from zima.serve.process import (
    DEFAULT_SERVE_PORT,
    GatewayStatus,
    get_gateway_status,
)
from zima.sources.exceptions import SourceProtocolError
from zima.sources.registry import SourceRegistry, get_default_source_registry
from zima.tickets.store import Mandate, MandateExecutionAudit, Ticket, TicketStore
from zima.utils import get_zima_home

DEFAULT_PROBE_TIMEOUT: float = 0.8
DEFAULT_LOG_TAIL_LINES: int = 80
DEFAULT_LOG_TAIL_BYTES: int = 16_384
_BUSY_TIMEOUT_MS: int = 15_000

_PAYLOAD_MISMATCH_RE = re.compile(
    r"^(payload\.([A-Za-z0-9_.-]+))\s+\((.*)\)\s+(did not match\s+.*)$"
)


def parse_event_filter_query(raw: str, *, limit: int = 100) -> EventFilter:
    """Parse an interactive filter string into structured ``EventFilter`` fields.

    Supports keyed prefixes (``source:``, ``thread:`` / ``thread_key:``,
    ``actor:``, ``type:`` / ``event_type:``) combined with free-text tokens.
    """
    cleaned = str(raw or "").strip()
    if not cleaned:
        return EventFilter(limit=limit)

    try:
        tokens = shlex.split(cleaned)
    except ValueError:
        tokens = cleaned.split()

    source = ""
    thread_key = ""
    actor = ""
    event_type = ""
    free_tokens: list[str] = []

    for token in tokens:
        if ":" in token:
            key, val = token.split(":", 1)
            norm_key = key.strip().lower()
            norm_val = val.strip()
            if norm_key == "source" and norm_val:
                source = norm_val
                continue
            if norm_key in {"thread", "thread_key"} and norm_val:
                thread_key = norm_val
                continue
            if norm_key == "actor" and norm_val:
                actor = norm_val
                continue
            if norm_key in {"type", "event_type"} and norm_val:
                event_type = norm_val
                continue
        free_tokens.append(token)

    return EventFilter(
        source=source,
        thread_key=thread_key,
        actor=actor,
        event_type=event_type,
        query=" ".join(free_tokens),
        limit=limit,
    )


def filter_events(
    events: Sequence[EventSummary],
    event_filter: Optional[EventFilter],
) -> list[EventSummary]:
    """Filter ``EventSummary`` rows case-insensitively by source, thread, actor, type, or query."""
    if event_filter is None:
        return list(events)
    if event_filter.limit <= 0:
        return []
    if event_filter.is_empty:
        return list(events[: event_filter.limit])

    src_q = event_filter.source.strip().lower()
    thread_q = event_filter.thread_key.strip().lower()
    actor_q = event_filter.actor.strip().lower()
    type_q = event_filter.event_type.strip().lower()
    free_q = event_filter.query.strip().lower()

    matched: list[EventSummary] = []
    for ev in events:
        if src_q and src_q not in ev.source.lower():
            continue
        if thread_q and thread_q not in ev.thread_key.lower():
            continue
        if actor_q and actor_q not in ev.actor.lower():
            continue
        if type_q and type_q not in ev.event_type.lower():
            continue
        if free_q:
            haystack = " ".join(
                (ev.event_id, ev.source, ev.event_type, ev.thread_key, ev.actor)
            ).lower()
            if free_q not in haystack:
                continue
        matched.append(ev)
        if len(matched) >= event_filter.limit:
            break
    return matched


def read_redacted_log_tail(
    log_path: str | Path | None,
    *,
    max_lines: int = DEFAULT_LOG_TAIL_LINES,
    max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
) -> list[str]:
    """Read the trailing lines of a log file read-only with UTF-8 caps and secret redaction."""
    if not log_path or max_lines <= 0 or max_bytes <= 0:
        return []
    path = Path(log_path)
    try:
        if not path.is_file():
            return []
        size = path.stat().st_size
        # Bound read window so huge logs never exhaust memory.
        read_window = max(max_bytes * 4, 4096)
        with path.open("rb") as fh:
            if size > read_window:
                fh.seek(size - read_window)
                raw = fh.read()
                # Drop partial first line when seeking mid-file.
                nl = raw.find(b"\n")
                if nl != -1:
                    raw = raw[nl + 1 :]
            else:
                raw = fh.read()
    except OSError:
        return []

    text = raw.decode("utf-8", errors="replace")
    lines = text.splitlines()[-max_lines:]
    redacted_lines = [redact_string(line) for line in lines]

    # Enforce strict UTF-8 byte cap from the newest lines backward.
    kept_reversed: list[str] = []
    used_bytes = 0
    for line in reversed(redacted_lines):
        line_bytes = len(line.encode("utf-8")) + 1
        if kept_reversed and used_bytes + line_bytes > max_bytes:
            break
        if not kept_reversed and line_bytes > max_bytes:
            kept_reversed.append(truncate_utf8_bytes(line, max_bytes))
            break
        kept_reversed.append(line)
        used_bytes += line_bytes
    kept_reversed.reverse()
    return kept_reversed


def _envelope_to_summary(envelope: EventEnvelope) -> EventSummary:
    """Convert an ``EventEnvelope`` to a redacted ``EventSummary``."""
    redacted_payload = redact_value(envelope.payload)
    if not isinstance(redacted_payload, dict):
        redacted_payload = {}
    return EventSummary(
        event_id=envelope.event_id,
        source=envelope.source,
        event_type=envelope.event_type,
        thread_key=envelope.thread_key,
        actor=envelope.actor,
        idempotency_key=envelope.idempotency_key,
        occurred_at=envelope.occurred_at,
        received_at=envelope.received_at,
        payload_redacted=redacted_payload,
    )


def _redact_route_reason(reason: str) -> str:
    """Redact inline secrets and sensitive payload values quoted in RouteEngine reasons."""
    cleaned = redact_string(reason)
    match = _PAYLOAD_MISMATCH_RE.match(cleaned)
    if match:
        full_path, dotted_path, actual_repr, tail = match.groups()
        if any(_SENSITIVE_KEY_RE.search(seg) for seg in dotted_path.split(".")):
            shown = actual_repr if actual_repr == "<missing>" else "'[REDACTED]'"
            return f"{full_path} ({shown}) {redact_string(tail)}"
    return cleaned


def _redact_string_mapping(mapping: dict[str, Any]) -> dict[str, str]:
    """Redact both sensitive keys and inline token values in a string variable mapping."""
    redacted = redact_value(dict(mapping))
    if not isinstance(redacted, dict):
        return {}
    return {str(k): str(v) for k, v in redacted.items()}


def _redact_dict(mapping: Any) -> dict[str, Any]:
    if not isinstance(mapping, dict):
        return {}
    redacted = redact_value(mapping)
    return redacted if isinstance(redacted, dict) else {}


def _is_evaluable_route(route: RouteConfig) -> Optional[str]:
    """Return an error string if a deserialized route has malformed field types for evaluation."""
    if isinstance(route.priority, bool) or not isinstance(route.priority, int):
        return f"invalid priority type ({type(route.priority).__name__})"
    if not route.metadata or not isinstance(route.metadata.code, str) or not route.metadata.code:
        return "missing metadata.code"
    if not isinstance(route.match.source, str):
        return "invalid match.source type"
    if not isinstance(route.match.payload, dict):
        return "invalid match.payload type"
    if not isinstance(route.target.variables, dict):
        return "invalid target.variables type"
    return None


def _load_routes_readonly(config_dir: Path) -> tuple[list[RouteConfig], list[RouteLoadError]]:
    """Read declarative routes directly from ``configs/routes/*.yaml`` without any mkdir."""
    routes_dir = config_dir / "routes"
    if not routes_dir.is_dir():
        return [], []

    try:
        yaml_files = sorted(routes_dir.glob("*.yaml"))
    except OSError as exc:
        return [], [RouteLoadError(code="<routes-dir>", error=redact_string(str(exc)))]

    loaded: list[RouteConfig] = []
    errors: list[RouteLoadError] = []
    for path in yaml_files:
        code = path.stem
        try:
            content = path.read_text(encoding="utf-8")
            data = yaml.safe_load(content)
            if not isinstance(data, dict) or not data:
                raise ValueError(
                    "Route YAML is empty"
                    if not data
                    else f"Route YAML must be a mapping (got {type(data).__name__})"
                )
            route = RouteConfig.from_dict(data)
            type_err = _is_evaluable_route(route)
            if type_err is not None:
                raise ValueError(type_err)
            loaded.append(route)
        except Exception as exc:  # noqa: BLE001 - isolate broken route YAML per file
            errors.append(RouteLoadError(code=code, error=redact_string(str(exc))))
    return loaded, errors


def _load_sources_readonly(config_dir: Path) -> dict[str, SourceConfig]:
    """Read declarative Pull sources directly from ``configs/sources/*.yaml`` without any mkdir."""
    sources_dir = config_dir / "sources"
    if not sources_dir.is_dir():
        return {}
    try:
        yaml_files = sorted(sources_dir.glob("*.yaml"))
    except OSError:
        return {}

    loaded: dict[str, SourceConfig] = {}
    for path in yaml_files:
        try:
            content = path.read_text(encoding="utf-8")
            data = yaml.safe_load(content)
            if not isinstance(data, dict) or not data:
                continue
            src = SourceConfig.from_dict(data)
            if src.validate():
                continue
            loaded[src.source_name] = src
        except Exception:  # noqa: BLE001 - isolate corrupt source YAML in read-only mode
            continue
    return loaded


def _read_optional_source_cursors(db_path: Path) -> dict[str, dict[str, Any]]:
    """Read optional ``source_cursors`` table (#350) strictly read-only if present."""
    if not db_path.exists():
        return {}
    conn: Optional[sqlite3.Connection] = None
    try:
        uri_base = db_path.resolve().as_uri()
        try:
            conn = sqlite3.connect(
                f"{uri_base}?mode=ro",
                uri=True,
                timeout=2.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={_BUSY_TIMEOUT_MS}")
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        except sqlite3.OperationalError:
            if conn is not None:
                conn.close()
                conn = None
            conn = sqlite3.connect(
                f"{uri_base}?mode=ro&immutable=1",
                uri=True,
                timeout=2.0,
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
        with closing(conn) as ro_conn:
            conn = None
            table_row = ro_conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='source_cursors' LIMIT 1"
            ).fetchone()
            if table_row is None:
                return {}
            rows = ro_conn.execute("SELECT * FROM source_cursors").fetchall()
            result: dict[str, dict[str, Any]] = {}
            for row in rows:
                keys = set(row.keys())
                name = str(row["source_name"]) if "source_name" in keys else ""
                if not name:
                    continue
                raw_errs = row["consecutive_errors"] if "consecutive_errors" in keys else 0
                try:
                    err_count = int(raw_errs) if raw_errs is not None else 0
                except (TypeError, ValueError):
                    err_count = 0
                result[name] = {
                    "cursor": row["cursor"] if "cursor" in keys else None,
                    "last_poll_at": row["last_poll_at"] if "last_poll_at" in keys else None,
                    "last_success_at": (
                        row["last_success_at"] if "last_success_at" in keys else None
                    ),
                    "consecutive_errors": max(0, err_count),
                    "next_poll_at": row["next_poll_at"] if "next_poll_at" in keys else None,
                    "last_error": str(row["last_error"] or "") if "last_error" in keys else "",
                }
            return result
    except (sqlite3.Error, OSError, ValueError):
        return {}
    finally:
        if conn is not None:
            conn.close()


def is_legacy_webhook_health_payload(payload: Any) -> bool:
    """Verify a JSON payload matches the legacy ``zima webhook-server`` ``GET /health`` contract.

    ``zima serve`` adds ``"service": "zima-serve"`` via ``health_extra`` whereas
    ``zima webhook-server`` omits ``service`` while returning ``status``, ``pid``,
    ``version``, ``routes_count``, and ``smee``. Read-only observation accepts
    both without loosening ``zima serve stop`` process identity checks.
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("status") != "ok":
        return False
    service = payload.get("service")
    if service is not None and service not in {"zima-serve", "zima-webhook-server"}:
        return False
    pid = payload.get("pid")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if not isinstance(payload.get("version"), str):
        return False
    routes_count = payload.get("routes_count")
    if isinstance(routes_count, bool) or not isinstance(routes_count, int) or routes_count < 0:
        return False
    smee = payload.get("smee")
    if not isinstance(smee, dict):
        return False
    return isinstance(smee.get("enabled"), bool) and isinstance(smee.get("status"), str)


def _probe_legacy_webhook_health(
    host: str,
    port: int,
    *,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> Optional[dict[str, Any]]:
    """Probe ``GET http://{host}:{port}/health`` read-only for legacy ``zima webhook-server``."""
    url = f"http://{host}:{port}/health"
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=timeout) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(65536)
        data = json.loads(raw.decode("utf-8"))
        return data if is_legacy_webhook_health_payload(data) else None
    except (OSError, ValueError, urllib.error.URLError):
        return None


def _default_observable_gateway_status(
    *,
    port: Optional[int] = None,
    clean_stale_pid: bool = False,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
    pid_file: Optional[Path] = None,
) -> GatewayStatus:
    """Probe ``zima serve`` first, then fall back to read-only ``zima webhook-server`` detection."""
    st = get_gateway_status(
        port=port,
        clean_stale_pid=clean_stale_pid,
        timeout=timeout,
        pid_file=pid_file,
    )
    if st.running:
        return st

    legacy_health = _probe_legacy_webhook_health(st.host, st.port, timeout=timeout)
    if legacy_health is not None:
        return GatewayStatus(
            running=True,
            host=st.host,
            port=st.port,
            pid=legacy_health["pid"],
            health=legacy_health,
            pid_data=None,
        )
    return st


class ReadOnlyObserver:
    """Unified read-only facade over Zima gateway, ledger, router, tickets, queue, and PJobs."""

    def __init__(
        self,
        *,
        zima_home: Optional[Path] = None,
        port: Optional[int] = None,
        source_registry: Optional[SourceRegistry] = None,
        gateway_status_fn: Optional[Callable[..., GatewayStatus]] = None,
        probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    ) -> None:
        self._zima_home = Path(zima_home) if zima_home is not None else None
        self._port = port
        self._source_registry = source_registry
        self._gateway_status_fn = (
            gateway_status_fn
            if gateway_status_fn is not None
            else _default_observable_gateway_status
        )
        self._probe_timeout = max(0.1, float(probe_timeout))

    @property
    def zima_home(self) -> Path:
        return self._zima_home if self._zima_home is not None else get_zima_home()

    @property
    def db_path(self) -> Path:
        return get_events_db_path(self.zima_home)

    @property
    def config_dir(self) -> Path:
        return self.zima_home / "configs"

    @property
    def pid_file(self) -> Path:
        return self.zima_home / "serve" / "serve.pid"

    @property
    def gateway_log_file(self) -> Path:
        return self.zima_home / "serve" / "serve.log"

    def _get_source_registry(self) -> SourceRegistry:
        if self._source_registry is not None:
            return self._source_registry
        return get_default_source_registry()

    # ------------------------------------------------------------------
    # Panel 1: Gateway & Sources
    # ------------------------------------------------------------------

    def get_gateway_snapshot(self) -> GatewaySnapshot:
        """Probe gateway `/health` read-only and enumerate registered EventSources."""
        probe_error = ""
        try:
            st = self._gateway_status_fn(
                port=self._port,
                clean_stale_pid=False,
                timeout=self._probe_timeout,
                pid_file=self.pid_file,
            )
        except Exception as exc:  # noqa: BLE001 - observation must degrade cleanly
            probe_error = redact_string(str(exc))
            st = GatewayStatus(
                running=False,
                host="127.0.0.1",
                port=self._port or DEFAULT_SERVE_PORT,
            )

        health = dict(st.health) if isinstance(st.health, dict) else {}
        smee = health.get("smee") if isinstance(health.get("smee"), dict) else {}
        sched = health.get("schedule") if isinstance(health.get("schedule"), dict) else {}
        queue_info = health.get("queue") if isinstance(health.get("queue"), dict) else {}

        db_path = self.db_path
        db_exists = db_path.exists()
        ledger = EventLedger(db_path=db_path, read_only=True)
        cursors_by_source = _read_optional_source_cursors(db_path)

        # Optional future #350 poller statuses exposed in /health
        health_pollers: dict[str, dict[str, Any]] = {}
        raw_pollers = health.get("pollers") or health.get("sources")
        if isinstance(raw_pollers, dict):
            for k, v in raw_pollers.items():
                if isinstance(v, dict):
                    health_pollers[str(k)] = v
        elif isinstance(raw_pollers, list):
            for item in raw_pollers:
                if isinstance(item, dict) and item.get("name"):
                    health_pollers[str(item["name"])] = item

        configured_pull_sources = _load_sources_readonly(self.config_dir)

        plugin_store = PluginStore(plugins_dir=self.zima_home / "plugins", read_only=True)
        installed_records, plugin_load_error = plugin_store.list_records_with_error()
        installed_plugins: list[InstalledPluginSnapshot] = []
        installed_push_names: set[str] = set()
        for rec in installed_records:
            manifest = rec.parsed_manifest()
            missing_env = tuple(v for v in manifest.required_env if not os.environ.get(v))
            p_status = "ready"
            p_error = ""
            try:
                p_dir = plugin_store.resolve_plugin_dir(rec.name)
                resolve_plugin_command(rec, p_dir)
            except (SourceProtocolError, Exception) as exc:  # noqa: BLE001
                p_status = "broken"
                p_error = redact_string(str(exc))
            if p_status == "ready" and missing_env:
                p_status = "missing_env"
            installed_plugins.append(
                InstalledPluginSnapshot(
                    name=rec.name,
                    kind=rec.kind,
                    runtime=rec.runtime,
                    version=rec.version,
                    short_sha=rec.short_sha,
                    source_url=redact_git_url(rec.source_url),
                    status=p_status,
                    missing_env=missing_env,
                    error=p_error,
                )
            )
            if rec.kind == "push-source":
                installed_push_names.add(rec.name)

        source_names: list[str] = []
        try:
            source_names = self._get_source_registry().list()
        except Exception:  # noqa: BLE001
            source_names = []
        for extra_name in sorted(
            set(configured_pull_sources)
            | set(cursors_by_source)
            | set(health_pollers)
            | installed_push_names
        ):
            if extra_name not in source_names:
                source_names.append(extra_name)

        webhook_enabled = bool(health.get("webhook_enabled", st.running))
        sources: list[SourceSnapshot] = []
        for name in source_names:
            try:
                ev_count = ledger.count(source=name) if db_exists else 0
            except sqlite3.Error:
                ev_count = 0

            poller_meta = health_pollers.get(name, {})
            cursor_meta = cursors_by_source.get(name, {})
            cfg_meta = configured_pull_sources.get(name)
            is_pull = bool(poller_meta) or bool(cursor_meta) or (cfg_meta is not None)
            mode = str(poller_meta.get("mode") or ("pull" if is_pull else "push"))
            cursor = poller_meta.get("cursor", cursor_meta.get("cursor"))
            last_poll_at = poller_meta.get("last_poll_at", cursor_meta.get("last_poll_at"))
            last_error = redact_string(
                str(poller_meta.get("last_error") or cursor_meta.get("last_error") or "")
            )
            poller_status = str(poller_meta.get("status") or "").strip().lower()
            if poller_status in {"active", "ready", "degraded", "error"}:
                src_status = poller_status
                if last_error and src_status not in {"degraded", "error"}:
                    src_status = "error"
            elif last_error:
                src_status = "error"
            elif is_pull:
                src_status = "active" if (st.running and poller_meta.get("running")) else "ready"
            elif st.running and webhook_enabled:
                src_status = "active"
            else:
                src_status = "ready"

            if mode == "pull":
                if cfg_meta is not None:
                    drv = cfg_meta.driver.strip().lower()
                    detail = f"plugin: {cfg_meta.plugin}" if drv == "plugin" else "cli"
                    description = f"pull ({detail}, {cfg_meta.interval_seconds:g}s)"
                elif poller_meta.get("driver"):
                    description = f"pull ({poller_meta['driver']})"
                else:
                    description = f"pull ({name})"
            elif name == "github":
                description = "POST /webhook (GitHub)"
            else:
                description = f"POST /webhook/{name}"
            sources.append(
                SourceSnapshot(
                    name=name,
                    mode=mode,
                    status=src_status,
                    event_count=ev_count,
                    cursor=str(cursor) if cursor is not None else None,
                    last_poll_at=str(last_poll_at) if last_poll_at is not None else None,
                    last_error=last_error,
                    description=description,
                )
            )

        routes, route_errors = _load_routes_readonly(self.config_dir)

        active_pjobs_raw = sched.get("active_pjobs")
        active_pjobs = (
            tuple(str(p) for p in active_pjobs_raw) if isinstance(active_pjobs_raw, list) else ()
        )

        raw_max_conc = queue_info.get("max_concurrency")
        max_conc = (
            int(raw_max_conc)
            if isinstance(raw_max_conc, int) and not isinstance(raw_max_conc, bool)
            else None
        )

        return GatewaySnapshot(
            running=bool(st.running),
            host=st.host,
            port=st.port,
            pid=st.pid,
            version=str(health.get("version") or ""),
            uptime_seconds=float(health.get("uptime_seconds") or 0.0),
            webhook_enabled=webhook_enabled if st.running else False,
            routes_count=int(health.get("routes_count") or 0) if st.running else 0,
            smee_enabled=bool(smee.get("enabled", False)),
            smee_status=str(
                smee.get("status") or ("disabled" if not smee.get("enabled") else "unknown")
            ),
            smee_last_activity_age_seconds=(
                float(smee["last_activity_age_seconds"])
                if isinstance(smee.get("last_activity_age_seconds"), (int, float))
                else None
            ),
            schedule_enabled=bool(sched.get("enabled", False)),
            schedule_code=str(sched["code"]) if sched.get("code") else None,
            schedule_running=bool(sched.get("running", False)),
            schedule_cycle=(
                int(sched["current_cycle"])
                if isinstance(sched.get("current_cycle"), int)
                and not isinstance(sched.get("current_cycle"), bool)
                else None
            ),
            schedule_stage=str(sched["current_stage"]) if sched.get("current_stage") else None,
            schedule_active_pjobs=active_pjobs,
            queue_enabled=bool(queue_info.get("enabled", False)),
            queue_running=bool(queue_info.get("running", False)),
            queue_max_concurrency=max_conc,
            queue_in_process_active=int(queue_info.get("in_process_active") or 0),
            unreachable_pid=st.unreachable_pid,
            probe_error=probe_error,
            health_raw=health,
            sources=tuple(sources),
            db_exists=db_exists,
            configured_routes_count=len(routes),
            route_load_errors_count=len(route_errors),
            installed_plugins=tuple(installed_plugins),
            plugin_load_error=plugin_load_error,
        )

    # ------------------------------------------------------------------
    # Panel 2: Events & Route Debugger
    # ------------------------------------------------------------------

    def list_events(
        self,
        event_filter: Optional[EventFilter] = None,
    ) -> tuple[list[EventSummary], bool]:
        """List recent redacted events from ``events.db`` (read-only)."""
        db_path = self.db_path
        if not db_path.exists():
            return [], False

        flt = event_filter if event_filter is not None else EventFilter()
        fetch_limit = (
            min(MAX_LIST_LIMIT, max(flt.limit, 1))
            if flt.is_empty
            else min(MAX_LIST_LIMIT, max(flt.limit * 4, 200))
        )
        ledger = EventLedger(db_path=db_path, read_only=True)
        try:
            raw_events = ledger.list_events(limit=fetch_limit)
        except sqlite3.Error:
            return [], True

        summaries = [_envelope_to_summary(ev) for ev in raw_events]
        return filter_events(summaries, flt), True

    def debug_event_routing(self, event_id: str) -> Optional[RouteDebugResult]:
        """Run offline ``RouteEngine.evaluate`` matching ``zima route test <event_id>``."""
        db_path = self.db_path
        if not db_path.exists():
            return None

        ledger = EventLedger(db_path=db_path, read_only=True)
        try:
            envelope = ledger.get_by_id(event_id)
        except sqlite3.Error:
            return None
        if envelope is None:
            return None

        routes, load_errors = _load_routes_readonly(self.config_dir)
        evaluation = RouteEngine(routes).evaluate(envelope)

        # Redact sensitive keys and inline tokens across every RouteDebugResult field.
        sanitized_matched = tuple(
            MatchedRoute(
                route_code=m.route_code,
                priority=m.priority,
                pjob_code=m.pjob_code,
                variables=_redact_string_mapping(m.variables),
                reason=_redact_route_reason(m.reason),
                scope=_redact_dict(m.scope),
            )
            for m in evaluation.matched
        )
        sanitized_denied = tuple(
            DeniedRoute(
                route_code=d.route_code,
                priority=d.priority,
                pjob_code=d.pjob_code,
                actor=d.actor,
                reason=_redact_route_reason(d.reason),
            )
            for d in evaluation.denied
        )
        sanitized_observed = tuple(
            ObservedRoute(
                route_code=o.route_code,
                priority=o.priority,
                pjob_code=o.pjob_code,
                reason=_redact_route_reason(o.reason),
            )
            for o in evaluation.observed
        )
        sanitized_skipped = tuple(
            SkippedRoute(
                route_code=s.route_code,
                priority=s.priority,
                reason=_redact_route_reason(s.reason),
            )
            for s in evaluation.skipped
        )

        audits: list[RouteAuditRecord] = []
        try:
            audit_store = RouteAuditStore(db_path=db_path, read_only=True)
            raw_audits = audit_store.list_audits(event_id=envelope.event_id, limit=20)
            audits = [
                RouteAuditRecord(
                    id=a.id,
                    event_id=a.event_id,
                    route_code=a.route_code,
                    decision=a.decision,
                    reason=_redact_route_reason(a.reason),
                    actor=a.actor,
                    target_pjob=a.target_pjob,
                    created_at=a.created_at,
                )
                for a in raw_audits
            ]
        except sqlite3.Error:
            audits = []

        return RouteDebugResult(
            event=_envelope_to_summary(envelope),
            outcome=evaluation.outcome,
            total_routes=len(routes),
            matched=sanitized_matched,
            denied=sanitized_denied,
            observed=sanitized_observed,
            skipped=sanitized_skipped,
            route_load_errors=tuple(load_errors),
            persisted_audits=tuple(audits),
        )

    # ------------------------------------------------------------------
    # Panel 3: Tickets & Projection
    # ------------------------------------------------------------------

    def list_tickets(
        self,
        *,
        query: str = "",
        status: Optional[str] = None,
        limit: int = 100,
    ) -> tuple[list[TicketListItem], bool]:
        """List Tickets with thread permission counts and Mandate counts (read-only)."""
        db_path = self.db_path
        if not db_path.exists():
            return [], False

        store = TicketStore(db_path=db_path, read_only=True)
        try:
            tickets = store.list_tickets(status=status, limit=limit)
        except (ValueError, sqlite3.Error):
            return [], True

        q = query.strip().lower()
        items: list[TicketListItem] = []
        for t in tickets:
            if q and q not in f"{t.ticket_id} {t.title} {t.status}".lower():
                continue
            try:
                threads = store.list_ticket_threads(t.ticket_id)
                mandates = store.list_mandates(ticket_id=t.ticket_id, limit=100)
            except sqlite3.Error:
                threads = []
                mandates = []
            auth_cnt = sum(1 for th in threads if th.mode == "authorize")
            obs_cnt = sum(1 for th in threads if th.mode == "observe")
            items.append(
                TicketListItem(
                    ticket_id=t.ticket_id,
                    title=t.title,
                    status=t.status,
                    thread_count=len(threads),
                    authorize_count=auth_cnt,
                    observe_count=obs_cnt,
                    mandate_count=len(mandates),
                    created_at=t.created_at,
                    updated_at=t.updated_at,
                )
            )
        return items, True

    def get_ticket_detail(
        self,
        ticket_id: str,
        *,
        max_events: int = DEFAULT_MAX_EVENTS,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> Optional[TicketDetailSnapshot]:
        """Fetch Ticket metadata, subscriptions, Mandates, collapsed audits, and projection."""
        db_path = self.db_path
        if not db_path.exists():
            return None

        store = TicketStore(db_path=db_path, read_only=True)
        try:
            raw_ticket = store.get_ticket(ticket_id)
        except sqlite3.Error:
            return None
        if raw_ticket is None:
            return None

        ticket = Ticket(
            ticket_id=raw_ticket.ticket_id,
            title=redact_string(raw_ticket.title),
            status=raw_ticket.status,
            created_at=raw_ticket.created_at,
            updated_at=raw_ticket.updated_at,
            metadata=_redact_dict(raw_ticket.metadata),
        )

        try:
            correlation_keys = tuple(
                redact_string(k) for k in store.list_ticket_correlations(ticket.ticket_id)
            )
            threads = tuple(store.list_ticket_threads(ticket.ticket_id))
            raw_mandates = store.list_mandates(ticket_id=ticket.ticket_id, limit=100)
            mandates = tuple(
                Mandate(
                    mandate_id=m.mandate_id,
                    ticket_id=m.ticket_id,
                    granted_by=m.granted_by,
                    trigger_event_id=m.trigger_event_id,
                    thread_key=m.thread_key,
                    route_code=m.route_code,
                    target_pjob=m.target_pjob,
                    scope=_redact_dict(m.scope),
                    created_at=m.created_at,
                )
                for m in raw_mandates
            )
            raw_audits = store.list_execution_audits(
                ticket_id=ticket.ticket_id, latest_only=True, limit=100
            )
            audits = tuple(
                MandateExecutionAudit(
                    id=a.id,
                    mandate_id=a.mandate_id,
                    ticket_id=a.ticket_id,
                    pjob_code=a.pjob_code,
                    execution_id=a.execution_id,
                    status=a.status,
                    created_at=a.created_at,
                    granted_by=a.granted_by,
                    trigger_event_id=a.trigger_event_id,
                    thread_key=a.thread_key,
                    scope=_redact_dict(a.scope),
                )
                for a in raw_audits
            )
        except sqlite3.Error:
            correlation_keys = ()
            threads = ()
            mandates = ()
            audits = ()

        projection_md = ""
        total_events = 0
        included_events = 0
        omitted_events = 0
        truncated = False
        projection_error = ""
        try:
            proj = ThreadProjector(db_path=db_path).project_ticket(
                ticket.ticket_id,
                max_events=max_events,
                max_bytes=max_bytes,
            )
            projection_md = proj.markdown
            total_events = proj.total_events
            included_events = proj.included_events
            omitted_events = proj.omitted_events
            truncated = proj.truncated
        except (ValueError, sqlite3.Error) as exc:
            projection_error = redact_string(str(exc))

        return TicketDetailSnapshot(
            ticket=ticket,
            threads=threads,
            mandates=mandates,
            audits=audits,
            projection_markdown=projection_md,
            projection_total_events=total_events,
            projection_included_events=included_events,
            projection_omitted_events=omitted_events,
            projection_truncated=truncated,
            projection_error=projection_error,
            correlation_keys=correlation_keys,
        )

    # ------------------------------------------------------------------
    # Panel 4: Queue & Live PJobs
    # ------------------------------------------------------------------

    def get_queue_and_jobs_snapshot(
        self,
        *,
        status: Optional[str] = None,
        query: str = "",
        task_limit: int = QUEUE_DEFAULT_LIMIT,
        recent_pjob_limit: int = 30,
        gateway_health: Optional[dict[str, Any]] = None,
    ) -> QueueAndJobsSnapshot:
        """Aggregate dispatch queue stats/tasks, live/recent PJobs, and gateway log tail."""
        db_path = self.db_path
        db_exists = db_path.exists()

        stats = QueueStats()
        raw_tasks: list[DispatchTask] = []
        if db_exists:
            q_store = DispatchQueueStore(db_path=db_path, read_only=True)
            try:
                stats = q_store.get_stats()
                raw_tasks = q_store.list_tasks(status=status, limit=task_limit)
            except (ValueError, sqlite3.Error):
                stats = QueueStats()
                raw_tasks = []

        tasks = [
            DispatchTask(
                id=t.id,
                task_id=t.task_id,
                event_id=t.event_id,
                thread_key=t.thread_key,
                pjob_code=t.pjob_code,
                variables=_redact_dict(t.variables),
                status=t.status,
                attempts=t.attempts,
                max_attempts=t.max_attempts,
                next_attempt_at=t.next_attempt_at,
                pid=t.pid,
                execution_id=t.execution_id,
                last_error=redact_string(t.last_error),
                created_at=t.created_at,
                started_at=t.started_at,
                finished_at=t.finished_at,
                updated_at=t.updated_at,
            )
            for t in raw_tasks
        ]

        q = query.strip().lower()
        if q:
            tasks = [
                t
                for t in tasks
                if q
                in f"{t.task_id} {t.status} {t.pjob_code} {t.thread_key} {t.last_error}".lower()
            ]

        history = ExecutionHistory(read_only=True, zima_home=self.zima_home)
        running_items: list[LivePJobItem] = []
        non_running_items: list[LivePJobItem] = []
        for pjob_code in history.get_all_pjobs():
            for rec in history.list_executions(pjob_code):
                item = self._record_to_live_pjob(rec, fallback_code=pjob_code)
                if (
                    q
                    and q
                    not in (
                        f"{item.pjob_code} {item.execution_id} {item.status} "
                        f"{item.agent} {item.workflow}"
                    ).lower()
                ):
                    continue
                if item.status == "running":
                    running_items.append(item)
                else:
                    non_running_items.append(item)

        running_items.sort(key=lambda r: r.started_at, reverse=True)
        non_running_items.sort(key=lambda r: r.started_at, reverse=True)

        # Always keep all live running PJobs visible at the top, followed by recent finished runs.
        remaining_slots = max(0, recent_pjob_limit - len(running_items))
        merged_pjobs = running_items + non_running_items[:remaining_slots]

        max_concurrency: Optional[int] = None
        if isinstance(gateway_health, dict):
            q_info = gateway_health.get("queue")
            if isinstance(q_info, dict):
                raw_mc = q_info.get("max_concurrency")
                if isinstance(raw_mc, int) and not isinstance(raw_mc, bool):
                    max_concurrency = raw_mc

        gw_logs = tuple(read_redacted_log_tail(self.gateway_log_file, max_lines=50))

        return QueueAndJobsSnapshot(
            db_exists=db_exists,
            stats=stats,
            tasks=tuple(tasks),
            max_concurrency=max_concurrency,
            running_pjobs=tuple(running_items),
            recent_pjobs=tuple(merged_pjobs),
            gateway_log_tail=gw_logs,
        )

    def read_pjob_log_tail(
        self,
        log_path: str | Path | None,
        *,
        max_lines: int = DEFAULT_LOG_TAIL_LINES,
        max_bytes: int = DEFAULT_LOG_TAIL_BYTES,
    ) -> list[str]:
        """Read and redact trailing lines from a PJob log file."""
        return read_redacted_log_tail(log_path, max_lines=max_lines, max_bytes=max_bytes)

    @staticmethod
    def _record_to_live_pjob(rec: dict[str, Any], *, fallback_code: str) -> LivePJobItem:
        raw_pid = rec.get("pid")
        pid = raw_pid if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) else None
        status = str(rec.get("status") or "unknown")
        alive = bool(pid is not None and _is_pid_alive(pid)) if status == "running" else False
        raw_dur = rec.get("duration_seconds")
        duration = (
            float(raw_dur)
            if isinstance(raw_dur, (int, float)) and not isinstance(raw_dur, bool)
            else None
        )
        raw_rc = rec.get("returncode")
        returncode = (
            int(raw_rc) if isinstance(raw_rc, int) and not isinstance(raw_rc, bool) else None
        )
        log_path = str(rec.get("log_path") or "")
        # Never expose raw credentials from log previews or error text.
        stdout_preview = redact_string(str(rec.get("stdout_preview") or ""))
        error_detail = redact_string(str(rec.get("error_detail") or ""))
        # Normalize path separators cleanly when rendering cross-platform.
        if log_path:
            log_path = os.path.normpath(log_path)
        return LivePJobItem(
            pjob_code=str(rec.get("pjob_code") or fallback_code),
            execution_id=str(rec.get("execution_id") or ""),
            status=status,
            pid=pid,
            alive=alive,
            agent=str(rec.get("agent") or ""),
            workflow=str(rec.get("workflow") or ""),
            started_at=str(rec.get("started_at") or ""),
            finished_at=str(rec.get("finished_at") or ""),
            duration_seconds=duration,
            returncode=returncode,
            log_path=log_path,
            stdout_preview=stdout_preview,
            error_detail=error_detail,
        )
