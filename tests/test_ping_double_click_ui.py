"""Quota-ping row mouse interaction."""
import os
import pytest
from test_ping_ui import run_ui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_ping_row_double_click_edits_without_selecting_or_activating_controls():
    run_ui(r'''
store=PingStore();store.save(PingConfig(id='one',provider='codex',label='Editable'))
store.save(PingConfig(id='two',provider='codex',label='Second'))
w=make();p=w.recipient_panel;group=p.ping_group
try:
    p.show_quota_pings_tab();pump(w)
    row=group.rows['one'];calls=[]
    group.edit_ping=lambda key:calls.append(key)
    p.select_recipient(a.key);before=set(p.selected_keys);p.show_quota_pings_tab();pump(w)
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    def double(widget):
        x,y=pos(widget,w)
        subprocess.run(['xdotool','mousemove','--window',xid,str(x+widget.get_allocated_width()//2),str(y+widget.get_allocated_height()//2),'click','--repeat','2','--delay','80','1'],check=True);pump(w)
    double(row.title_label)
    assert calls==['one']
    assert p.selected_keys==before and group.ping_list.get_selected_rows()==[]
    assert not row.get_can_focus() and not row.get_activatable()
    group.ping_now=lambda *args:None
    group.delete_ping=lambda *args,**kwargs:None
    for button in (row.on_button,row.pause_button,row.ping_now_button,row.delete_button):
        calls.clear();double(button);assert calls==[]
    calls.clear();double(row.edit_button);assert calls==['one','one']
    other=group.rows['two']
    calls.clear();double(other.title_label);assert calls==['two']
    calls.clear();double(other.pause_button);assert calls==[]
    calls.clear()
    w.set_focus(None)
    for key in ('Return','Delete','space'):
        subprocess.run(['xdotool','key',key],check=True)
    pump(w);assert calls==[]
finally:w.destroy()
''')
