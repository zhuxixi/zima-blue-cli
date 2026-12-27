"""Read-only Textual TUI application for Zima observation & debugging (`zima ui`, #348)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from rich.text import Text
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.css.query import NoMatches
from textual.widgets import DataTable, Footer, Header, Input, Static, TabbedContent, TabPane
from textual.worker import get_current_worker

from zima.observe.formatters import format_duration
from zima.observe.models import (
    DispatchTask,
    EventFilter,
    EventSummary,
    GatewaySnapshot,
    LivePJobItem,
    QueueAndJobsSnapshot,
    RouteDebugResult,
    TicketDetailSnapshot,
    TicketListItem,
)
from zima.observe.service import ReadOnlyObserver, filter_events, parse_event_filter_query
from zima.tui.render import (
    render_gateway_overview,
    render_pjob_log_detail,
    render_queue_summary,
    render_route_debug_detail,
    render_route_debug_empty,
    render_status_bar,
    render_ticket_detail,
    render_ticket_empty,
)

TAB_ID_BY_NAME: dict[str, str] = {
    "gateway": "tab-gateway",
    "events": "tab-events",
    "tickets": "tab-tickets",
    "queue": "tab-queue",
}
VALID_TABS: tuple[str, ...] = tuple(TAB_ID_BY_NAME.keys())


@dataclass(frozen=True)
class _FilterSnapshot:
    """Immutable snapshot of interactive filters captured on the UI thread."""

    events: str
    tickets: str
    queue: str
    generation: int


@dataclass(frozen=True)
class _RefreshBundle:
    """Snapshot bundle collected on refresh."""

    gateway: GatewaySnapshot
    events: list[EventSummary]
    events_db_exists: bool
    tickets: list[TicketListItem]
    tickets_db_exists: bool
    queue_jobs: QueueAndJobsSnapshot
    refreshed_at: str
    generation: int


class ZimaObserveApp(App[None]):
    """Strictly read-only Textual TUI for observing Zima gateway, routes, tickets, and queue."""

    TITLE = "Zima Blue CLI — Read-Only Observation Console"
    SUB_TITLE = "SSH-Friendly Diagnostics (Zero Write Side Effects)"

    DEFAULT_CSS = """
    Screen {
        layout: vertical;
    }

    #status-bar {
        height: 1;
        background: $panel;
        padding: 0 1;
    }

    TabbedContent {
        height: 1fr;
    }

    ContentSwitcher {
        height: 1fr;
    }

    TabPane {
        padding: 0 1;
        height: 1fr;
    }

    .filter-input {
        height: 3;
        margin-bottom: 1;
    }

    .split-row {
        height: 1fr;
    }

    .left-pane {
        width: 48%;
        height: 1fr;
        margin-right: 1;
    }

    .right-pane {
        width: 52%;
        height: 1fr;
        border: round $primary-darken-2;
        padding: 0 1;
    }

    #gateway-overview-scroll {
        height: auto;
        max-height: 14;
        border: round $primary-darken-2;
        padding: 0 1;
        margin-bottom: 1;
    }

    #sources-section-title {
        height: 1;
        margin-bottom: 0;
    }

    #sources-table {
        height: 1fr;
    }

    #events-table, #tickets-table {
        height: 1fr;
    }

    #queue-summary-box {
        height: auto;
        border: round $primary-darken-2;
        padding: 0 1;
        margin-bottom: 1;
    }

    .sub-table-title {
        height: 1;
    }

    #queue-tasks-table, #pjobs-table {
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("1", "switch_tab('gateway')", "1:Gateway", show=True),
        Binding("2", "switch_tab('events')", "2:Events", show=True),
        Binding("3", "switch_tab('tickets')", "3:Tickets", show=True),
        Binding("4", "switch_tab('queue')", "4:Queue", show=True),
        Binding("j", "cursor_down", "Down", show=False),
        Binding("k", "cursor_up", "Up", show=False),
        Binding("slash", "focus_filter", "/:Filter", show=True),
        Binding("c", "clear_filter", "c:Clear", show=True),
        Binding("t", "toggle_ticket_view", "t:Proj View", show=True),
        Binding("r", "refresh_now", "r:Refresh", show=True),
        Binding("p", "toggle_pause", "p:Pause", show=True),
        Binding("escape", "escape_filter", "Esc", show=False),
        Binding("q", "quit", "q:Quit", show=True),
    ]

    def __init__(
        self,
        observer: ReadOnlyObserver,
        *,
        refresh_interval: float = 2.0,
        initial_tab: str = "gateway",
        auto_refresh: bool = True,
    ) -> None:
        super().__init__()
        self._observer = observer
        self._refresh_interval = max(0.0, float(refresh_interval))
        self._initial_tab_id = TAB_ID_BY_NAME.get(initial_tab.strip().lower(), "tab-gateway")
        self._auto_refresh = auto_refresh
        self._paused = False

        # In-memory view state (strictly read-only)
        self._events_filter_raw: str = ""
        self._tickets_filter_raw: str = ""
        self._queue_filter_raw: str = ""
        self._filter_generation: int = 0
        self._ticket_view_mode: str = "combined"  # "combined" | "projection"

        self._last_gateway: Optional[GatewaySnapshot] = None
        self._last_refreshed_at: str = ""

        self._all_events: list[EventSummary] = []
        self._events: list[EventSummary] = []
        self._events_db_exists: bool = False
        self._selected_event_id: Optional[str] = None
        self._last_route_debug: Optional[RouteDebugResult] = None

        self._all_tickets: list[TicketListItem] = []
        self._tickets: list[TicketListItem] = []
        self._tickets_db_exists: bool = False
        self._selected_ticket_id: Optional[str] = None
        self._last_ticket_detail: Optional[TicketDetailSnapshot] = None

        self._all_queue_tasks: list[DispatchTask] = []
        self._all_pjobs: list[LivePJobItem] = []
        self._queue_tasks: list[DispatchTask] = []
        self._pjobs: list[LivePJobItem] = []
        self._pjob_by_row_key: dict[str, LivePJobItem] = {}
        self._selected_task_id: Optional[str] = None
        self._selected_pjob_identity: Optional[tuple[str, str]] = None
        self._last_queue_selection_kind: str = "pjob"  # "pjob" | "task"
        self._gateway_log_tail: tuple[str, ...] = ()

    def compose(self) -> ComposeResult:
        yield Header(show_clock=True)
        yield Static(id="status-bar", markup=False)

        with TabbedContent(initial=self._initial_tab_id, id="main-tabs"):
            with TabPane("1 Gateway & Sources", id="tab-gateway"):
                with VerticalScroll(id="gateway-overview-scroll"):
                    yield Static(id="gateway-overview", markup=False)
                yield Static(
                    Text(
                        "Registered EventSources (Pull cursor columns reserved for #350)",
                        style="bold cyan",
                    ),
                    id="sources-section-title",
                    markup=False,
                )
                yield DataTable(id="sources-table", cursor_type="row")

            with TabPane("2 Events & Route Debugger", id="tab-events"):
                yield Input(
                    placeholder=(
                        "Filter events: source:github actor:alice thread:pr#42 or keyword "
                        "(/ focus, Enter apply, c clear)"
                    ),
                    id="events-filter",
                    classes="filter-input",
                )
                with Horizontal(classes="split-row"):
                    with Vertical(classes="left-pane"):
                        yield DataTable(id="events-table", cursor_type="row")
                    with VerticalScroll(classes="right-pane", id="route-debug-scroll"):
                        yield Static(id="route-debug-detail", markup=False)

            with TabPane("3 Tickets & Projection", id="tab-tickets"):
                yield Input(
                    placeholder=(
                        "Filter tickets by ID, title, or status "
                        "(/ focus, t toggle projection view, c clear)"
                    ),
                    id="tickets-filter",
                    classes="filter-input",
                )
                with Horizontal(classes="split-row"):
                    with Vertical(classes="left-pane"):
                        yield DataTable(id="tickets-table", cursor_type="row")
                    with VerticalScroll(classes="right-pane", id="ticket-detail-scroll"):
                        yield Static(id="ticket-detail", markup=False)

            with TabPane("4 Queue & Live PJobs", id="tab-queue"):
                yield Input(
                    placeholder=(
                        "Filter queue tasks & PJobs by status, code, or thread "
                        "(/ focus, c clear)"
                    ),
                    id="queue-filter",
                    classes="filter-input",
                )
                yield Static(id="queue-summary-box", markup=False)
                with Horizontal(classes="split-row"):
                    with Vertical(classes="left-pane"):
                        yield Static(
                            Text("Dispatch Queue Tasks", style="bold cyan"),
                            classes="sub-table-title",
                            markup=False,
                        )
                        yield DataTable(id="queue-tasks-table", cursor_type="row")
                        yield Static(
                            Text("Live & Recent PJobs", style="bold cyan"),
                            classes="sub-table-title",
                            markup=False,
                        )
                        yield DataTable(id="pjobs-table", cursor_type="row")
                    with VerticalScroll(classes="right-pane", id="queue-log-scroll"):
                        yield Static(id="queue-log-detail", markup=False)

        yield Footer()

    def on_mount(self) -> None:
        self._init_tables()
        self.refresh_all()
        self._focus_table_for_tab(self._initial_tab_id)
        if self._auto_refresh and self._refresh_interval > 0:
            self.set_interval(self._refresh_interval, self._schedule_background_refresh)

    def _init_tables(self) -> None:
        sources_table = self.query_one("#sources-table", DataTable)
        sources_table.add_columns(
            "Source",
            "Mode",
            "Status",
            "Events",
            "Transport",
            "Cursor (#350)",
            "Last Poll (#350)",
            "Last Error",
        )

        events_table = self.query_one("#events-table", DataTable)
        events_table.add_columns("Event ID", "Source", "Type", "Actor", "Thread Key", "Received")

        tickets_table = self.query_one("#tickets-table", DataTable)
        tickets_table.add_columns("Ticket ID", "Status", "Auth/Obs", "Mandates", "Title")

        queue_table = self.query_one("#queue-tasks-table", DataTable)
        queue_table.add_columns("Task ID", "Status", "PJob", "Try", "PID", "Thread Key")

        pjobs_table = self.query_one("#pjobs-table", DataTable)
        pjobs_table.add_columns("PJob", "Exec ID", "Status", "PID", "Duration", "Started")

    # ------------------------------------------------------------------
    # Data Collection & State Application (Zero Write Side Effects)
    # ------------------------------------------------------------------

    def _capture_filter_snapshot(self) -> _FilterSnapshot:
        return _FilterSnapshot(
            events=self._events_filter_raw,
            tickets=self._tickets_filter_raw,
            queue=self._queue_filter_raw,
            generation=self._filter_generation,
        )

    def _collect_refresh_bundle(
        self,
        filters: Optional[_FilterSnapshot] = None,
    ) -> _RefreshBundle:
        snap = filters if filters is not None else self._capture_filter_snapshot()
        gateway = self._observer.get_gateway_snapshot()
        events, ev_db_exists = self._observer.list_events(EventFilter(limit=200))
        tickets, tkt_db_exists = self._observer.list_tickets(query="")
        queue_jobs = self._observer.get_queue_and_jobs_snapshot(
            query="",
            gateway_health=gateway.health_raw if gateway.running else None,
        )
        refreshed_at = datetime.now().strftime("%H:%M:%S")
        return _RefreshBundle(
            gateway=gateway,
            events=events,
            events_db_exists=ev_db_exists,
            tickets=tickets,
            tickets_db_exists=tkt_db_exists,
            queue_jobs=queue_jobs,
            refreshed_at=refreshed_at,
            generation=snap.generation,
        )

    def refresh_all(self) -> None:
        """Synchronously fetch all read-only snapshots and update every panel."""
        bundle = self._collect_refresh_bundle(self._capture_filter_snapshot())
        self._apply_refresh_bundle(bundle, from_background=False)

    def _schedule_background_refresh(self) -> None:
        if self._paused or not self.is_running:
            return
        filters = self._capture_filter_snapshot()
        self.run_worker(
            lambda: self._background_refresh_worker(filters),
            thread=True,
            exclusive=True,
            group="auto-refresh",
        )

    def _background_refresh_worker(self, filters: _FilterSnapshot) -> None:
        worker = get_current_worker()
        if worker.is_cancelled or not self.is_running:
            return
        bundle = self._collect_refresh_bundle(filters)
        if worker.is_cancelled or not self.is_running:
            return
        try:
            self.call_from_thread(self._apply_refresh_bundle, bundle, from_background=True)
        except RuntimeError:
            # App event loop already closed during shutdown.
            return

    def _redraw_status_bar(self) -> None:
        if self._last_gateway is None or not self.is_running:
            return
        try:
            self.query_one("#status-bar", Static).update(
                render_status_bar(
                    self._last_gateway,
                    zima_home=str(self._observer.zima_home),
                    paused=self._paused,
                    refresh_interval=self._refresh_interval,
                    last_refreshed=self._last_refreshed_at,
                )
            )
        except NoMatches:
            return

    def _apply_refresh_bundle(
        self,
        bundle: _RefreshBundle,
        *,
        from_background: bool = False,
    ) -> None:
        # Guard against closing app or stale background refreshes.
        if not self.is_running:
            return
        if from_background and (self._paused or bundle.generation != self._filter_generation):
            return

        try:
            # 0. Status bar
            self._last_gateway = bundle.gateway
            self._last_refreshed_at = bundle.refreshed_at
            self._redraw_status_bar()

            # 1. Gateway & Sources
            self.query_one("#gateway-overview", Static).update(
                render_gateway_overview(bundle.gateway)
            )
            self._populate_sources_table(bundle.gateway)

            # 2. Events & Route Debugger
            self._all_events = list(bundle.events)
            self._events_db_exists = bundle.events_db_exists
            self._apply_events_filter(force_detail=True)

            # 3. Tickets & Projection
            self._all_tickets = list(bundle.tickets)
            self._tickets_db_exists = bundle.tickets_db_exists
            self._apply_tickets_filter(force_detail=True)

            # 4. Queue & Live PJobs
            self._all_queue_tasks = list(bundle.queue_jobs.tasks)
            self._all_pjobs = list(bundle.queue_jobs.recent_pjobs)
            self._gateway_log_tail = bundle.queue_jobs.gateway_log_tail
            self.query_one("#queue-summary-box", Static).update(
                render_queue_summary(bundle.queue_jobs)
            )
            self._apply_queue_filter(force_detail=True)
        except NoMatches:
            # Screen tore down concurrently during quit.
            return

    def _apply_events_filter(self, *, force_detail: bool = False) -> None:
        prev_selected = self._selected_event_id
        ev_filter = parse_event_filter_query(self._events_filter_raw)
        self._events = filter_events(self._all_events, ev_filter)
        self._populate_events_table()
        if (
            force_detail
            or self._selected_event_id != prev_selected
            or self._selected_event_id is None
        ):
            self._refresh_selected_event_detail()

    def _apply_tickets_filter(self, *, force_detail: bool = False) -> None:
        prev_selected = self._selected_ticket_id
        q = self._tickets_filter_raw.strip().lower()
        if q:
            self._tickets = [
                t for t in self._all_tickets if q in f"{t.ticket_id} {t.title} {t.status}".lower()
            ]
        else:
            self._tickets = list(self._all_tickets)
        self._populate_tickets_table()
        if (
            force_detail
            or self._selected_ticket_id != prev_selected
            or self._selected_ticket_id is None
        ):
            self._refresh_selected_ticket_detail()

    def _apply_queue_filter(self, *, force_detail: bool = False) -> None:
        prev_task = self._selected_task_id
        prev_pjob = self._selected_pjob_identity
        q = self._queue_filter_raw.strip().lower()
        if q:
            self._queue_tasks = [
                t
                for t in self._all_queue_tasks
                if q
                in f"{t.task_id} {t.status} {t.pjob_code} {t.thread_key} {t.last_error}".lower()
            ]
            self._pjobs = [
                j
                for j in self._all_pjobs
                if q in f"{j.pjob_code} {j.execution_id} {j.status} {j.agent} {j.workflow}".lower()
            ]
        else:
            self._queue_tasks = list(self._all_queue_tasks)
            self._pjobs = list(self._all_pjobs)
        self._populate_queue_tables()
        if (
            force_detail
            or self._selected_task_id != prev_task
            or self._selected_pjob_identity != prev_pjob
        ):
            self._refresh_selected_queue_log_detail()

    def _populate_sources_table(self, gateway: GatewaySnapshot) -> None:
        table = self.query_one("#sources-table", DataTable)
        with table.prevent(DataTable.RowHighlighted, DataTable.RowSelected):
            table.clear(columns=False)
            for src in gateway.sources:
                status_style = {
                    "active": "bold green",
                    "ready": "cyan",
                    "error": "bold red",
                    "degraded": "yellow",
                }.get(src.status, "")
                table.add_row(
                    Text(src.name, style="bold cyan"),
                    Text(src.mode),
                    Text(src.status, style=status_style),
                    Text(str(src.event_count)),
                    Text(src.description or "-"),
                    Text(src.cursor or "-"),
                    Text(src.last_poll_at or "-"),
                    Text(src.last_error or "-", style="red" if src.last_error else "dim"),
                    key=src.name,
                )

    def _populate_events_table(self) -> None:
        table = self.query_one("#events-table", DataTable)
        prev_id = self._selected_event_id
        with table.prevent(DataTable.RowHighlighted, DataTable.RowSelected):
            table.clear(columns=False)
            restore_idx: Optional[int] = None
            for idx, ev in enumerate(self._events):
                if ev.event_id == prev_id:
                    restore_idx = idx
                table.add_row(
                    Text(ev.event_id[:16], style="cyan"),
                    Text(ev.source, style="green"),
                    Text(ev.event_type),
                    Text(ev.actor, style="magenta"),
                    Text(ev.thread_key),
                    Text(ev.received_at[:19], style="dim"),
                    key=ev.event_id,
                )
            if self._events:
                target_idx = restore_idx if restore_idx is not None else 0
                self._selected_event_id = self._events[target_idx].event_id
                table.move_cursor(row=target_idx)
            else:
                self._selected_event_id = None

    def _refresh_selected_event_detail(self) -> None:
        detail_widget = self.query_one("#route-debug-detail", Static)
        if not self._selected_event_id:
            self._last_route_debug = None
            detail_widget.update(
                render_route_debug_empty(
                    db_exists=self._events_db_exists,
                    has_filter=bool(self._events_filter_raw.strip()),
                )
            )
            return
        result = self._observer.debug_event_routing(self._selected_event_id)
        self._last_route_debug = result
        if result is None:
            detail_widget.update(
                render_route_debug_empty(
                    db_exists=self._events_db_exists,
                    has_filter=bool(self._events_filter_raw.strip()),
                )
            )
            return
        detail_widget.update(render_route_debug_detail(result))

    def _populate_tickets_table(self) -> None:
        table = self.query_one("#tickets-table", DataTable)
        prev_id = self._selected_ticket_id
        with table.prevent(DataTable.RowHighlighted, DataTable.RowSelected):
            table.clear(columns=False)
            restore_idx: Optional[int] = None
            for idx, item in enumerate(self._tickets):
                if item.ticket_id == prev_id:
                    restore_idx = idx
                table.add_row(
                    Text(item.ticket_id, style="bold cyan"),
                    Text(item.status, style="green" if item.status == "open" else "dim"),
                    Text(f"{item.authorize_count}A/{item.observe_count}O"),
                    Text(str(item.mandate_count)),
                    Text(item.title),
                    key=item.ticket_id,
                )
            if self._tickets:
                target_idx = restore_idx if restore_idx is not None else 0
                self._selected_ticket_id = self._tickets[target_idx].ticket_id
                table.move_cursor(row=target_idx)
            else:
                self._selected_ticket_id = None

    def _refresh_selected_ticket_detail(self) -> None:
        detail_widget = self.query_one("#ticket-detail", Static)
        if not self._selected_ticket_id:
            self._last_ticket_detail = None
            detail_widget.update(
                render_ticket_empty(
                    db_exists=self._tickets_db_exists,
                    has_filter=bool(self._tickets_filter_raw.strip()),
                )
            )
            return
        detail = self._observer.get_ticket_detail(self._selected_ticket_id)
        self._last_ticket_detail = detail
        if detail is None:
            detail_widget.update(
                render_ticket_empty(
                    db_exists=self._tickets_db_exists,
                    has_filter=bool(self._tickets_filter_raw.strip()),
                )
            )
            return
        detail_widget.update(render_ticket_detail(detail, view_mode=self._ticket_view_mode))

    def _populate_queue_tables(self) -> None:
        q_table = self.query_one("#queue-tasks-table", DataTable)
        prev_task = self._selected_task_id
        with q_table.prevent(DataTable.RowHighlighted, DataTable.RowSelected):
            q_table.clear(columns=False)
            q_restore: Optional[int] = None
            for idx, task in enumerate(self._queue_tasks):
                if task.task_id == prev_task:
                    q_restore = idx
                st_style = {
                    "running": "bold green",
                    "pending": "yellow",
                    "done": "cyan",
                    "failed": "red",
                    "dead_letter": "bold red",
                }.get(task.status, "")
                q_table.add_row(
                    Text(task.task_id[:16], style="cyan"),
                    Text(task.status, style=st_style),
                    Text(task.pjob_code),
                    Text(f"{task.attempts}/{task.max_attempts}"),
                    Text(str(task.pid) if task.pid is not None else "-"),
                    Text(task.thread_key),
                    key=task.task_id,
                )
            if self._queue_tasks:
                t_idx = q_restore if q_restore is not None else 0
                self._selected_task_id = self._queue_tasks[t_idx].task_id
                q_table.move_cursor(row=t_idx)
            else:
                self._selected_task_id = None

        p_table = self.query_one("#pjobs-table", DataTable)
        prev_pjob_identity = self._selected_pjob_identity
        self._pjob_by_row_key = {}
        with p_table.prevent(DataTable.RowHighlighted, DataTable.RowSelected):
            p_table.clear(columns=False)
            p_restore: Optional[int] = None
            for idx, item in enumerate(self._pjobs):
                identity = (item.pjob_code, item.execution_id)
                row_key = f"{idx}:{item.pjob_code}::{item.execution_id}"
                self._pjob_by_row_key[row_key] = item
                if (
                    prev_pjob_identity is not None
                    and identity == prev_pjob_identity
                    and p_restore is None
                ):
                    p_restore = idx
                st_style = {
                    "running": "bold green",
                    "success": "green",
                    "failed": "red",
                    "dead": "yellow",
                }.get(item.status, "")
                p_table.add_row(
                    Text(item.pjob_code, style="cyan"),
                    Text(item.execution_id),
                    Text(item.status, style=st_style),
                    Text(str(item.pid) if item.pid is not None else "-"),
                    Text(format_duration(item.duration_seconds)),
                    Text(item.started_at[:19], style="dim"),
                    key=row_key,
                )
            if self._pjobs:
                p_idx = p_restore if p_restore is not None else 0
                chosen = self._pjobs[p_idx]
                self._selected_pjob_identity = (chosen.pjob_code, chosen.execution_id)
                p_table.move_cursor(row=p_idx)
            else:
                self._selected_pjob_identity = None

    def _refresh_selected_queue_log_detail(self) -> None:
        detail_widget = self.query_one("#queue-log-detail", Static)
        selected_pjob: Optional[LivePJobItem] = None
        if self._selected_pjob_identity is not None:
            for item in self._pjobs:
                if (item.pjob_code, item.execution_id) == self._selected_pjob_identity:
                    selected_pjob = item
                    break

        selected_task: Optional[DispatchTask] = None
        if self._selected_task_id:
            for task in self._queue_tasks:
                if task.task_id == self._selected_task_id:
                    selected_task = task
                    break

        if self._last_queue_selection_kind == "task" and selected_task is not None:
            detail_widget.update(
                render_pjob_log_detail(
                    None,
                    (),
                    selected_task=selected_task,
                    gateway_logs=self._gateway_log_tail,
                )
            )
            return

        if selected_pjob is not None:
            log_lines = self._observer.read_pjob_log_tail(selected_pjob.log_path)
            detail_widget.update(
                render_pjob_log_detail(
                    selected_pjob,
                    log_lines,
                    gateway_logs=self._gateway_log_tail,
                )
            )
            return

        detail_widget.update(
            render_pjob_log_detail(
                None,
                (),
                selected_task=selected_task,
                gateway_logs=self._gateway_log_tail,
            )
        )

    # ------------------------------------------------------------------
    # Widget Event Handlers
    # ------------------------------------------------------------------

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        self._handle_table_selection(
            event.data_table.id, event.row_key.value if event.row_key else None
        )

    def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
        self._handle_table_selection(
            event.data_table.id, event.row_key.value if event.row_key else None
        )

    def _handle_table_selection(self, table_id: Optional[str], row_key: Optional[str]) -> None:
        if not row_key:
            return
        if table_id == "events-table":
            if row_key != self._selected_event_id:
                self._selected_event_id = str(row_key)
                self._refresh_selected_event_detail()
        elif table_id == "tickets-table":
            if row_key != self._selected_ticket_id:
                self._selected_ticket_id = str(row_key)
                self._refresh_selected_ticket_detail()
        elif table_id == "pjobs-table":
            item = self._pjob_by_row_key.get(str(row_key))
            if item is not None:
                self._last_queue_selection_kind = "pjob"
                self._selected_pjob_identity = (item.pjob_code, item.execution_id)
                self._refresh_selected_queue_log_detail()
        elif table_id == "queue-tasks-table":
            self._last_queue_selection_kind = "task"
            self._selected_task_id = str(row_key)
            self._refresh_selected_queue_log_detail()

    def on_input_changed(self, event: Input.Changed) -> None:
        # Filter the latest refreshed snapshot in memory so keystrokes perform zero disk/SQLite scans.
        self._filter_generation += 1
        if event.input.id == "events-filter":
            self._events_filter_raw = event.value
            self._apply_events_filter(force_detail=False)
        elif event.input.id == "tickets-filter":
            self._tickets_filter_raw = event.value
            self._apply_tickets_filter(force_detail=False)
        elif event.input.id == "queue-filter":
            self._queue_filter_raw = event.value
            self._apply_queue_filter(force_detail=False)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self._focus_table_for_tab(self._active_tab_id())

    # ------------------------------------------------------------------
    # Keyboard Actions
    # ------------------------------------------------------------------

    def _active_tab_id(self) -> str:
        return self.query_one("#main-tabs", TabbedContent).active

    def _focus_table_for_tab(self, tab_id: str) -> None:
        table_map = {
            "tab-gateway": "#sources-table",
            "tab-events": "#events-table",
            "tab-tickets": "#tickets-table",
            "tab-queue": "#pjobs-table" if self._pjobs else "#queue-tasks-table",
        }
        selector = table_map.get(tab_id)
        if selector:
            self.query_one(selector, DataTable).focus()

    def action_switch_tab(self, name: str) -> None:
        tab_id = TAB_ID_BY_NAME.get(name)
        if tab_id:
            self.query_one("#main-tabs", TabbedContent).active = tab_id
            self._focus_table_for_tab(tab_id)

    def action_cursor_down(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_down()

    def action_cursor_up(self) -> None:
        if isinstance(self.focused, DataTable):
            self.focused.action_cursor_up()

    def action_focus_filter(self) -> None:
        active = self._active_tab_id()
        filter_map = {
            "tab-events": "#events-filter",
            "tab-tickets": "#tickets-filter",
            "tab-queue": "#queue-filter",
        }
        selector = filter_map.get(active)
        if selector is None:
            # On Gateway tab, jump straight to Events filter for quick triage.
            self.query_one("#main-tabs", TabbedContent).active = "tab-events"
            selector = "#events-filter"
        self.query_one(selector, Input).focus()

    def action_escape_filter(self) -> None:
        if isinstance(self.focused, Input):
            self._focus_table_for_tab(self._active_tab_id())

    def action_clear_filter(self) -> None:
        active = self._active_tab_id()
        filter_map = {
            "tab-events": "#events-filter",
            "tab-tickets": "#tickets-filter",
            "tab-queue": "#queue-filter",
        }
        selector = filter_map.get(active)
        if selector:
            inp = self.query_one(selector, Input)
            if inp.value:
                inp.value = ""
            self._focus_table_for_tab(active)

    def action_toggle_ticket_view(self) -> None:
        if self._active_tab_id() != "tab-tickets":
            return
        self._ticket_view_mode = (
            "projection" if self._ticket_view_mode == "combined" else "combined"
        )
        self._refresh_selected_ticket_detail()

    def action_refresh_now(self) -> None:
        self.refresh_all()

    def action_toggle_pause(self) -> None:
        self._paused = not self._paused
        self._filter_generation += 1
        self._redraw_status_bar()


def run_tui(
    observer: ReadOnlyObserver,
    *,
    refresh_interval: float = 2.0,
    initial_tab: str = "gateway",
) -> None:
    """Launch the interactive read-only Zima Textual TUI."""
    app = ZimaObserveApp(
        observer,
        refresh_interval=refresh_interval,
        initial_tab=initial_tab,
    )
    app.run()
