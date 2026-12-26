"""Pure helpers and GTK views for the upcoming operations timeline."""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import time
from typing import Any

from .config import PROVIDER_LABELS, PROVIDER_SHORT_NAMES, PROVIDERS
from .followup_ui_helpers import escape_markup
from .scheduler.lifecycle import (
    ScheduledTask,
    TaskLifecycleState,
    TaskOperationKind,
    collect_scheduled_tasks,
)

_OPERATION_LABELS: Mapping[TaskOperationKind, str] = {
    TaskOperationKind.SEND_MESSAGE: "Send message",
    TaskOperationKind.RESUME_GOAL: "Resume goal",
    TaskOperationKind.CREATE_CHAT: "Create chat",
    TaskOperationKind.PUSH_NATIVE_QUEUE: "Push native queue",
    TaskOperationKind.QUOTA_PING: "Quota ping",
}

_STATE_DISPLAY: Mapping[TaskLifecycleState, tuple[str, str]] = {
    TaskLifecycleState.READY: ("Ready", "success"),
    TaskLifecycleState.CLAIMED: ("Claimed", "info"),
    TaskLifecycleState.DISPATCHED: ("Dispatched", "info"),
    TaskLifecycleState.ACCEPTED: ("Accepted", "success"),
    TaskLifecycleState.QUEUED: ("Queued", "muted"),
    TaskLifecycleState.WAITING_FOR_CONDITIONS: ("Waiting", "warning"),
    TaskLifecycleState.REJECTED: ("Rejected", "error"),
    TaskLifecycleState.UNCERTAIN: ("Uncertain", "error"),
}

_GTK_CLASSES: dict[str, type] = {}


@dataclass(frozen=True)
class TimelineRow:
    """Immutable view model for one row in the upcoming operations timeline."""

    task_id: str
    when_text: str
    sort_timestamp: float
    provider: str
    provider_label: str
    operation_label: str
    target_title: str
    state_label: str
    state_tone: str
    conditions_text: str
    tooltip_text: str
    depends_on: tuple[str, ...] = ()
    queue_after: str = ""
    source: str = ""
    session_key: str = ""


def operation_display_label(op: TaskOperationKind | str) -> str:
    """Return a concise human-readable label for a task operation kind."""
    kind = op if isinstance(op, TaskOperationKind) else TaskOperationKind(str(op))
    return _OPERATION_LABELS.get(kind, kind.value.replace("_", " ").capitalize())


def lifecycle_state_display(state: TaskLifecycleState | str) -> tuple[str, str]:
    """Return ``(label, tone)`` for a :class:`TaskLifecycleState`."""
    resolved = state if isinstance(state, TaskLifecycleState) else TaskLifecycleState(str(state))
    return _STATE_DISPLAY.get(resolved, (resolved.value.replace("_", " ").capitalize(), "muted"))


def format_timeline_when(
    scheduled_at: float | None,
    state: TaskLifecycleState,
    *,
    now: float | None = None,
) -> tuple[str, float]:
    """Format a task's scheduled time as ``(display_text, sort_timestamp)``."""
    now_ts = float(time.time() if now is None else now)
    if scheduled_at is None:
        if state is TaskLifecycleState.READY:
            return "Now (ready)", now_ts
        if state in {TaskLifecycleState.CLAIMED, TaskLifecycleState.DISPATCHED}:
            return "In progress", now_ts
        if state is TaskLifecycleState.WAITING_FOR_CONDITIONS:
            return "Waiting for condition", float("inf")
        if state is TaskLifecycleState.UNCERTAIN:
            return "Needs inspection", float("inf")
        return "Unscheduled", float("inf")

    ts = float(scheduled_at)
    delta = ts - now_ts
    clock = time.strftime("%H:%M", time.localtime(ts))
    if delta <= 0:
        if state is TaskLifecycleState.READY:
            return "Now (ready)", ts
        return "Due now", ts
    if delta < 60:
        return f"In {max(1, int(round(delta)))}s ({clock})", ts
    if delta < 3600:
        return f"In {int(round(delta / 60))}m ({clock})", ts
    if delta < 86400:
        hours = int(delta // 3600)
        minutes = int((delta % 3600) // 60)
        span = f"{hours}h {minutes}m" if minutes else f"{hours}h"
        return f"In {span} ({clock})", ts
    days = int(delta // 86400)
    date_text = time.strftime("%d %b %H:%M", time.localtime(ts))
    return f"In {days}d ({date_text})", ts


def format_task_when(task: ScheduledTask, *, now: float) -> tuple[str, float]:
    """Separate execution uncertainty from a schedule or an eligibility floor."""
    text, sort_ts = format_timeline_when(task.scheduled_at, task.state, now=now)
    if task.operation is TaskOperationKind.QUOTA_PING:
        if task.state is TaskLifecycleState.CLAIMED:
            return text, sort_ts
        if task.scheduled_at is None:
            return ("Awaiting quota observation" if task.timing_kind == "forecast" else "Time not confirmed"), sort_ts
        if task.scheduled_at <= now:
            return "Due; awaiting scheduler", sort_ts
        return ("Forecast: " if task.timing_kind == "forecast" else "Scheduled: ") + text, sort_ts
    if task.state is TaskLifecycleState.CLAIMED:
        return "In progress", now
    if task.state is TaskLifecycleState.DISPATCHED:
        return "Awaiting completion", now
    if task.state is TaskLifecycleState.UNCERTAIN:
        return "Needs inspection", float("inf")
    if task.state is TaskLifecycleState.REJECTED:
        return "Requires review", float("inf")
    if task.state is TaskLifecycleState.ACCEPTED:
        return "Completed", float("inf")
    if any("paused" in condition.lower() for condition in task.conditions):
        return "Paused · time unknown", float("inf")
    if task.depends_on or task.queue_after:
        return "After prerequisites · time unknown", float("inf")
    if task.source == "followup":
        return "After work · time unknown", float("inf")
    if task.state is TaskLifecycleState.READY:
        return "Ready · time unknown", now
    if task.scheduled_at is not None and task.scheduled_at > now:
        if any(condition in ("Waiting for backoff", "Waiting for grace period") for condition in task.conditions):
            return "Not before " + time.strftime("%d %b %H:%M", time.localtime(task.scheduled_at)), sort_ts
        prefix = "Forecast: " if task.source in {"recovery", "new_chat"} else "Scheduled: "
        return prefix + text, sort_ts
    return "Waiting · time unknown", float("inf")


def build_timeline_rows(
    tasks: Sequence[ScheduledTask],
    *,
    provider_filter: str = "all",
    now: float | None = None,
) -> list[TimelineRow]:
    """Project scheduled tasks into sorted, filtered :class:`TimelineRow` entries."""
    now_ts = float(time.time() if now is None else now)
    selected_provider = str(provider_filter or "all").strip().lower()
    rows: list[TimelineRow] = []
    task_lookup = {task.task_id: task for task in tasks}
    for task in tasks:
        if selected_provider != "all" and task.provider.lower() != selected_provider:
            continue
        when_text, sort_ts = format_task_when(task, now=now_ts)
        provider_label = PROVIDER_SHORT_NAMES.get(task.provider, task.provider.title())
        operation_label = operation_display_label(task.operation)
        state_label, state_tone = lifecycle_state_display(task.state)
        notes = list(task.conditions)
        for dependency_id in task.depends_on:
            dependency = task_lookup.get(dependency_id)
            if dependency is None:
                notes.append(f"Missing prerequisite: {dependency_id}")
            else:
                filtered = " (outside provider filter)" if selected_provider != "all" and dependency.provider.lower() != selected_provider else ""
                notes.append(f"After completion: {dependency.title} [{dependency_id}] — {lifecycle_state_display(dependency.state)[0]}{filtered}")
        if task.queue_after:
            notes.append(f"Queue submission order: after {task.queue_after}; completion is not implied")
        conditions_text = " · ".join(notes) if notes else "—"
        tooltip_lines = [
            f"{task.title} ({PROVIDER_LABELS.get(task.provider, provider_label)})",
            f"Operation: {operation_label}",
            f"When: {when_text}",
            f"State: {state_label}",
            f"Conditions: {conditions_text}",
        ]
        if task.source:
            tooltip_lines.append(f"Source: {task.source}")
        if task.detail:
            tooltip_lines.append(f"Detail: {task.detail}")
        if task.scheduled_at is not None and ("unknown" in when_text or task.state is TaskLifecycleState.READY):
            reference = time.strftime("%Y-%m-%d %H:%M", time.localtime(task.scheduled_at))
            tooltip_lines.append(f"Reference estimate: {reference}; this is not a confirmed execution time")
        rows.append(
            TimelineRow(
                task_id=task.task_id,
                when_text=when_text,
                sort_timestamp=sort_ts,
                provider=task.provider,
                provider_label=provider_label,
                operation_label=operation_label,
                target_title=task.title,
                state_label=state_label,
                state_tone=state_tone,
                conditions_text=conditions_text,
                tooltip_text="\n".join(tooltip_lines),
                depends_on=task.depends_on, queue_after=task.queue_after,
                source=task.source, session_key=task.session_key,
            )
        )
    rows.sort(key=lambda r: (r.sort_timestamp, r.provider, r.target_title, r.task_id))
    return rows



def timeline_parent_ids(rows: Sequence[TimelineRow]) -> dict[str, str]:
    """Choose visible prerequisite parents; leave missing, filtered or cyclic edges in text."""
    lookup = {row.task_id: row for row in rows}
    parents: dict[str, str] = {}
    for row in rows:
        for candidate in (row.queue_after, *row.depends_on):
            if not candidate or candidate not in lookup or candidate == row.task_id:
                continue
            if (lookup[candidate].source == "ping") != (row.source == "ping"):
                continue
            ancestor = candidate
            seen = {row.task_id}
            while ancestor and ancestor not in seen:
                seen.add(ancestor)
                ancestor = parents.get(ancestor, "")
            if ancestor:
                continue
            parents[row.task_id] = candidate
            break
    return parents


def timeline_summary_text(rows: Sequence[TimelineRow]) -> str:
    """Summarize counts by lifecycle bucket for the timeline header bar."""
    total = len(rows)
    if total == 0:
        return "No upcoming operations scheduled"
    ready = sum(1 for r in rows if r.state_label == "Ready")
    waiting = sum(1 for r in rows if r.state_label in {"Waiting", "Queued"})
    in_progress = sum(1 for r in rows if r.state_label in {"Claimed", "Dispatched"})
    issues = sum(1 for r in rows if r.state_label in {"Rejected", "Uncertain"})
    parts = []
    if ready:
        parts.append(f"{ready} ready")
    if waiting:
        parts.append(f"{waiting} waiting")
    if in_progress:
        parts.append(f"{in_progress} in progress")
    if issues:
        parts.append(f"{issues} needs attention")
    noun = "operation" if total == 1 else "operations"
    return f"{total} upcoming {noun}: " + ", ".join(parts) if parts else f"{total} upcoming {noun}"


def _build_gtk_classes() -> dict[str, type]:
    if _GTK_CLASSES:
        return _GTK_CLASSES

    from gi.repository import Gdk, Gtk, Pango
    from .status_display import status_colors

    class UpcomingTimelineView(Gtk.Box):
        """Reusable timeline table showing recovery, follow-up, and queued chat tasks."""

        def __init__(
            self,
            *,
            config_loader: Callable[[], Any] | None = None,
            quota_resets_provider: Callable[[], Mapping[str, float]] | None = None,
            storage_worker=None,
        ) -> None:
            super().__init__(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            self._config_loader = config_loader
            self._quota_resets_provider = quota_resets_provider
            self._storage_worker = storage_worker
            self._tasks: list[ScheduledTask] = []
            self.rows: list[TimelineRow] = []

            toolbar = Gtk.Box(spacing=8)
            self.summary_label = Gtk.Label(label="No upcoming operations scheduled", xalign=0)
            self.summary_label.set_line_wrap(True)
            toolbar.pack_start(self.summary_label, True, True, 0)

            filter_label = Gtk.Label(label="Provider:")
            toolbar.pack_start(filter_label, False, False, 0)
            self.provider_filter = Gtk.ComboBoxText()
            self.provider_filter.append("all", "All providers")
            for provider in PROVIDERS:
                self.provider_filter.append(provider, PROVIDER_SHORT_NAMES.get(provider, provider.title()))
            self.provider_filter.set_active_id("all")
            self.provider_filter.set_tooltip_text("Filter upcoming operations by provider")
            self.provider_filter.connect("changed", self._on_filter_changed)
            toolbar.pack_start(self.provider_filter, False, False, 0)

            self.refresh_button = Gtk.Button(label="Refresh")
            self.refresh_button.set_image(Gtk.Image.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON))
            self.refresh_button.set_always_show_image(True)
            self.refresh_button.set_tooltip_text("Refresh upcoming operations (Ctrl+R)")
            self.refresh_button.connect("clicked", lambda *_: self.refresh(use_worker=False))
            toolbar.pack_start(self.refresh_button, False, False, 0)
            self.pack_start(toolbar, False, False, 0)
            self.timing_note = Gtk.Label(label="Forecasts are estimates. Conditional operations have no confirmed execution time. Nested rows show prerequisites or queue submission order; see Conditions for every dependency.",
                                         xalign=0, wrap=True)
            self.pack_start(self.timing_note, False, False, 0)

            # Columns: when, provider, operation, target, state, conditions, tooltip, state_tone
            self.store = Gtk.TreeStore(str, str, str, str, str, str, str, str, str)
            self._expansion_state: dict[str, bool] = {}
            self._restoring_expansion = False
            self.tree = Gtk.TreeView(model=self.store)
            self.tree.connect("row-expanded", self._on_row_expansion, True)
            self.tree.connect("row-collapsed", self._on_row_expansion, False)
            self.tree.set_has_tooltip(True)
            self.tree.connect("query-tooltip", self._on_query_tooltip)
            self.tree.get_accessible().set_name("Upcoming operations timeline")

            col_specs = (
                ("Action", 2, 300, True),
                ("When", 0, 190, True),
                ("Provider", 1, 95, False),
                ("State", 4, 100, False),
                ("Conditions", 5, 220, True),
            )
            for title, idx, width, ellipsize in col_specs:
                if idx == 2:
                    area = Gtk.CellAreaBox(orientation=Gtk.Orientation.VERTICAL)
                    column = Gtk.TreeViewColumn.new_with_area(area)
                    column.set_title(title)
                    for field in (3, 2):
                        cell = Gtk.CellRendererText()
                        cell.set_property("ellipsize", Pango.EllipsizeMode.END)
                        column.pack_start(cell, True)
                        column.set_cell_data_func(cell, self._render_action_cell, field)
                    column.set_resizable(True)
                    column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                    column.set_fixed_width(width)
                    self.tree.append_column(column)
                    self.tree.set_expander_column(column)
                    continue
                renderer = Gtk.CellRendererText()
                if ellipsize:
                    renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
                column = Gtk.TreeViewColumn(title, renderer, text=idx)
                column.set_resizable(True)
                column.set_sizing(Gtk.TreeViewColumnSizing.FIXED)
                column.set_fixed_width(width)
                if idx == 4:
                    column.set_cell_data_func(renderer, self._render_state_cell)
                self.tree.append_column(column)

            self.scroller = Gtk.ScrolledWindow()
            self.scroller.set_shadow_type(Gtk.ShadowType.IN)
            self.scroller.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
            self.scroller.set_min_content_height(220)
            self.scroller.add(self.tree)
            self.pack_start(self.scroller, True, True, 0)

            self.empty_label = Gtk.Label(
                label="No upcoming operations scheduled. Enable a target action or queue a follow-up to see it here.",
                margin=12,
            )
            self.empty_label.set_line_wrap(True)
            self.empty_label.set_no_show_all(True)
            self.pack_start(self.empty_label, False, False, 0)
            self.show_all()
            self._update_empty_state()

        def _render_action_cell(self, column, renderer, model, iterator, field):
            is_section = not model[iterator][2]
            renderer.set_property("text", model[iterator][field])
            renderer.set_property("visible", field != 2 or not is_section)
            renderer.set_property("weight", Pango.Weight.BOLD if field == 3 and is_section else Pango.Weight.NORMAL)

        def _render_state_cell(self, column, renderer, model, iterator, _data):
            text = model[iterator][4]
            tone = model[iterator][7]
            colors = status_colors(column.get_tree_view())
            dark = colors["success"] != "#137333"
            accent = "#64b5f6" if dark else "#0b57d0"
            renderer.set_property("foreground-set", False)
            color = {
                "success": colors["success"],
                "warning": colors["warning"],
                "error": colors["error"],
                "info": accent,
            }.get(tone)
            escaped = escape_markup(text)
            if color:
                renderer.set_property("markup", f"<span foreground='{color}' weight='bold'>{escaped}</span>")
            else:
                renderer.set_property("text", text)

        def _on_query_tooltip(self, tree, x, y, keyboard, tooltip):
            context = tree.get_tooltip_context(x, y, keyboard)
            if not context or not context[0]:
                return False
            _ok, _x, _y, model, path, iterator = context
            tooltip.set_text(model[iterator][6])
            tree.set_tooltip_row(tooltip, path)
            return True

        def _on_filter_changed(self, *_):
            self._rebuild_rows()

        def _update_empty_state(self):
            has_rows = bool(self.rows)
            self.empty_label.set_visible(not has_rows)
            self.scroller.set_visible(has_rows)

        def _on_row_expansion(self, tree, iterator, path, expanded):
            if not self._restoring_expansion:
                self._expansion_state[self.store[iterator][8]] = expanded

        def _rebuild_rows(self, *, now: float | None = None):
            provider_filter = self.provider_filter.get_active_id() or "all"
            self.rows = build_timeline_rows(self._tasks, provider_filter=provider_filter, now=now)
            self._restoring_expansion = True
            self.store.clear()
            parents = timeline_parent_ids(self.rows)
            by_id = {row.task_id: row for row in self.rows}
            iterators = {}
            groups = {}

            def append_row(row):
                if row.task_id in iterators:
                    return iterators[row.task_id]
                parent_id = parents.get(row.task_id)
                if parent_id:
                    parent = append_row(by_id[parent_id])
                else:
                    category = "Quota pings" if row.source == "ping" else "Messages & goals"
                    group_id = "group:" + category
                    if group_id not in groups:
                        groups[group_id] = self.store.append(None, ["", "", "", category, "", "", category, "muted", group_id])
                    parent = groups[group_id]
                iterator = self.store.append(parent, [row.when_text, row.provider_label,
                    row.operation_label, row.target_title, row.state_label, row.conditions_text,
                    row.tooltip_text, row.state_tone, row.task_id])
                iterators[row.task_id] = iterator
                return iterator

            for row in self.rows:
                append_row(row)
            def restore_expansion(model, path, iterator, *_):
                node_id = model[iterator][8]
                if self._expansion_state.get(node_id, True):
                    self.tree.expand_row(path, False)
            self.store.foreach(restore_expansion)
            self._restoring_expansion = False
            self.summary_label.set_text(timeline_summary_text(self.rows))
            self._update_empty_state()

        def apply_tasks(self, tasks: Sequence[ScheduledTask], *, now: float | None = None) -> None:
            self._tasks = list(tasks)
            self._rebuild_rows(now=now)

        def refresh(self, *_, use_worker: bool | None = None) -> None:
            """Collect scheduled tasks (via ``storage_worker`` when enabled) and update view."""
            should_use_worker = (self._storage_worker is not None) if use_worker is None else bool(use_worker)
            config = self._config_loader() if self._config_loader is not None else None
            resets = dict(self._quota_resets_provider() or {}) if self._quota_resets_provider is not None else {}

            def load():
                return collect_scheduled_tasks(config=config, quota_resets=resets)

            if should_use_worker and self._storage_worker is not None:
                self._storage_worker.submit("timeline", load, self.apply_tasks)
            else:
                self.apply_tasks(load())

    class UpcomingTimelineDialog(Gtk.Window):
        """Resizable non-modal window hosting :class:`UpcomingTimelineView`."""

        def __init__(
            self,
            parent: Gtk.Window | None = None,
            *,
            config_loader: Callable[[], Any] | None = None,
            quota_resets_provider: Callable[[], Mapping[str, float]] | None = None,
            storage_worker=None,
        ) -> None:
            super().__init__(title="Upcoming operations timeline")
            self.closed = False
            if parent is not None:
                self.set_transient_for(parent)
            self.set_default_size(940, 440)
            self.set_size_request(640, 300)
            container = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
            self.timeline_view = UpcomingTimelineView(
                config_loader=config_loader,
                quota_resets_provider=quota_resets_provider,
                storage_worker=storage_worker,
            )
            container.pack_start(self.timeline_view, True, True, 0)
            self.add(container)
            self.connect("key-press-event", self._on_key_press)
            self.connect("destroy", self._on_destroy)
            self.timeline_view.refresh()

        def _on_key_press(self, _widget, event) -> bool:
            if event.keyval == Gdk.KEY_Escape:
                self.destroy()
                return True
            if event.keyval == Gdk.KEY_r and (event.state & Gdk.ModifierType.CONTROL_MASK):
                self.timeline_view.refresh(use_worker=False)
                return True
            return False

        def _on_destroy(self, *_):
            self.closed = True

    _GTK_CLASSES["UpcomingTimelineView"] = UpcomingTimelineView
    _GTK_CLASSES["UpcomingTimelineDialog"] = UpcomingTimelineDialog
    return _GTK_CLASSES


def show_upcoming_timeline_dialog(
    parent,
    *,
    config_loader: Callable[[], Any] | None = None,
    quota_resets_provider: Callable[[], Mapping[str, float]] | None = None,
    storage_worker=None,
):
    """Open or focus the single ``UpcomingTimelineDialog`` attached to ``parent``."""
    existing = getattr(parent, "timeline_dialog", None)
    if existing is not None and not getattr(existing, "closed", True):
        existing.timeline_view.refresh()
        existing.present()
        return existing
    dialog_cls = _build_gtk_classes()["UpcomingTimelineDialog"]
    dialog = dialog_cls(
        parent,
        config_loader=config_loader,
        quota_resets_provider=quota_resets_provider,
        storage_worker=storage_worker,
    )
    dialog.show_all()
    if parent is not None:
        parent.timeline_dialog = dialog
    return dialog


def __getattr__(name: str):
    if name in {"UpcomingTimelineView", "UpcomingTimelineDialog"}:
        return _build_gtk_classes()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "TimelineRow",
    "build_timeline_rows",
    "format_timeline_when",
    "lifecycle_state_display",
    "operation_display_label",
    "show_upcoming_timeline_dialog",
    "timeline_summary_text",
]
