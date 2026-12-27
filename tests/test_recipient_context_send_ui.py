"""Target-only context send uses the ordinary delivery safeguards."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_context_send_uses_clicked_target_without_changing_selection():
    run_gui(r'''
from recharge_ai_task import target_ui,manual_goal_continuation as manual
from recharge_ai_task.target_delivery import DeliveryResult
w=make();p=w.recipient_panel;sent=[]
try:
    w.update_recipient(replace(a,send_prompt=True,send_goal=False,custom_prompt='Clicked message'))
    w.update_recipient(replace(b,send_prompt=True,send_goal=False,custom_prompt=''))
    p.select_recipient(b.key);pump(w)
    selected_before=set(p.selected_keys)
    manual.capture_goals=lambda targets:{}
    target_ui.send_signals=lambda targets,text,**kw: sent.append((tuple(targets),text,kw)) or [DeliveryResult(t,True,'accepted') for t in targets]
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    x,y=pos(p.rows[a.key].title,w)
    subprocess.run(['xdotool','mousemove','--window',xid,str(x+10),str(y+10),'click','3'],check=True);pump(w)
    assert p.selected_keys==selected_before and p.selected_key==b.key
    assert p.target_context_menu.get_visible()
    subprocess.run(['xdotool','key','Down','Return'],check=True);pump(w)
    assert len(sent)==1 and [t.key for t in sent[0][0]]==[a.key]
    assert sent[0][0][0].custom_prompt=='Clicked message' and sent[0][2]['manual'] is True
    assert p.selected_keys==selected_before and p.selected_key==b.key
finally:w.destroy()
''')


def test_context_send_obeys_target_actions_busy_and_active_page():
    run_gui(r'''
w=make();p=w.recipient_panel;calls=[]
try:
    w._work=lambda *args,**kwargs:calls.append(True)
    w.update_recipient(replace(a,send_prompt=False,send_goal=False))
    w.send_recipient(a.key);assert not calls
    w.update_recipient(replace(a,send_prompt=True,send_goal=False,custom_prompt='Ready'))
    w.busy=True;w.send_recipient(a.key);w.busy=False;assert not calls
    p.show_quota_pings_tab();w.send_recipient(a.key);assert not calls
    p.show_chat_tab();w.send_recipient(a.key);assert calls==[True]
finally:w.destroy()
''')


def test_context_send_over_second_row_control_keeps_target_identity():
    run_gui(r'''
from recharge_ai_task import target_ui,manual_goal_continuation as manual
from recharge_ai_task.target_delivery import DeliveryResult
w=make();p=w.recipient_panel;sent=[]
try:
    w.update_recipient(replace(a,send_prompt=True,send_goal=False,custom_prompt='A'))
    w.update_recipient(replace(b,send_prompt=True,send_goal=False,custom_prompt='B'))
    p.select_recipient(a.key);pump(w)
    before=set(p.selected_keys)
    manual.capture_goals=lambda targets:{}
    target_ui.send_signals=lambda targets,text,**kw: sent.append(tuple(targets)) or [DeliveryResult(t,True,'accepted') for t in targets]
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    x,y=pos(p.rows[b.key].remove,w)
    subprocess.run(['xdotool','mousemove','--window',xid,str(x+5),str(y+5),'click','3'],check=True);pump(w)
    assert p.target_context_menu.get_visible()
    subprocess.run(['xdotool','key','Down','Return'],check=True);pump(w)
    assert len(sent)==1 and [t.key for t in sent[0]]==[b.key]
    assert b.key in w.selected and p.selected_keys==before
finally:w.destroy()
''')


def test_context_send_after_scrolling_uses_visible_row():
    run_gui(r'''
from recharge_ai_task import target_ui,manual_goal_continuation as manual
from recharge_ai_task.target_delivery import DeliveryResult
w=make();p=w.recipient_panel;sent=[]
try:
    targets=[replace(a,id=f'row-{i}',title=f'Row {i}',send_prompt=True,send_goal=False,custom_prompt=f'Message {i}') for i in range(8)]
    for target in targets:w.update_recipient(target)
    p.select_recipient(a.key);pump(w)
    before=set(p.selected_keys)
    adj=p.list_scroller.get_vadjustment();adj.set_value(adj.get_upper()-adj.get_page_size());pump(w)
    target=targets[-1];row=p.rows[target.key]
    manual.capture_goals=lambda targets:{}
    target_ui.send_signals=lambda targets,text,**kw: sent.append(tuple(targets)) or [DeliveryResult(t,True,'accepted') for t in targets]
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    x,y=pos(row.title,w);sx,sy=pos(p.list_scroller,w)
    assert sy<=y<sy+p.list_scroller.get_allocated_height()
    subprocess.run(['xdotool','mousemove','--window',xid,str(x+10),str(y+5),'click','3'],check=True);pump(w)
    assert p.target_context_menu.get_visible()
    subprocess.run(['xdotool','key','Down','Return'],check=True);pump(w)
    assert len(sent)==1 and [t.key for t in sent[0]]==[target.key]
    assert p.selected_keys==before
finally:w.destroy()
''')
