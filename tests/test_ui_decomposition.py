"""Focused unit tests for GTK-free followup_ui_helpers and target_ui_helpers modules."""
from __future__ import annotations

from dataclasses import replace

import pytest

from recharge_ai_task import followup_ui_helpers as fuh
from recharge_ai_task import target_ui_helpers as tuh
from recharge_ai_task.config import AppConfig
from recharge_ai_task.followup_store import FollowUpItem, QueueCapability
from recharge_ai_task.quota import Quota, RateWindow
from recharge_ai_task.targets import Target

_COLORS = {
    "success": "#137333",
    "warning": "#b06000",
    "error": "#b3261e",
}


def _target(**overrides) -> Target:
    base = Target(
        kind="thread",
        id="t-1",
        title="Demo chat",
        instance="/tmp/codex",
        cwd="/tmp/repo",
        provider="codex",
        project_name="Demo",
        status="Active",
        task_status="Idle",
        goal_status="No goal",
        send_prompt=True,
        send_goal=False,
    )
    return replace(base, **overrides)


def _followup(
    item_id: str,
    status: str = "queued",
    *,
    target_key: str = "codex:thread:t-1",
    kind: str = "message",
    trigger: str = "after_turn",
    mode: str = "watched",
    text: str = "Next step",
    detail: str = "",
) -> FollowUpItem:
    return FollowUpItem(
        id=item_id,
        target_key=target_key,
        provider="codex",
        kind=kind,
        trigger=trigger,
        text=text,
        delivery_mode=mode,
        position=0,
        status=status,
        detail=detail,
    )


# ---------------------------------------------------------------------------
# followup_ui_helpers (pure, zero GTK required)
# ---------------------------------------------------------------------------

def test_followup_escape_and_preview_truncation():
    assert fuh.escape_markup("""a & <b> "c" 'd'""") == "a &amp; &lt;b&gt; &quot;c&quot; &apos;d&apos;"
    assert fuh.truncate_preview("  line1\nline2  ", 40) == "line1 line2"
    truncated = fuh.truncate_preview("x" * 30, 10)
    assert len(truncated) == 10 and truncated.endswith("…")


def test_followup_badges_outcomes_and_feedback():
    assert "<b>Queued</b>" == fuh.followup_status_badge("queued", _COLORS)
    assert _COLORS["warning"] in fuh.followup_status_badge("dispatching", _COLORS)
    assert _COLORS["success"] in fuh.followup_status_badge("native_queued", _COLORS)
    assert _COLORS["error"] in fuh.followup_status_badge("uncertain", _COLORS)
    assert fuh.followup_outcome_level("failed") == "error"
    assert fuh.followup_outcome_level("skipped") == "warning"
    assert fuh.followup_outcome_level("sent") == "success"
    assert fuh.followup_feedback_markup("", "error", _COLORS) == ("", False)
    markup, is_markup = fuh.followup_feedback_markup("a < b", "error", _COLORS)
    assert is_markup is True and "a &lt; b" in markup
    assert fuh.followup_feedback_markup("plain", "normal", _COLORS) == ("plain", False)


def test_followup_strip_tab_banner_and_composer_options():
    native = _followup("1", mode="native", text="First")
    watched = _followup("2", mode="watched", kind="goal", trigger="after_goal", text="Second")
    failed = _followup("3", status="failed", text="Bad <step>", detail="boom")
    extra = _followup("4", text="Fourth")

    assert fuh.followup_strip_mode_text([native]) == "Native Codex"
    assert fuh.followup_strip_mode_text([watched]) == "Auto-watch"
    assert fuh.followup_strip_mode_text([native, watched]) == "Hybrid (Codex + Watch)"

    tab_text, level, passive = fuh.followup_tab_summary([native, failed], supported=True, target_present=True)
    assert tab_text == "Queued next (1) ⚠"
    assert level == "error" and passive is False
    tab_text_empty, level_empty, passive_empty = fuh.followup_tab_summary([], supported=False, target_present=True)
    assert tab_text_empty == "Queued next" and level_empty == "normal" and passive_empty is True

    strip = fuh.followup_row_strip_content([native, watched, failed, extra], [native, watched, extra], "failed", _COLORS)
    assert strip["is_error"] is True
    assert "Hybrid (Codex + Watch)" in strip["header_markup"]
    assert "Bad &lt;step&gt;" in strip["items_markup"]
    assert "+1 more queued…" in strip["items_markup"]
    primary_strip = fuh.followup_row_strip_content(
        [native, watched], [native, watched], "", _COLORS, original_message="Primary <message>")
    assert "#1</b> [Original message] Primary &lt;message&gt;" in primary_strip["items_markup"]
    once_strip = fuh.followup_row_strip_content(
        [native], [native], "", _COLORS, original_message="Primary", original_meta="Once")
    assert "#1</b> [Original message · Once] Primary" in once_strip["items_markup"]
    assert "#2</b> [Message · After turn]" in primary_strip["items_markup"]

    cap_ok = QueueCapability(True, True, False, True, "Supported summary")
    cap_no = QueueCapability(False, False, False, False, "", "Not supported <here>")
    assert fuh.followup_banner_content(None, cap_ok, _COLORS)[1] is False
    assert fuh.followup_banner_content(_target(), cap_ok, _COLORS) == ("Supported summary", False)
    banner, is_markup = fuh.followup_banner_content(_target(), cap_no, _COLORS)
    assert is_markup is True and "Not supported &lt;here&gt;" in banner

    kinds, triggers = fuh.followup_composer_options(True)
    assert [k for k, _ in kinds] == ["message", "goal"]
    assert [t for t, _ in triggers] == ["after_turn", "after_goal"]
    kinds_no, triggers_no = fuh.followup_composer_options(False)
    assert [k for k, _ in kinds_no] == ["message"]
    assert [t for t, _ in triggers_no] == ["after_turn"]


def test_followup_action_flags_meta_tooltip_and_dialog_copy():
    target = _target()
    q1 = _followup("q1", mode="native", text="First item")
    q2 = _followup("q2", mode="watched", text="Second item")
    nat = _followup("n1", status="native_queued", mode="native", text="In Codex", detail="sub-1")
    unc = _followup("u1", status="uncertain", text="Maybe sent")

    flags1 = fuh.followup_item_action_flags(q1, target, queued_ids=["q1", "q2"], editable=True)
    assert flags1["show_reorder"] is True and flags1["can_move_up"] is False and flags1["can_move_down"] is True
    assert flags1["show_push"] is True and flags1["show_edit"] is True and flags1["show_delete"] is True

    flags_nat = fuh.followup_item_action_flags(nat, target, queued_ids=["q1", "q2"], editable=True)
    assert flags_nat["show_stop_tracking"] is True and flags_nat["show_delete"] is False

    assert "#1 Message" in fuh.followup_item_meta_markup(q1, ["q1", "q2"], _COLORS)
    assert "Detail: sub-1" in fuh.followup_item_tooltip(nat)
    assert "remote queue cancellation" in fuh.stop_tracking_dialog_copy(nat)[2]
    assert "unconfirmed" in fuh.stop_tracking_dialog_copy(unc)[1]
    assert "may still run" in fuh.stop_tracking_feedback_message("native_queued")
    assert "Inspect the chat" in fuh.stop_tracking_feedback_message("uncertain")
    assert fuh.new_chat_model_summary(_target(kind="new_chat", new_chat={"model": "o3", "effort": "high"})) == "Model: o3 · Effort: high"
    assert fuh.followup_list_height_for_count(10, 30) == 156
    assert fuh.clamp_followup_list_height(2000, 30) == 900
    assert fuh.clamp_followup_list_height(5, 30) == 30


# ---------------------------------------------------------------------------
# target_ui_helpers (pure, zero GTK required)
# ---------------------------------------------------------------------------

def test_target_filtering_badges_and_selection_summary():
    assert tuh.provider_display_name("muse") == "Muse Code"
    assert tuh.provider_display_name("gemini") == "gemini"
    assert tuh.goal_row_available("thread", "codex") is True
    assert tuh.goal_row_available("window", "codex") is False
    assert tuh.target_goal_toggle_allowed(_target(kind="new_chat", new_chat={"goal": "Finish"})) is True
    assert tuh.target_goal_toggle_allowed(_target(kind="new_chat", new_chat={})) is False

    t1 = _target(send_prompt=True, send_goal=True, last_active_at=1700000000.0)
    row = tuh.format_target_row_values(t1, choice=t1, is_live=True, is_selected=True)
    assert len(row) == 19 and row[0] is True and row[12] is True and row[18] is True
    assert tuh.target_matches_filter("codex", "demo", row) is True
    assert tuh.target_matches_filter("claude", "demo", row) is False
    assert tuh.target_matches_filter("all", "nonexistent", row) is False

    counts, issues = tuh.summarize_followups([
        _followup("1", status="queued", target_key=t1.key),
        _followup("2", status="failed", target_key=t1.key),
        _followup("3", status="uncertain", target_key=t1.key),
    ])
    assert counts == {t1.key: 1}
    assert issues == {t1.key: "uncertain"}

    markup = tuh.target_title_markup("Chat <1>", "window", 2, "failed", _COLORS)
    assert markup is not None and "[Window]" in markup and "2 queued" in markup and "Chat &lt;1&gt;" in markup
    assert tuh.target_title_markup("Plain", "thread", 0, "", _COLORS) is None

    goal_markup, goal_fg = tuh.status_cell_presentation("Complete", is_goal=True, colors=_COLORS)
    assert "✓" in goal_markup and goal_fg is None

    summary, send_label = tuh.format_selection_summary([t1], counts)
    assert "1 target" in summary and "Send message: 1" in summary and "Resume goal: 1" in summary and "Queued next: 1" in summary
    assert send_label == "Send now\n(1 goals, 1 messages)"
    assert "Queued follow-ups: 1" in tuh.format_target_tooltip(row, followup_count=1)


def test_target_quota_runtime_inventory_and_custom_message_status():
    now = 1_700_000_000.0
    quota = Quota("codex", RateWindow(10, 300, now + 3661), RateWindow(90, 10080, None), False)
    text = tuh.format_quota_summary_markup(
        inventory_seen=True,
        installed_providers=("codex", "opencode"),
        quotas={"codex": quota},
        quota_errors={"codex": "timeout"},
        quota_interval=30,
        quota_error="Codex: timeout",
        colors=_COLORS,
        providers=("codex", "opencode", "gemini"),
        now=now,
    )
    assert "last known quota" in text
    assert "01:01:01" in text
    assert "window not started" in text
    assert "quota per model provider" in text
    assert "not detected" in text

    state, details, level, css_cls = tuh.format_runtime_status({"desktop_watch": True}, pending_settings=False)
    assert (state, level, css_cls) == ("On", "success", "watch-on")
    assert "on" in details.lower()
    state_off, _, level_off, cls_off = tuh.format_runtime_status(None, pending_settings=False)
    assert (state_off, level_off, cls_off) == ("Off", "error", "watch-off")

    assert "2 warning(s)" in tuh.format_inventory_status(5, 2, timestamp="12:00:00")
    assert b"frame.monitoring-card.watch-on" in tuh.build_monitoring_css(_COLORS)

    cfg = AppConfig()
    assert tuh.evaluate_custom_message_status(
        None, limit_config=cfg, load_saved_config=lambda: cfg, autosave_error="", apply_error="",
        runtime=None, watch_settings_fn=lambda c: c, watch_restart_settings_fn=lambda s: s,
    )[0] == "default"
    saved_target = _target(custom_prompt="Custom text", custom_prompt_once="")
    cfg_with_target = replace(cfg, desktop_targets=[saved_target.to_dict()])
    status, _ = tuh.evaluate_custom_message_status(
        saved_target, limit_config=cfg_with_target, load_saved_config=lambda: cfg_with_target,
        autosave_error="", apply_error="", runtime={"desktop_watch": False},
        watch_settings_fn=lambda _c: {}, watch_restart_settings_fn=lambda _s: {},
    )
    assert status == "saved"
    assert tuh.target_signature([saved_target], "hi") == tuh.target_signature([saved_target], "hi")


def test_gtk_ui_facade_reexport_parity():
    try:
        import gi
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
    except (ImportError, ValueError):
        pytest.skip("PyGObject / GTK 3 unavailable on this interpreter")
    from recharge_ai_task import recipient_ui, target_ui

    assert recipient_ui.StopTrackingDialog is fuh.StopTrackingDialog
    assert recipient_ui._new_chat_model_summary is fuh.new_chat_model_summary
    assert recipient_ui.followup_status_badge is fuh.followup_status_badge
    assert target_ui.goal_row_available is tuh.goal_row_available
    assert target_ui.target_signature is tuh.target_signature
    assert target_ui.TargetPicker._goal_row_available("thread", "codex") is True


def test_antigravity_summary_keeps_pool_order_disabled_and_missing_windows():
    now = 1_700_000_000
    quota = Quota('Antigravity',
        RateWindow(25, 10080, now + 86400, 'Gemini Weekly', group='Gemini'),
        RateWindow(10, 300, now + 3600, 'Gemini 5-hour', group='Gemini'), False,
        additional=(RateWindow(100, 10080, now + 86400, 'Claude/GPT Weekly', group='Claude/GPT'),
                    RateWindow(0, 300, 0, 'Claude/GPT 5-hour', group='Claude/GPT', disabled=True)))
    rows = tuh.format_provider_quota_rows("antigravity", quota, _COLORS, now=now)
    assert [row[0] for row in rows] == ['Gemini', 'Claude/GPT']
    assert rows[0][1].startswith('5h: 90% left')
    assert rows[0][2].startswith('Weekly: 75% left')
    assert '5h: disabled' in rows[1][1] and 'weekly limit reached' in rows[1][1]
    assert 'Weekly: 0% left' in rows[1][2]
    missing = replace(quota, secondary=None, additional=())
    rows = tuh.format_provider_quota_rows("antigravity", missing, _COLORS, now=now)
    assert rows[0][1] == '5h: unavailable'
    assert rows[1] == ('Claude/GPT', '5h: unavailable', 'Weekly: unavailable')


@pytest.mark.parametrize('provider', ['codex', 'claude', 'muse'])
def test_provider_summary_aligns_5h_weekly_without_relabeling_extra_windows(provider):
    now = 1_700_000_000
    quota = Quota('test', RateWindow(25, 10080, now + 86400), RateWindow(10, 300, now + 3600), False,
                  additional=(RateWindow(5, 1440, now + 6000, 'Daily'),))
    row, = tuh.format_provider_quota_rows(provider, quota, _COLORS, now=now)
    assert row[0] == '' and row[1].startswith('5h: 90% left') and row[2].startswith('Weekly: 75% left')
    extra = tuh.format_provider_quota_extras(provider, quota, _COLORS, now=now)
    assert 'Daily' in extra and '95% left' in extra and '5h:' not in extra
