"""Both editors stay live through the real tray controller and quota worker."""
import os
import subprocess
import sys

import pytest

from test_monitoring_status_ui import BOOT

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')


def test_typing_default_and_custom_keeps_real_monitor_and_delivers_latest_text():
    source = 'from recharge_ai_task.tray_control import request as real_request\n' + BOOT + r'''
import threading
from recharge_ai_task import tray,watch,target_delivery
from recharge_ai_task.activity import ActivityLog

def wait_until(check, timeout=6):
    deadline=time.monotonic()+timeout
    while not check():
        assert time.monotonic()<deadline,'Timed out waiting for monitor fixture'
        while Gtk.events_pending():Gtk.main_iteration_do(False)
        time.sleep(.005)

available=threading.Event()
sent=[]
def quota(_):
    return Quota('fixture',RateWindow(0 if available.is_set() else 100,300,9999999999),None,not available.is_set())
watch.discover_codex=lambda _:'fixture'
watch.fetch_quota=quota
target_delivery._send_thread=lambda target,text:sent.append((target.id,text))
default=replace(a,send_prompt=True,send_goal=False,custom_prompt=None)
custom=replace(b,custom_prompt='Original custom')
AppConfig(continue_prompt='Original default',grace_seconds=30,poll_seconds=1,
          desktop_targets=[default.to_dict(),custom.to_dict()]).save()
ActivityLog()
requests=[]
def request(command='status',**kwargs):
    requests.append(command)
    return real_request(command,**kwargs)
target_ui.tray_control.request=request
app=tray.TrayApp()
server=tray_control.ControlServer(app.control)
server.start()
w=None
try:
    real_request('start-watch')
    wait_until(lambda:app._watch_state and app._watch_state.progress.get('phase')=='waiting_quota')
    w=make();w.set_accept_focus(True);w.set_focus_on_map(True)
    w.recipient_panel.select_recipient(custom.key);pump(w)
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True,timeout=5)
    wait_until(lambda:w.watch_label.get_text()=='On')
    worker,stop,state=app._watch_thread,app._watch_stop,app._watch_state
    seen=state.seen_resets.copy()
    transitions=[]
    requests.clear()
    render=w._render_runtime
    def track(*args,**kwargs):
        render(*args,**kwargs)
        transitions.append(w.watch_label.get_text())
    w._render_runtime=track
    def type_text(editor,text):
        editor.grab_focus();pump(w,.03)
        subprocess.run(['xdotool','key','ctrl+a','type','--clearmodifiers','--delay','8','--',text],check=True,timeout=5)
        pump(w,.06)
        assert w.watch_label.get_text()=='On'
    type_text(w.signal,'Default while blocked')
    type_text(w.recipient_panel.message,'Custom while blocked')
    pump(w,.8)  # Longer than the restart debounce: text must not replace it.
    assert app._watch_thread is worker and app._watch_state is state
    assert not stop.is_set() and not app.control('status')['restarting']
    assert state.seen_resets==seen and not sent
    available.set();stop.wake()
    wait_until(lambda:state.progress.get('phase')=='grace_period')
    grace=state.wake_at
    type_text(w.signal,'Latest default')
    type_text(w.recipient_panel.message,'Latest custom')
    w.recipient_panel.once.set_active(True);pump(w,.8)
    assert state.wake_at==grace and app._watch_thread is worker and not stop.is_set()
    assert not app.control('status')['restarting']
    assert w.custom_message_status(w.selected[custom.key])[0]=='saved'
    assert 'Reloading' not in transitions,transitions
    assert 'On' in transitions and not sent
    assert 'reload' not in requests,requests
    saved=AppConfig.load()
    assert saved.continue_prompt=='Latest default'
    assert next(t for t in saved.targets() if t.id==custom.id).custom_prompt=='Latest custom'
    # Expire only this fixture's grace deadline, then exercise the real sender
    # and allowance/one-use accounting against a recording transport.
    state.wake_at=time.time()-1;stop.wake()
    wait_until(lambda:len(sent)==2 and not state.pending)
    assert sorted(sent)==[(default.id,'Latest default'),(custom.id,'Latest custom')],sent
    assert app._watch_thread is worker and not stop.is_set()
    assert not any(e['status']=='failed' for e in ActivityLog().read())
    # Once consumption switches the editor to inheritance without a restart.
    w._summary();pump(w,.8)
    assert next(t for t in AppConfig.load().targets() if t.id==custom.id).custom_prompt is None
    assert app._watch_thread is worker and 'Reloading' not in transitions
finally:
    if w is not None:w.destroy()
    app.stop_service()
    if app._watch_thread:app._watch_thread.join(3)
    server.close()
'''
    result = subprocess.run([sys.executable, '-c', source], capture_output=True, text=True, timeout=35)
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'CRITICAL' not in result.stderr, result.stderr
