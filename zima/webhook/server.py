"""HTTP server for receiving GitHub webhooks."""

from __future__ import annotations

import ipaddress
import json
import os
import signal
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Callable, ClassVar, Iterator, Optional

from zima import get_version
from zima.webhook.payload import (
    PullRequestLabeledEvent,
    parse_pull_request_labeled,
    should_trigger_review,
    verify_signature,
)

# Maximum request body size accepted by the webhook server (1 MB).
_MAX_CONTENT_LENGTH = 1_048_576

# Window within which duplicate deliveries of the same event are de-duplicated
# (GitHub redelivers on non-2xx and on hook misconfiguration; collapsing those
# avoids double-triggering PJobs for the same PR/SHA).
_DEDUP_WINDOW = 60.0
_REAPER_INTERVAL = 60.0

# Bounded wait for in-flight HTTP handlers to finish during graceful shutdown.
SHUTDOWN_DRAIN_SECONDS = 5.0

# Guards the module-global state below, which is mutated by both the
# request-handler threads (ThreadingHTTPServer) and the reaper daemon thread.
_state_lock = threading.Lock()
# Spawned `zima pjob run` wrapper handles, kept so finished ones can be reaped
# (otherwise the long-running server accumulates zombies, one per trigger).
_spawned_processes: list[subprocess.Popen] = []
# event-key -> last-triggered monotonic time, for delivery de-duplication.
_recent_events: dict[str, float] = {}
# Ensures the reaper daemon thread is started only once per process.
_reaper_started = False


@dataclass
class PjobRoute:
    """A PJob binding for the webhook server.

    ``repo`` is the ``owner/name`` the PJob is bound to. ``None`` means
    "trigger on any repo" (broadcast) — the legacy behavior when the server is
    started without any ``--repo`` options. Case-insensitive comparison is used
    because GitHub owner/repo names are case-insensitive in practice.
    """

    code: str
    repo: Optional[str] = None


def _route_matches(route: PjobRoute, event_repo: str) -> bool:
    """Return True if ``route`` should fire for ``event_repo``.

    Broadcast routes (``repo is None``) always match. Bound routes match
    case-insensitively against the event's repo full_name.
    """
    if route.repo is None:
        return True
    return route.repo.lower() == event_repo.lower()


def _reap_children() -> None:
    """Poll spawned wrapper processes and drop finished ones (prevent zombies).

    Also expires stale de-dup entries. Callers must NOT hold ``_state_lock``.
    """
    with _state_lock:
        remaining: list[subprocess.Popen] = []
        for proc in _spawned_processes:
            try:
                if proc.poll() is None:  # still running -> keep
                    remaining.append(proc)
            except Exception:
                # Never let a bad handle break triggering; just drop it.
                pass
        _spawned_processes[:] = remaining
        now = time.monotonic()
        for key in [k for k, ts in _recent_events.items() if now - ts > _DEDUP_WINDOW]:
            _recent_events.pop(key, None)


def _start_reaper_thread() -> None:
    """Start a daemon thread that periodically reaps finished wrapper processes.

    Idempotent: only one reaper per process even if ``run_server`` is called
    again (tests, restart).
    """
    global _reaper_started
    with _state_lock:
        if _reaper_started:
            return
        _reaper_started = True

    def _loop() -> None:
        while True:
            try:
                _reap_children()
            except Exception:
                pass
            time.sleep(_REAPER_INTERVAL)

    threading.Thread(target=_loop, daemon=True, name="zima-webhook-reaper").start()


def _dup_key(event: PullRequestLabeledEvent, code: str) -> str:
    return f"{event.repo}#{event.pr_number}#{event.head_sha}#{code}"


def _is_duplicate(event: PullRequestLabeledEvent, code: str) -> bool:
    """Peek whether this (event, pjob) was triggered within the dedup window."""
    with _state_lock:
        last = _recent_events.get(_dup_key(event, code))
        return last is not None and time.monotonic() - last < _DEDUP_WINDOW


def _mark_seen(event: PullRequestLabeledEvent, code: str) -> None:
    """Record that this (event, pjob) has been handled (for future de-duplication)."""
    with _state_lock:
        _recent_events[_dup_key(event, code)] = time.monotonic()


def trigger_pjobs(event: PullRequestLabeledEvent, routes: list[PjobRoute]) -> dict[str, str]:
    """Trigger configured PJobs for a labeled event, routed by repo.

    Only routes whose ``repo`` matches ``event.repo`` (broadcast routes always
    match) are considered. Returns a mapping from triggered PJob code to a
    status string (``"ok"``, ``"duplicate"``, or an error message). Failures are
    logged to stderr so they remain observable while the HTTP handler still
    returns 200 to GitHub to avoid retry storms.

    When the server is in routing mode (every route has a ``repo``) and none of
    them match the event's repo, nothing is triggered and a single notice is
    logged — this is the "ignore unknown repos" behavior that lets one server
    instance serve many repos without cross-triggering.
    """
    # Opportunistic reap: collect finished wrapper handles before spawning more.
    _reap_children()
    statuses: dict[str, str] = {}
    matched = False
    for route in routes:
        if not _route_matches(route, event.repo):
            continue
        matched = True
        code = route.code
        # De-dup per (event, pjob_code): a transient spawn failure leaves the
        # code unmarked, so a re-delivery / re-label re-runs only that code.
        if _is_duplicate(event, code):
            statuses[code] = "duplicate"
            continue
        args = [
            sys.executable,
            "-m",
            "zima",
            "pjob",
            "run",
            code,
            f"--set-var=repo={event.repo}",
            # pr_number is the consumed name; bare pr kept during the
            # compatibility window so user templates with {{ pr }} still
            # render under webhook triggers (renamed in #158).
            f"--set-var=pr_number={event.pr_number}",
            f"--set-var=pr={event.pr_number}",
            f"--set-var=head_sha={event.head_sha}",
        ]
        try:
            # Detach the spawned PJob so it survives the webhook request cycle,
            # matching the detachment pattern used by the daemon/pjob runners.
            popen_kwargs: dict = {
                "stdin": subprocess.DEVNULL,
                "stdout": subprocess.DEVNULL,
                "stderr": subprocess.DEVNULL,
            }
            if sys.platform == "win32":
                popen_kwargs["creationflags"] = (
                    subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
                )
            else:
                popen_kwargs["start_new_session"] = True
            proc = subprocess.Popen(args, **popen_kwargs)
            # Keep the handle so the reaper can poll/reap it once the wrapper
            # exits (the wrapper returns immediately after spawning background_runner).
            with _state_lock:
                _spawned_processes.append(proc)
            statuses[code] = "ok"
            # Mark only this (event, code) as handled, after a successful spawn.
            _mark_seen(event, code)
        except (FileNotFoundError, OSError) as exc:
            statuses[code] = f"error: {exc}"
            print(
                f"[webhook] failed to spawn zima for pjob {code}: {exc}",
                file=sys.stderr,
            )
    # Routing mode + zero matches: ignore the event but leave a trace so
    # operators can see why a known repo's event triggered nothing.
    if routes and not matched:
        print(
            f"[webhook] event repo {event.repo} matched no --pjob binding; ignored",
            file=sys.stderr,
        )
    return statuses


def _is_loopback_address(host: Optional[str]) -> bool:
    """Return True iff ``host`` is a loopback IP address (fail-closed)."""
    if not host or not isinstance(host, str):
        return False
    cleaned = host.split("%", 1)[0].strip()
    try:
        addr = ipaddress.ip_address(cleaned)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        return addr.ipv4_mapped.is_loopback
    return addr.is_loopback


def _default_smee_status() -> dict:
    return {
        "enabled": False,
        "status": "disabled",
        "last_activity_age_seconds": None,
    }


class _InFlightTracker:
    """Track active request handlers so graceful shutdown can drain them."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._count = 0

    @contextmanager
    def track(self) -> Iterator[None]:
        with self._cond:
            self._count += 1
        try:
            yield
        finally:
            with self._cond:
                self._count -= 1
                if self._count == 0:
                    self._cond.notify_all()

    def wait_empty(self, timeout: float) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._count > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(timeout=remaining)
            return True


class WebhookRequestHandler(BaseHTTPRequestHandler):
    """Handle GitHub webhook POST requests and local HTTP control plane."""

    pjob_routes: ClassVar[Optional[list[PjobRoute]]] = None
    secret: ClassVar[Optional[str]] = None
    skip_draft: ClassVar[bool] = True
    on_event: ClassVar[Optional[Callable[[PullRequestLabeledEvent], None]]] = None
    started_at: ClassVar[float] = 0.0
    smee_status: ClassVar[Optional[Callable[[], dict]]] = None
    on_shutdown: ClassVar[Optional[Callable[[], None]]] = None
    in_flight: ClassVar[Optional[_InFlightTracker]] = None
    shutdown_triggered: ClassVar[Optional[threading.Event]] = None

    def log_message(self, format: str, *args) -> None:
        """Suppress default logging."""
        pass

    def _send_json(self, status: int, body: dict) -> None:
        encoded = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)
        self.wfile.flush()

    def _trigger_shutdown(self) -> None:
        """Trigger server shutdown idempotently without blocking the request thread."""
        if self.on_shutdown is not None:
            self.on_shutdown()
            return
        gate = self.shutdown_triggered
        if gate is not None:
            if gate.is_set():
                return
            gate.set()
        threading.Thread(
            target=self.server.shutdown,
            daemon=True,
            name="zima-webhook-shutdown",
        ).start()

    def do_GET(self) -> None:  # noqa: N802
        if self.path != "/health":
            self._send_json(404, {"error": "not found"})
            return

        uptime = (
            round(max(0.0, time.monotonic() - self.started_at), 3) if self.started_at > 0 else 0.0
        )
        if self.smee_status is not None:
            try:
                smee_info = self.smee_status()
            except Exception:  # noqa: BLE001 - /health must stay resilient
                smee_info = {
                    "enabled": True,
                    "status": "unknown",
                    "last_activity_age_seconds": None,
                }
        else:
            smee_info = _default_smee_status()

        self._send_json(
            200,
            {
                "status": "ok",
                "pid": os.getpid(),
                "version": get_version(),
                "uptime_seconds": uptime,
                "routes_count": len(self.pjob_routes or []),
                "smee": smee_info,
            },
        )

    def do_POST(self) -> None:  # noqa: N802
        if self.path == "/shutdown":
            tracker = self.in_flight
            if tracker is not None:
                with tracker.track():
                    self._handle_shutdown_post()
            else:
                self._handle_shutdown_post()
            return

        if self.path != "/webhook":
            self._send_json(404, {"error": "not found"})
            return

        tracker = self.in_flight
        if tracker is not None:
            with tracker.track():
                self._handle_webhook_post()
        else:
            self._handle_webhook_post()

    def _handle_shutdown_post(self) -> None:
        client_ip = self.client_address[0] if self.client_address else None
        if not _is_loopback_address(client_ip):
            self._send_json(403, {"error": "forbidden"})
            return
        self._send_json(200, {"status": "shutting_down"})
        self._trigger_shutdown()

    def _handle_webhook_post(self) -> None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except (ValueError, TypeError):
            self._send_json(400, {"error": "invalid content-length"})
            return

        # Reject negative Content-Length (a crafted "-1" would otherwise bypass
        # the upper-bound guard and make rfile.read(-1) block until EOF).
        if content_length < 0:
            self._send_json(400, {"error": "invalid content-length"})
            return
        if content_length > _MAX_CONTENT_LENGTH:
            self._send_json(413, {"error": "payload too large"})
            return

        payload = self.rfile.read(content_length)

        if self.secret:
            signature = self.headers.get("X-Hub-Signature-256", "")
            if not verify_signature(payload, signature, self.secret):
                self._send_json(400, {"error": "invalid signature"})
                return

        try:
            data = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(400, {"error": "invalid json"})
            return

        # Top-level guard: any failure in parsing/triggering must still return
        # 200 to GitHub (avoid retry storms); surface the error in the body/log.
        try:
            event = parse_pull_request_labeled(data)
            if event is None:
                self._send_json(200, {"ignored": True})
                return
            if not should_trigger_review(event, skip_draft=self.skip_draft):
                self._send_json(200, {"ignored": True, "reason": "filters not met"})
                return
            if self.on_event:
                self.on_event(event)
            routes = self.pjob_routes or []
            statuses = trigger_pjobs(event, routes)
            body: dict = {"triggered": list(statuses.keys())}
            if statuses:
                body["statuses"] = statuses
            self._send_json(200, body)
        except Exception as exc:  # noqa: BLE001 - never 500 to GitHub
            print(f"[webhook] error handling delivery: {exc}", file=sys.stderr)
            self._send_json(200, {"error": "internal error"})


def make_handler(
    routes: list[PjobRoute],
    secret: Optional[str] = None,
    skip_draft: bool = True,
    on_event: Optional[Callable[[PullRequestLabeledEvent], None]] = None,
    started_at: Optional[float] = None,
    smee_status: Optional[Callable[[], dict]] = None,
    on_shutdown: Optional[Callable[[], None]] = None,
    in_flight: Optional[_InFlightTracker] = None,
) -> type[BaseHTTPRequestHandler]:
    """Create a BaseHTTPRequestHandler subclass configured for zima webhooks."""
    return type(
        "ConfiguredWebhookHandler",
        (WebhookRequestHandler,),
        {
            "pjob_routes": list(routes),
            "secret": secret,
            "skip_draft": skip_draft,
            "on_event": on_event,
            "started_at": time.monotonic() if started_at is None else started_at,
            "smee_status": smee_status,
            "on_shutdown": on_shutdown,
            "in_flight": in_flight,
            "shutdown_triggered": threading.Event(),
        },
    )


def run_server(
    port: int,
    routes: list[PjobRoute],
    secret: Optional[str] = None,
    skip_draft: bool = True,
    on_listening: Optional[Callable[[], None]] = None,
    smee_status: Optional[Callable[[], dict]] = None,
) -> None:
    """Run the webhook HTTP server with graceful SIGTERM and /shutdown handling.

    ``on_listening`` (if given) is invoked after the listening socket is bound
    but before serving begins, so callers can start dependents (e.g. the smee
    forwarder) that must not race the bind.
    """
    stop_event = threading.Event()
    server_closed = threading.Event()
    in_flight = _InFlightTracker()

    handler = make_handler(
        routes=routes,
        secret=secret,
        skip_draft=skip_draft,
        started_at=time.monotonic(),
        smee_status=smee_status,
        on_shutdown=stop_event.set,
        in_flight=in_flight,
    )
    _start_reaper_thread()
    # ThreadingHTTPServer so a slow/malformed delivery can't block the single
    # worker and stall the whole pipeline.
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)

    def _watch_stop() -> None:
        stop_event.wait()
        if not server_closed.is_set():
            server.shutdown()

    watcher = threading.Thread(
        target=_watch_stop, daemon=True, name="zima-webhook-shutdown-watcher"
    )

    prev_sigterm = None
    sigterm_installed = False
    if hasattr(signal, "SIGTERM") and threading.current_thread() is threading.main_thread():

        def _handle_sigterm(signum, frame) -> None:
            # Signal handlers must never call server.shutdown() directly on the
            # main thread (deadlock); setting stop_event wakes the watcher thread.
            stop_event.set()

        prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
        sigterm_installed = True

    try:
        if on_listening is not None:
            on_listening()
        if not stop_event.is_set():
            watcher.start()
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server_closed.set()
        stop_event.set()
        in_flight.wait_empty(SHUTDOWN_DRAIN_SECONDS)
        server.server_close()
        if sigterm_installed:
            signal.signal(signal.SIGTERM, prev_sigterm)
        if watcher.is_alive():
            watcher.join(timeout=1.0)
