"""Provider tab ordering rules, with GTK checks opt-in under test_gui.py."""

import os
import subprocess
import sys

import pytest

from recharge_ai_task.provider_ordering import ordered_provider_keys


def _run_native(body):
    source = "import gi\ngi.require_version('Gtk', '3.0')\ngi.require_version('Gdk', '3.0')\n" + body
    result = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_provider_order_defaults_to_display_name_and_keeps_all_first():
    assert ordered_provider_keys() == [
        'all', 'antigravity', 'claude', 'codex', 'gemini', 'muse', 'opencode'
    ]


def test_provider_count_order_uses_total_then_non_ping_targets_then_name():
    totals = {'codex': 4, 'claude': 4, 'gemini': 5, 'muse': 4, 'opencode': 4}
    targets = {'codex': 2, 'claude': 1, 'gemini': 1, 'muse': 1, 'opencode': 1}
    assert ordered_provider_keys(total_counts=totals, target_counts=targets) == [
        'all', 'gemini', 'codex', 'claude', 'muse', 'opencode', 'antigravity'
    ]


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')
def test_provider_buttons_reorder_preserves_active_filter():
    _run_native('''
from recharge_ai_task.provider_ui import ProviderButtons
buttons = ProviderButtons(active='claude', purpose=None)
buttons.set_provider_order({'codex': 4, 'claude': 2}, {'codex': 1, 'claude': 2})
ordered = [child.get_child().provider_key for child in buttons.get_children()]
assert ordered == buttons.order
assert buttons.get_active_id() == 'claude'
buttons.destroy()
''')


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')
def test_provider_buttons_without_all_uses_display_order_for_home_end_and_arrows():
    _run_native('''
from gi.repository import Gdk
from recharge_ai_task.provider_ui import ProviderButtons
from types import SimpleNamespace
buttons = ProviderButtons(active='codex', include_all=False, purpose=None)
assert buttons.order == ['antigravity', 'claude', 'codex', 'gemini', 'muse', 'opencode']
buttons._keys(buttons.buttons['codex'], SimpleNamespace(keyval=Gdk.KEY_Home), 'codex')
assert buttons.get_active_id() == 'antigravity'
buttons._keys(buttons.buttons['antigravity'], SimpleNamespace(keyval=Gdk.KEY_Right), 'antigravity')
assert buttons.get_active_id() == 'claude'
buttons._keys(buttons.buttons['claude'], SimpleNamespace(keyval=Gdk.KEY_End), 'claude')
assert buttons.get_active_id() == 'opencode'
buttons.destroy()
''')


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')
def test_provider_buttons_count_reshuffle_updates_visual_sort_and_keeps_filter():
    _run_native('''
from recharge_ai_task.provider_ui import ProviderButtons
buttons = ProviderButtons(active='claude', purpose=None)
buttons.set_provider_order({'codex': 4, 'claude': 2}, {'codex': 1, 'claude': 2})
assert buttons.order == ['all', 'codex', 'claude', 'antigravity', 'gemini', 'muse', 'opencode']
assert buttons.get_active_id() == 'claude'
assert [child.get_child().provider_key for child in buttons.get_children()] == buttons.order
buttons.destroy()
''')
