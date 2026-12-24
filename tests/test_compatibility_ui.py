"""Unit and Xvfb GTK GUI tests for the provider compatibility dashboard view."""
from __future__ import annotations

import dataclasses
import os

import pytest

from recharge_ai_task.compatibility_ui import (
    CAPABILITY_COLUMNS,
    ProviderCompatibilityRow,
    build_compatibility_rows,
    capability_cell_text,
    compatibility_summary_text,
    format_provider_detail_text,
)
from recharge_ai_task.provider_registry import PROVIDER_REGISTRY, ProviderCapabilities


def test_capability_columns_cover_all_provider_capabilities_fields():
    bool_fields = {f.name for f in dataclasses.fields(ProviderCapabilities) if f.name != "notes"}
    column_attrs = {attr for attr, _label, _tip in CAPABILITY_COLUMNS}
    assert column_attrs == bool_fields
    assert capability_cell_text(True) == "✓"
    assert capability_cell_text(False) == "—"


def test_build_compatibility_rows_reflects_registry_status_and_permissions():
    rows = build_compatibility_rows(
        installed_providers=("codex", "claude"),
        provider_details={"codex": "codex 1.2.3", "claude": "claude 2.0"},
        paused_providers=("claude",),
    )
    assert [r.provider for r in rows] == list(PROVIDER_REGISTRY)
    assert all(isinstance(r, ProviderCompatibilityRow) for r in rows)

    by_name = {r.provider: r for r in rows}
    assert by_name["codex"].status_label == "Installed"
    assert by_name["codex"].status_tone == "success"
    assert by_name["codex"].probe_detail == "codex 1.2.3"
    assert by_name["codex"].capabilities["native_queue"] is True
    assert by_name["codex"].capabilities["native_queue_cancellation"] is False

    assert by_name["claude"].status_label == "Paused"
    assert by_name["claude"].status_tone == "warning"
    assert "Forbidden CLI flags:" in by_name["claude"].permission_summary

    assert by_name["gemini"].status_label == "Not detected"
    assert by_name["gemini"].status_tone == "muted"
    assert "Unsupported:" in by_name["gemini"].tooltip_text

    summary = compatibility_summary_text(rows)
    assert f"{len(PROVIDER_REGISTRY)} providers:" in summary
    assert "2 installed" in summary
    assert "1 paused" in summary

    detail = format_provider_detail_text(by_name["codex"])
    assert "codex 1.2.3" in detail
    assert "Permission contract:" in detail


@pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK/X11")
def test_gtk_compatibility_button_dialog_selection_refresh_and_escape():
    from test_monitoring_status_ui import run_gui

    run_gui(r'''
from recharge_ai_task.compatibility_ui import ProviderCompatibilityDialog
from recharge_ai_task.provider_registry import PROVIDER_REGISTRY

target_ui.installation_details = lambda: {"codex": "codex v9.9", "claude": "claude v1.1"}
w = make()
try:
    assert "Ctrl+Shift+D" in (w.compatibility_button.get_tooltip_text() or "")
    w.compatibility_button.clicked()
    w.flush_storage_worker(timeout=2.0)
    pump(w)
    dlg = w.compatibility_dialog
    assert isinstance(dlg, ProviderCompatibilityDialog) and not dlg.closed
    assert w.open_compatibility() is dlg

    view = dlg.compatibility_view
    assert len(view.rows) == len(PROVIDER_REGISTRY)
    assert len(view.store) == len(PROVIDER_REGISTRY)

    # Select Claude row and confirm details pane updates.
    claude_it = next(row.iter for row in view.store if row[0] == "claude")
    view.tree.get_selection().select_iter(claude_it); pump(w)
    assert "claude" in view.detail_label.get_text().lower()
    assert "Permission contract:" in view.detail_label.get_text()

    view.refresh_button.clicked(); pump(w)
    assert len(view.rows) == len(PROVIDER_REGISTRY)

    esc = Gdk.EventKey()
    esc.type = Gdk.EventType.KEY_PRESS
    esc.keyval = Gdk.KEY_Escape
    esc.state = 0
    assert dlg._on_key_press(dlg, esc) is True
    assert dlg.closed is True
finally:
    w.destroy()
''')
