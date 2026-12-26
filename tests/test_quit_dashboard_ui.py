"""The dashboard Quit button uses the tray's complete shutdown path."""
import os
import subprocess
import sys

import pytest


@pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')
def test_quit_button_below_settings_stops_tray_and_controller():
    result = subprocess.run([sys.executable, '-c', r'''
from gi.repository import GLib
from recharge_ai_task import tray, target_ui, tray_control
from recharge_ai_task.targets import Inventory

tray.is_autostart_enabled = lambda: False
target_ui.discover_targets = lambda: Inventory([])
target_ui.discover_codex = lambda _: 'offline'
target_ui.fetch_quota = lambda _: (_ for _ in ()).throw(RuntimeError('offline fixture'))
class FixtureIcon:
    def __init__(self, *args, **kwargs):
        self.loop = GLib.MainLoop()
        self.stopped = False
    def run(self): self.loop.run()
    def stop(self):
        self.stopped = True
        self.loop.quit()
    def update_menu(self): pass
tray.icon_class = lambda _: FixtureIcon
app = tray.TrayApp()
app._launch_saved_desktop = lambda: None
app._restore_monitoring = lambda: None
errors = []
original_stop = app._ping_scheduler.stop
scheduler_stops = []
def stop_scheduler():
    scheduler_stops.append(True)
    original_stop()
app._ping_scheduler.stop = stop_scheduler

def click():
    try:
        picker = app._picker
        assert picker is not None and picker.get_visible()
        children = picker.brand_area.get_children()
        assert children.index(picker.quit_button) == children.index(picker.settings_button) + 1
        assert 'tray and monitoring' in picker.quit_button.get_tooltip_text()
        assert tray_control.control_path().exists()
        picker.quit_button.clicked()
    except Exception:
        import traceback
        errors.append(traceback.format_exc())
        app.exit_app(app._icon)
    return False
GLib.timeout_add(500, click)
app.run(show_gui=True)
assert not errors, errors
assert app._icon.stopped and app._picker.closed and scheduler_stops
assert not tray_control.control_path().exists()
'''], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
