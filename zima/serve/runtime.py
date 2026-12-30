"""In-process gateway runtime combining Webhook HTTP, smee, and DaemonScheduler (#312)."""

from __future__ import annotations

import ipaddress
import json
import os
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlparse

from zima.config.manager import ConfigManager
from zima.core.daemon_scheduler import DaemonScheduler
from zima.events.ledger import EventLedger, get_events_db_path
from zima.models.route import RouteConfig
from zima.models.schedule import ScheduleConfig
from zima.models.source import SourceConfig
from zima.plugins.push_source import resolve_installed_pull_spec
from zima.queue.dispatcher import DispatchWorker
from zima.queue.store import MAX_CONCURRENCY_LIMIT, DispatchQueueStore
from zima.router.audit import RouteAuditStore
from zima.router.engine import (
    RouteEngine,
    compile_legacy_pjob_routes,
    load_routes_from_config,
)
from zima.serve.poller import PollingManager, load_poll_sources
from zima.sources.cursor_store import SourceCursorStore
from zima.sources.exceptions import SourceNotFoundError, SourceProtocolError
from zima.sources.registry import get_default_polling_registry
from zima.tickets.store import TicketStore
from zima.utils import get_zima_home, validate_code_with_error
from zima.webhook.payload import is_valid_repo
from zima.webhook.server import PjobRoute, _is_loopback_address, run_server
from zima.webhook.smee import reset_smee_state, run_smee_client

_ALLOWED_SMEE_HOSTS = {"smee.io"}


@dataclass
class GatewayConfig:
    """Configuration for a unified ``zima serve`` gateway instance."""

    port: int = 8765
    host: str = "127.0.0.1"
    routes: list[PjobRoute] = field(default_factory=list)
    route_codes: list[str] = field(default_factory=list)
    poll_sources: list[str] = field(default_factory=list)
    secret: Optional[str] = None
    allow_no_secret: bool = False
    skip_draft: bool = True
    smee_url: Optional[str] = None
    schedule: Optional[str] = None
    pid_file: Optional[Path] = None
    max_concurrency: Optional[int] = None

    @property
    def webhook_enabled(self) -> bool:
        """Return True when at least one legacy --pjob or declarative --route is configured."""
        return bool(self.routes or self.route_codes)

    @property
    def poll_sources_enabled(self) -> bool:
        """Return True when at least one Pull --poll-source is configured."""
        return bool(self.poll_sources)

    @property
    def total_routes_count(self) -> int:
        """Total configured webhook routes (legacy --pjob + declarative --route)."""
        return len(self.routes) + len(self.route_codes)


def validate_bind_host(host: str) -> tuple[bool, bool, str]:
    """Validate a gateway bind host and report ``(is_valid, is_loopback, error)``.

    Accepts ``localhost`` and valid IPv4 addresses (e.g. ``127.0.0.1`` or
    ``0.0.0.0`` for container port-publishing). Rejects empty strings,
    hostnames, and unsupported IPv6 literals fail-closed.
    """
    if not isinstance(host, str) or not host or any(ch.isspace() for ch in host):
        return False, False, "must be 'localhost' or a valid IPv4 address (e.g. 127.0.0.1, 0.0.0.0)"
    if host.lower() == "localhost":
        return True, True, ""
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False, False, "must be 'localhost' or a valid IPv4 address (e.g. 127.0.0.1, 0.0.0.0)"
    if not isinstance(addr, ipaddress.IPv4Address):
        return (
            False,
            False,
            "only IPv4 addresses (e.g. 127.0.0.1, 0.0.0.0) or 'localhost' are supported",
        )
    return True, addr.is_loopback, ""


def validate_smee_url(url: str) -> tuple[bool, str]:
    """Validate that ``url`` is an https smee.io URL (SSRF guard)."""
    parsed = urlparse(url)
    if parsed.scheme != "https":
        return False, "must be an https:// URL"
    if parsed.hostname not in _ALLOWED_SMEE_HOSTS:
        return False, f"must point at smee.io (got {parsed.hostname or 'no host'})"
    return True, ""


def build_routes(pjobs: list[str], repos: list[str]) -> tuple[list[PjobRoute], list[str]]:
    """Build validated PJob routes from paired ``--pjob`` and ``--repo`` options."""
    errors: list[str] = []
    if repos and not pjobs:
        errors.append("--repo requires at least one --pjob")
        return [], errors

    for code in pjobs:
        is_valid, err = validate_code_with_error(code)
        if not is_valid:
            errors.append(f"Invalid PJob code '{code}': {err}")

    if repos:
        if len(repos) != len(pjobs):
            errors.append(
                f"--repo count ({len(repos)}) must equal --pjob count ({len(pjobs)}): "
                "they are paired in order. Drop all --repo to keep broadcast mode."
            )
            return [], errors
        for value in repos:
            if not is_valid_repo(value):
                errors.append(
                    f"Invalid --repo '{value}': expected 'owner/name' "
                    "(letters, digits, '.', '_', '-' only)."
                )
        if errors:
            return [], errors
        return [PjobRoute(code=code, repo=bound) for code, bound in zip(pjobs, repos)], []

    if errors:
        return [], errors
    return [PjobRoute(code=code) for code in pjobs], []


def validate_gateway_config(
    cfg: GatewayConfig,
    *,
    config_store: Optional[ConfigManager] = None,
) -> list[str]:
    """Validate a :class:`GatewayConfig` fail-closed before starting any server or child."""
    errors: list[str] = []

    if isinstance(cfg.port, bool) or not isinstance(cfg.port, int) or not (1 <= cfg.port <= 65535):
        errors.append(f"Invalid --port '{cfg.port}': expected an integer between 1 and 65535")

    host_valid, host_is_loopback, host_err = validate_bind_host(cfg.host)
    if not host_valid:
        errors.append(f"Invalid --host '{cfg.host}': {host_err}")
    elif not host_is_loopback and cfg.allow_no_secret:
        errors.append(
            "--allow-no-secret is only permitted on loopback hosts (e.g. 127.0.0.1); "
            "set ZIMA_WEBHOOK_SECRET when binding to a non-loopback address."
        )

    if cfg.max_concurrency is not None:
        if (
            isinstance(cfg.max_concurrency, bool)
            or not isinstance(cfg.max_concurrency, int)
            or not (1 <= cfg.max_concurrency <= MAX_CONCURRENCY_LIMIT)
        ):
            errors.append(
                f"Invalid --max-concurrency '{cfg.max_concurrency}': "
                f"expected an integer between 1 and {MAX_CONCURRENCY_LIMIT}"
            )

    if not cfg.webhook_enabled and not cfg.schedule and not cfg.poll_sources_enabled:
        errors.append("At least one of --pjob, --route, --poll-source, or --schedule is required")

    for route in cfg.routes:
        is_valid, err = validate_code_with_error(route.code)
        if not is_valid:
            errors.append(f"Invalid PJob code '{route.code}': {err}")
        if route.repo is not None and not is_valid_repo(route.repo):
            errors.append(
                f"Invalid --repo '{route.repo}': expected 'owner/name' "
                "(letters, digits, '.', '_', '-' only)."
            )

    if cfg.route_codes:
        store = config_store if config_store is not None else ConfigManager()
        for r_code in cfg.route_codes:
            is_valid, err = validate_code_with_error(r_code)
            if not is_valid:
                errors.append(f"Invalid --route code '{r_code}': {err}")
            elif not store.config_exists("route", r_code):
                errors.append(f"Route '{r_code}' not found")
            else:
                try:
                    route_cfg = RouteConfig.from_dict(store.load_config("route", r_code))
                    for r_err in route_cfg.validate():
                        errors.append(f"Route '{r_code}': {r_err}")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"Failed to load route '{r_code}': {exc}")

    if cfg.poll_sources:
        store = config_store if config_store is not None else ConfigManager()
        polling_reg = get_default_polling_registry()
        seen_poll: set[str] = set()
        for s_code in cfg.poll_sources:
            is_valid, err = validate_code_with_error(s_code)
            if not is_valid:
                errors.append(f"Invalid --poll-source code '{s_code}': {err}")
                continue
            norm_code = s_code.strip().lower()
            if norm_code in seen_poll:
                errors.append(f"Duplicate --poll-source '{s_code}'")
                continue
            seen_poll.add(norm_code)
            if not store.config_exists("source", s_code):
                errors.append(f"Source '{s_code}' not found")
            else:
                try:
                    src_cfg = SourceConfig.from_dict(store.load_config("source", s_code))
                    s_errs = src_cfg.validate()
                    for s_err in s_errs:
                        errors.append(f"Source '{s_code}': {s_err}")
                    if not s_errs and src_cfg.driver.strip().lower() == "plugin":
                        plugin_name = src_cfg.plugin.strip()
                        try:
                            polling_reg.get(plugin_name)
                        except SourceNotFoundError as reg_exc:
                            try:
                                spec = resolve_installed_pull_spec(plugin_name)
                            except SourceProtocolError as proto_exc:
                                errors.append(f"Source '{s_code}': {proto_exc}")
                            else:
                                if spec is None:
                                    errors.append(f"Source '{s_code}': {reg_exc}")
                                elif src_cfg.cwd:
                                    errors.append(
                                        f"Source '{s_code}': spec.cwd cannot be set when using "
                                        f"installed plugin '{plugin_name}'"
                                    )
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"Failed to load source '{s_code}': {exc}")

    if cfg.smee_url:
        if not cfg.webhook_enabled:
            errors.append("--smee-url requires at least one --pjob or --route")
        ok, serr = validate_smee_url(cfg.smee_url)
        if not ok:
            errors.append(f"Invalid --smee-url: {serr}")
        if not cfg.secret:
            errors.append(
                "--smee-url requires --secret (or ZIMA_WEBHOOK_SECRET): "
                "smee.io channels are publicly readable, so without a secret anyone "
                "who discovers the channel URL can forge events."
            )

    if cfg.webhook_enabled and not cfg.secret and not cfg.allow_no_secret:
        errors.append(
            "A webhook secret is required when --pjob or --route is enabled (set --secret or the "
            "ZIMA_WEBHOOK_SECRET env var). Pass --allow-no-secret only for local loopback testing."
        )

    if cfg.schedule is not None:
        is_valid, err = validate_code_with_error(cfg.schedule)
        if not is_valid:
            errors.append(f"Invalid schedule code '{cfg.schedule}': {err}")
        else:
            store = config_store if config_store is not None else ConfigManager()
            if not store.config_exists("schedule", cfg.schedule):
                errors.append(f"Schedule '{cfg.schedule}' not found")
            else:
                try:
                    data = store.load_config("schedule", cfg.schedule)
                    schedule_cfg = ScheduleConfig.from_dict(data)
                    sched_errors = schedule_cfg.validate(resolve_refs=True, config_store=store)
                    for item in sched_errors:
                        errors.append(f"Schedule '{cfg.schedule}': {item}")
                except Exception as exc:  # noqa: BLE001 - surface config load error cleanly
                    errors.append(f"Failed to load schedule '{cfg.schedule}': {exc}")

    return errors


def read_pid_file(path: Path) -> Optional[dict[str, Any]]:
    """Read and validate a gateway PID metadata JSON file; return None if missing or corrupt."""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    port = raw.get("port")
    host = raw.get("host", "127.0.0.1")
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if isinstance(port, bool) or not isinstance(port, int) or not (1 <= port <= 65535):
        return None
    if not isinstance(host, str) or (
        host.lower() != "localhost" and not _is_loopback_address(host)
    ):
        return None
    return {
        **raw,
        "pid": pid,
        "host": host,
        "port": port,
    }


def write_pid_file_atomic(path: Path, data: dict[str, Any]) -> None:
    """Atomically write PID metadata JSON via same-directory temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.tmp"
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


def remove_pid_file_if_owned(path: Path, owner_pid: Optional[int]) -> bool:
    """Remove ``path`` only when it is corrupt or its recorded PID matches ``owner_pid``.

    Prevents an exiting older gateway process from deleting the PID file written
    by a newly restarted gateway instance.
    """
    if not path.exists():
        return False
    current = read_pid_file(path)
    if current is None or owner_pid is None or current.get("pid") == owner_pid:
        try:
            path.unlink(missing_ok=True)
            return True
        except OSError:
            return False
    return False


def _run_smee_forwarder(
    smee_url: str,
    target_url: str,
    secret: Optional[str],
    stop_event: threading.Event,
) -> None:
    """Run the smee forwarder until ``stop_event`` is set, restarting on transient crashes."""
    while not stop_event.is_set():
        try:
            run_smee_client(smee_url, target_url, secret)
        except KeyboardInterrupt:
            break
        except Exception as exc:  # noqa: BLE001 - restart instead of dying
            if stop_event.is_set():
                break
            print(f"[smee] forwarder crashed ({exc}); restarting", file=sys.stderr)
            stop_event.wait(timeout=1.0)
            continue
        if stop_event.is_set():
            break
        print("[smee] forwarder returned unexpectedly; restarting", file=sys.stderr)
        stop_event.wait(timeout=1.0)


def _schedule_snapshot(
    scheduler: Optional[DaemonScheduler], schedule_code: Optional[str]
) -> dict[str, Any]:
    """Return a JSON-safe snapshot of the hosted DaemonScheduler state."""
    if schedule_code is None:
        return {
            "enabled": False,
            "code": None,
            "running": False,
            "current_cycle": None,
            "current_stage": None,
            "active_pjobs": [],
        }
    if scheduler is None:
        return {
            "enabled": True,
            "code": schedule_code,
            "running": False,
            "current_cycle": None,
            "current_stage": None,
            "active_pjobs": [],
        }
    with scheduler._lock:
        return {
            "enabled": True,
            "code": schedule_code,
            "running": bool(scheduler.running),
            "current_cycle": scheduler.current_cycle,
            "current_stage": scheduler.current_stage,
            "active_pjobs": list(scheduler.active_pjobs.keys()),
        }


def run_gateway(
    cfg: GatewayConfig,
    *,
    config_store: Optional[ConfigManager] = None,
    on_ready: Optional[Callable[[], None]] = None,
) -> None:
    """Run the unified Zima gateway in the current process until stopped.

    Hosts the HTTP control plane (``/health``, ``/shutdown``), optional webhook
    receiver (``/webhook``) and smee forwarder, and optional 32-cycle
    ``DaemonScheduler`` thread. Exits cleanly on ``SIGTERM``, ``SIGINT``, or
    ``POST /shutdown``.
    """
    store = config_store if config_store is not None else ConfigManager()
    errors = validate_gateway_config(cfg, config_store=store)
    if errors:
        raise ValueError("; ".join(errors))

    scheduler: Optional[DaemonScheduler] = None
    scheduler_thread: Optional[threading.Thread] = None
    if cfg.schedule is not None:
        schedule_data = store.load_config("schedule", cfg.schedule)
        schedule_cfg = ScheduleConfig.from_dict(schedule_data)
        scheduler_dir = get_zima_home() / "serve" / "scheduler"
        scheduler = DaemonScheduler(schedule_cfg, scheduler_dir)

    dispatcher: Optional[DispatchWorker] = None
    if (cfg.webhook_enabled or cfg.poll_sources_enabled) and cfg.max_concurrency is not None:
        dispatcher = DispatchWorker(
            DispatchQueueStore(),
            max_concurrency=cfg.max_concurrency,
        )

    route_engine: Optional[RouteEngine] = None
    if cfg.route_codes:
        declarative = load_routes_from_config(store, codes=cfg.route_codes)
        legacy_compiled = compile_legacy_pjob_routes(cfg.routes)
        route_engine = RouteEngine(declarative + legacy_compiled)

    stop_event = threading.Event()
    smee_state = reset_smee_state(enabled=bool(cfg.smee_url))

    shared_ledger: Optional[EventLedger] = None
    shared_audit_store: Optional[RouteAuditStore] = None
    shared_ticket_store: Optional[TicketStore] = None
    poller_manager: Optional[PollingManager] = None
    if cfg.poll_sources_enabled:
        db_path = get_events_db_path()
        shared_ledger = EventLedger(db_path=db_path)
        shared_audit_store = RouteAuditStore(db_path=db_path)
        shared_ticket_store = TicketStore(db_path=db_path)
        loaded_sources = load_poll_sources(store, codes=cfg.poll_sources)
        poller_manager = PollingManager(
            loaded_sources,
            db_path=db_path,
            event_ledger=shared_ledger,
            cursor_store=SourceCursorStore(db_path=db_path),
            route_engine=route_engine,
            route_audit_store=shared_audit_store,
            ticket_store=shared_ticket_store,
            dispatcher=dispatcher,
            stop_event=stop_event,
        )

    def _health_extra() -> dict[str, Any]:
        extra: dict[str, Any] = {
            "service": "zima-serve",
            "webhook_enabled": cfg.webhook_enabled,
            "poll_sources_enabled": cfg.poll_sources_enabled,
            "schedule": _schedule_snapshot(scheduler, cfg.schedule),
        }
        if dispatcher is not None:
            extra["queue"] = dispatcher.snapshot()
        if poller_manager is not None:
            extra["pollers"] = poller_manager.snapshot()
        return extra

    bind_host = "127.0.0.1" if cfg.host.lower() == "localhost" else cfg.host
    loopback_target = "127.0.0.1" if bind_host == "0.0.0.0" else bind_host

    def _on_listening() -> None:
        nonlocal scheduler_thread
        if dispatcher is not None:
            dispatcher.start()
        if poller_manager is not None:
            poller_manager.start()
        if cfg.smee_url:
            target_url = f"http://{loopback_target}:{cfg.port}/webhook"
            threading.Thread(
                target=_run_smee_forwarder,
                args=(cfg.smee_url, target_url, cfg.secret, stop_event),
                daemon=True,
                name="zima-serve-smee",
            ).start()
        if scheduler is not None:
            scheduler_thread = threading.Thread(
                target=scheduler.run,
                kwargs={"stop_check": stop_event.is_set},
                daemon=True,
                name="zima-serve-scheduler",
            )
            scheduler_thread.start()
        if cfg.pid_file is not None:
            write_pid_file_atomic(
                cfg.pid_file,
                {
                    "pid": os.getpid(),
                    "host": loopback_target,
                    "port": cfg.port,
                    "started_at": datetime.now(timezone.utc).astimezone().isoformat(),
                    "webhook_enabled": cfg.webhook_enabled,
                    "poll_sources": list(cfg.poll_sources),
                    "schedule": cfg.schedule,
                },
            )
        if on_ready is not None:
            on_ready()

    try:
        run_server(
            port=cfg.port,
            host=bind_host,
            routes=cfg.routes,
            secret=cfg.secret,
            skip_draft=cfg.skip_draft,
            on_listening=_on_listening,
            smee_status=smee_state.snapshot,
            webhook_enabled=cfg.webhook_enabled,
            health_extra=_health_extra,
            stop_event=stop_event,
            event_ledger=shared_ledger,
            dispatcher=dispatcher,
            route_engine=route_engine,
            route_audit_store=shared_audit_store,
            ticket_store=shared_ticket_store,
        )
    finally:
        stop_event.set()
        if poller_manager is not None:
            try:
                poller_manager.stop(timeout=5.0)
            except Exception as exc:  # noqa: BLE001 - ensure cleanup finishes
                print(f"[serve] error stopping polling manager: {exc}", file=sys.stderr)
        if dispatcher is not None:
            try:
                dispatcher.stop()
            except Exception as exc:  # noqa: BLE001 - ensure cleanup finishes
                print(f"[serve] error stopping dispatch worker: {exc}", file=sys.stderr)
        if scheduler is not None:
            scheduler.running = False
            try:
                scheduler.stop()
            except Exception as exc:  # noqa: BLE001 - ensure cleanup finishes
                print(f"[serve] error stopping scheduler: {exc}", file=sys.stderr)
        if scheduler_thread is not None and scheduler_thread.is_alive():
            scheduler_thread.join(timeout=5.0)
        if scheduler is not None and (scheduler._timers or scheduler.active_pjobs):
            try:
                scheduler.stop()
            except Exception as exc:  # noqa: BLE001
                print(f"[serve] error finalizing scheduler shutdown: {exc}", file=sys.stderr)
        if cfg.pid_file is not None:
            remove_pid_file_if_owned(cfg.pid_file, os.getpid())
