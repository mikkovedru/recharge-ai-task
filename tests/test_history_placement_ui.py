"""History appears once in the program-log header."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_history_centered_in_program_log_header_and_activates():
    run_gui(r'''
w=make()
try:
    assert w.history_button.get_parent() is w.log_header
    children=w.log_header.get_children()
    assert children.count(w.history_button)==1
    assert children.index(w.log_title)<children.index(w.history_button)<children.index(w.save_log_button)
    for width,height in ((1440,980),(1000,760)):
        w.resize(width,height);pump(w)
        title_x=pos(w.log_title,w.log_header)[0]+w.log_title.get_allocated_width()
        save_x=pos(w.save_log_button,w.log_header)[0]
        center=pos(w.history_button,w.log_header)[0]+w.history_button.get_allocated_width()/2
        assert abs(center-(title_x+save_x)/2)<=4,(title_x,center,save_x)
        assert w.history_button.get_mapped()
    calls=[]
    w.history_button.connect('clicked',lambda *_:calls.append(True))
    # Replace the connected handler before emitting the button action.
    w.history_button.handler_block_by_func(w.open_history)
    click(w.history_button,w)
    assert calls==[True]
    subprocess.run(['xdotool','key','ctrl+shift+h'],check=True);pump(w)
    assert calls==[True,True]
finally:w.destroy()
''')
