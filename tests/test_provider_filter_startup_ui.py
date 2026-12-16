"""The saved chat filter survives startup before the first chat inventory."""
import os

import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')


def test_saved_provider_filter_survives_slow_first_inventory():
    run_gui(r'''
import threading
c=replace(b,id='c',title='Claude chat',provider='claude')
config=AppConfig.load();config.desktop_targets+=[c.to_dict()];config.chat_provider_filter='claude';config.save()
released=threading.Event()
def slow_discovery():
    released.wait(10)
    return Inventory([a,b,c],providers=('codex','claude'),installed_providers=('codex','claude'))
target_ui.discover_targets=slow_discovery
target_ui.fetch_claude_quota=lambda:Quota('Claude',RateWindow(20,300,9999999999),None,False)
w=target_ui.TargetPicker(quit_on_close=False)
w.set_accept_focus(False);w.set_focus_on_map(False);w.show_all()
try:
    end=time.monotonic()+2.5  # Several one-second status renders before discovery finishes.
    while time.monotonic()<end:
        while Gtk.events_pending():Gtk.main_iteration_do(False)
        time.sleep(.01)
    assert not w.inventory_seen
    assert w.provider_filter.get_active_id()=='claude'
    assert AppConfig.load().chat_provider_filter=='claude'
    assert 'not detected' not in w.quota_label.get_text()
    released.set();pump(w,.5)
    assert w.inventory_seen
    assert w.provider_filter.get_active_id()=='claude'
    assert AppConfig.load().chat_provider_filter=='claude'
finally:
    released.set();w.destroy()
''')
