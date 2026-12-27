from recharge_ai_task import quota
from recharge_ai_task import target_ui_helpers
from recharge_ai_task.quota import RateWindow, Quota, format_quota, format_reset_time
import pytest


@pytest.mark.parametrize('used,left', [(0,100),(40,60),(85,15),(100,0),(105,0),(-5,100)])
def test_quota_uses_clamped_remaining_percent(used,left):
    window=RateWindow(used,300,1999999999)
    assert window.remaining_percent==left
    assert f'{left}% left' in format_quota(Quota('test',window,None,False))
    assert '% used' not in format_quota(Quota('test',window,None,False))


def test_quota_reset_time_uses_numeric_month_and_comma(monkeypatch):
    local = (2026, 12, 29, 7, 27, 33, 1, 363, -1)
    monkeypatch.setattr(quota.time, "localtime", lambda _timestamp: local)
    assert format_reset_time(0) == "Tue 29.12, 07:27:33"


def test_blocked_quota_summary_uses_quota_reset_time_format(monkeypatch):
    local = (2026, 12, 29, 7, 27, 33, 1, 363, -1)
    monkeypatch.setattr(quota.time, "localtime", lambda _timestamp: local)
    window = RateWindow(100, 300, 1234)
    text = format_quota(Quota("test", window, None, False))
    assert "next reset at Tue 29.12, 07:27:33" in text


def test_target_quota_row_uses_quota_reset_time_format(monkeypatch):
    local = (2026, 12, 29, 7, 27, 33, 1, 363, -1)
    monkeypatch.setattr(quota.time, "localtime", lambda _timestamp: local)
    window = RateWindow(20, 300, 1234)
    text = target_ui_helpers.format_quota_window_markup(
        Quota("test", window, None, False), window,
        {"success": "#0", "warning": "#0", "error": "#0"}, now=1000,
    )
    assert "resets Tue 29.12, 07:27:33" in text
