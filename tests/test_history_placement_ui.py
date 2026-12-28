"""History and Timeline share the centered program-log header group."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_history_timeline_group_centered_in_program_log_header_and_activates():
    run_gui(r'''
w=make()
try:
    group=w.history_button.get_parent()
    assert group is w.timeline_button.get_parent()
    assert group.get_parent() is w.log_header
    assert group.get_children()==[w.history_button,w.timeline_button]
    assert w.history_button.get_parent() is group and w.timeline_button.get_parent() is group
    for width,height in ((1440,980),(900,700)):
        w.resize(width,height);pump(w)
        title_x=pos(w.log_title,w.log_header)[0]+w.log_title.get_allocated_width()
        save_x=pos(w.save_log_button,w.log_header)[0]
        group_x=pos(group,w.log_header)[0]
        group_right=group_x+group.get_allocated_width()
        center=group_x+group.get_allocated_width()/2
        assert abs(center-(title_x+save_x)/2)<=4,(width,title_x,center,save_x)
        assert group_x>=title_x and group_right<=save_x,(width,title_x,group_x,group_right,save_x)
        history_right=pos(w.history_button,group)[0]+w.history_button.get_allocated_width()
        timeline_x=pos(w.timeline_button,group)[0]
        assert timeline_x-history_right<=10,(history_right,timeline_x)
        assert w.history_button.get_mapped() and w.timeline_button.get_mapped()
    calls=[]
    w.history_button.connect('clicked',lambda *_:calls.append(True))
    w.history_button.handler_block_by_func(w.open_history)
    click(w.history_button,w)
    assert calls==[True]
    subprocess.run(['xdotool','key','ctrl+shift+h'],check=True);pump(w)
    assert calls==[True,True]
    timeline_calls=[]
    w.timeline_button.connect('clicked',lambda *_:timeline_calls.append(True))
    w.timeline_button.handler_block_by_func(w.open_timeline)
    click(w.timeline_button,w)
    assert timeline_calls==[True]
    subprocess.run(['xdotool','key','ctrl+shift+t'],check=True);pump(w)
    assert timeline_calls==[True,True]
finally:w.destroy()
''')
