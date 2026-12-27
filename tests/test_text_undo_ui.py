"""Exercise text undo with real GTK keyboard events."""
import os

import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK/X11')


def test_entry_and_textview_undo_redo_and_replacement():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo()
window=Gtk.Window(); box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
window.add(box); entry=Gtk.Entry(); view=Gtk.TextView(); box.pack_start(entry,False,False,0);box.pack_start(view,True,True,0)
window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
def key(*args):
    subprocess.run(['xdotool',*args],check=True);pump(window)
try:
    entry.grab_focus();pump(window);key('type','abc')
    assert entry.get_text()=='abc'
    key('key','ctrl+z');assert entry.get_text()=='ab',(entry.get_text(),getattr(entry,'_recharge_undo_controller',None) and entry._recharge_undo_controller.undo_stack)
    key('key','ctrl+y');assert entry.get_text()=='abc'
    entry.set_text('other');key('key','ctrl+z');assert entry.get_text()=='other'
    view.grab_focus();pump(window);key('type','abc')
    buf=view.get_buffer()
    def text(): return buf.get_text(*buf.get_bounds(),True)
    assert text()=='abc'
    key('key','ctrl+z');assert text()=='ab'
    key('key','ctrl+shift+z');assert text()=='abc'
    buf.set_text('other');key('key','ctrl+z');assert text()=='other'
finally: window.destroy()
''')


def test_context_menu_and_read_only_text():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo()
window=Gtk.Window();box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL);window.add(box)
entry=Gtk.Entry();readonly=Gtk.TextView(editable=False);box.pack_start(entry,False,False,0);box.pack_start(readonly,True,True,0)
window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
try:
    entry.grab_focus();pump(window)
    subprocess.run(['xdotool','type','abc'],check=True);pump(window)
    menu=Gtk.Menu();entry.emit('populate-popup',menu);items=menu.get_children()
    assert [item.get_label() for item in items[:2]]==['Undo','Redo']
    assert items[0].get_sensitive() and not items[1].get_sensitive()
    items[0].activate();assert entry.get_text()=='ab'
    menu=Gtk.Menu();entry.emit('populate-popup',menu);items=menu.get_children()
    assert items[1].get_sensitive();items[1].activate();assert entry.get_text()=='abc'
    Gtk.Clipboard.get(Gdk.SELECTION_CLIPBOARD).set_text('XYZ',-1)
    subprocess.run(['xdotool','key','ctrl+v'],check=True);pump(window)
    assert entry.get_text()=='abcXYZ'
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window)
    assert entry.get_text()=='abc'
    readonly.grab_focus();pump(window)
    assert not hasattr(readonly,'_recharge_undo_controller')
finally: window.destroy()
''')


def test_dashboard_target_switch_and_refresh_keep_histories_separate():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    w.set_accept_focus(True);w.set_focus_on_map(True)
    subprocess.run(['xdotool','windowactivate','--sync',str(w.get_window().get_xid())],check=True);pump(w)
    p.select_recipient(a.key);pump(w);p.message.grab_focus();pump(w)
    assert hasattr(p.message,'_recharge_undo_controller')
    subprocess.run(['xdotool','key','End'],check=True);subprocess.run(['xdotool','type','xy'],check=True);pump(w,.7)
    def text():return p.message_buffer.get_text(*p.message_buffer.get_bounds(),True)
    assert text()=='Customxy',text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(w,.7);assert text()=='Customx',text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(w,.7);assert text()=='Custom',text()
    # Equal contents still represent different targets and need separate history.
    subprocess.run(['xdotool','type','q'],check=True);pump(w,.7)
    w.update_recipient(replace(w.selected[b.key],custom_prompt='Customq'));pump(w)
    p.select_recipient(b.key);pump(w);p.message.grab_focus();pump(w)
    assert text()=='Customq',text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(w);assert text()=='Customq',text()
    w.signal.grab_focus();pump(w);subprocess.run(['xdotool','key','End'],check=True)
    subprocess.run(['xdotool','type','z'],check=True);pump(w)
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(w)
    assert w._prompt_text()=='Default',w._prompt_text()
finally:w.destroy()
''')


def test_multiline_selection_replacement_is_one_undo_action():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo();window=Gtk.Window();view=Gtk.TextView();window.add(view);window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
try:
    view.grab_focus();pump(window);buf=view.get_buffer();buf.set_text('first\nsecond')
    buf.select_range(buf.get_start_iter(),buf.get_end_iter())
    subprocess.run(['xdotool','type','x'],check=True);pump(window)
    def text():return buf.get_text(*buf.get_bounds(),True)
    assert text()=='x',text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window)
    assert text()=='first\nsecond',text()
    assert buf.get_selection_bounds(), 'Undo restores the replaced selection'
    subprocess.run(['xdotool','key','ctrl+shift+z'],check=True);pump(window)
    assert text()=='x' and buf.get_iter_at_mark(buf.get_insert()).get_offset()==1
finally:window.destroy()
''')


def test_midtext_undo_redo_restores_cursor_in_entry_and_textview():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo();window=Gtk.Window();box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL);window.add(box)
entry=Gtk.Entry();view=Gtk.TextView();box.pack_start(entry,False,False,0);box.pack_start(view,True,True,0)
window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
def key(*args):subprocess.run(['xdotool',*args],check=True);pump(window)
try:
    entry.grab_focus();pump(window);entry.set_text('abcd');entry.set_position(2)
    key('type','x');assert entry.get_text()=='abxcd' and entry.get_position()==3
    key('key','ctrl+z');assert entry.get_text()=='abcd' and entry.get_position()==2
    key('key','ctrl+y');assert entry.get_text()=='abxcd' and entry.get_position()==3
    entry.select_region(1,4);key('type','q');assert entry.get_text()=='aqd'
    key('key','ctrl+z');assert entry.get_text()=='abxcd' and entry.get_selection_bounds()==(1,4)
    key('key','ctrl+y');assert entry.get_text()=='aqd' and entry.get_position()==2
    view.grab_focus();pump(window);buf=view.get_buffer();buf.set_text('abcd');buf.place_cursor(buf.get_iter_at_offset(2))
    def text():return buf.get_text(*buf.get_bounds(),True)
    def cursor():return buf.get_iter_at_mark(buf.get_insert()).get_offset()
    key('type','x');assert text()=='abxcd' and cursor()==3
    key('key','ctrl+z');assert text()=='abcd' and cursor()==2
    key('key','ctrl+shift+z');assert text()=='abxcd' and cursor()==3
finally:window.destroy()
''')


def test_large_field_retains_one_undo_snapshot():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo();window=Gtk.Window();view=Gtk.TextView();window.add(view);window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
try:
    view.grab_focus();pump(window);buf=view.get_buffer();original='a'*1000001
    buf.set_text(original);buf.place_cursor(buf.get_end_iter())
    for character in ('x','y'):
        subprocess.run(['xdotool','type',character],check=True);pump(window)
    controller=view._recharge_undo_controller
    assert len(controller.undo_stack)==1
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window)
    assert buf.get_text(*buf.get_bounds(),True)==original+'x'
finally:window.destroy()
''')


def test_mouse_search_clear_and_entry_context_delete_undo():
    run_gui(r'''
from recharge_ai_task.text_undo import install_text_undo
install_text_undo();window=Gtk.Window();box=Gtk.Box(orientation=Gtk.Orientation.VERTICAL);window.add(box)
search=Gtk.SearchEntry();entry=Gtk.Entry();box.pack_start(search,False,False,0);box.pack_start(entry,False,False,0)
window.show_all();pump(window)
subprocess.run(['xdotool','windowactivate','--sync',str(window.get_window().get_xid())],check=True);pump(window)
try:
    search.grab_focus();pump(window);search.set_text('search');pump(window)
    x,y=pos(search,window);x+=search.get_allocated_width()-12;y+=search.get_allocated_height()//2
    subprocess.run(['xdotool','mousemove','--window',str(window.get_window().get_xid()),str(x),str(y),'click','1'],check=True);pump(window)
    assert search.get_text()=='',search.get_text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window);assert search.get_text()=='search',search.get_text()
    entry.grab_focus();pump(window);entry.set_text('abcd');entry.select_region(1,3)
    menus=[];entry.connect('populate-popup',lambda _entry,menu:menus.append(menu))
    x,y=pos(entry,window);x+=entry.get_allocated_width()//2;y+=entry.get_allocated_height()//2
    subprocess.run(['xdotool','mousemove','--window',str(window.get_window().get_xid()),str(x),str(y),'click','3'],check=True);pump(window)
    menu=menus[-1];delete=next(i for i in menu.get_children() if isinstance(i,Gtk.MenuItem) and (i.get_label() or '').replace('_','')=='Delete')
    delete.activate();menu.popdown();entry.grab_focus();pump(window);assert entry.get_text()=='ad',entry.get_text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window);assert entry.get_text()=='abcd',entry.get_text()
    def menu_action(name):
        subprocess.run(['xdotool','mousemove','--window',str(window.get_window().get_xid()),str(x),str(y),'click','3'],check=True);pump(window)
        menu=menus[-1];item=next(i for i in menu.get_children() if isinstance(i,Gtk.MenuItem) and (i.get_label() or '').replace('_','')==name)
        item.activate();menu.popdown();entry.grab_focus();pump(window)
    entry.select_region(1,3);menu_action('Cut');assert entry.get_text()=='ad'
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window);assert entry.get_text()=='abcd'
    entry.set_position(-1);menu_action('Paste');assert entry.get_text()=='abcdbc',entry.get_text()
    subprocess.run(['xdotool','key','ctrl+z'],check=True);pump(window);assert entry.get_text()=='abcd'
finally:window.destroy()
''')
