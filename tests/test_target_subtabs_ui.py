"""Native checks for the Targets and actions section tabs."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_target_subtabs_preserve_selection_and_guard_hidden_actions():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    p.select_recipient(a.key);pump(w)
    selected=set(p.selected_keys)
    assert p.target_subtabs.get_n_pages()==2
    assert p.chats_tab_title.get_text()=='Chats & targets'
    assert p.chats_tab_label.get_accessible().get_name().startswith('Chats and targets (')
    assert p.chats_tab_count.get_text()==f'{len(p._visible_rows())} targets'
    assert p.pings_tab_title.get_text()=='Quota pings'
    assert p.pings_tab_count.get_text()=='0 on · 0 paused'
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 0 paused)'
    click(p.pings_tab_label,w)
    assert p.target_subtabs.get_current_page()==1
    assert p.ping_scroller.get_mapped() and not p.split.get_mapped()
    p.render(only_changed=True);p.provider_filter.set_active_id('all');w._main_selection_changed();pump(w)
    assert p.target_subtabs.get_current_page()==1 and p.selected_keys==selected
    before=dict(w.selected)
    w.remove_recipient(a.key);w.transfer_recipient();w.send();pump(w)
    assert w.selected==before
    p.select_recipient(a.key);pump(w)
    assert p.target_subtabs.get_current_page()==0 and p.selected_keys==selected
    p.show_quota_pings_tab();p._open_followup_tab(a.key);pump(w)
    assert p.target_subtabs.get_current_page()==0 and p.editor_tabs.get_current_page()==1
    w.resize(800,600);pump(w)
    assert p.target_subtabs.get_allocated_width()>0
    p.show_quota_pings_tab();pump(w)
    assert p.ping_scroller.get_mapped()
finally:w.destroy()
''')


def test_target_subtabs_keyboard_switch():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    click(p.chats_tab_label,w)
    assert p.chats_tab_label.get_active()
    assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
    click(p.chats_tab_label,w);assert p.chats_tab_label.get_active()
    assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
    assert w.get_focus() is p.chats_tab_label
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','key','Right'],check=True);pump(w)
    assert p.target_subtabs.get_current_page()==1
    assert p.pings_tab_label.get_active() and not p.chats_tab_label.get_active()
    assert p.pings_tab_label.get_style_context().has_class('recipient-section-tab-active')
    assert not p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
    assert w.get_focus() is p.pings_tab_label
    subprocess.run(['xdotool','key','ctrl+Page_Up'],check=True);pump(w)
    assert p.target_subtabs.get_current_page()==0
    assert w.get_focus() is p.chats_tab_label
    assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
    subprocess.run(['xdotool','key','ctrl+Page_Down'],check=True);pump(w)
    assert p.target_subtabs.get_current_page()==1
    assert w.get_focus() is p.pings_tab_label
    assert p.pings_tab_label.get_style_context().has_class('recipient-section-tab-active')
    subprocess.run(['xdotool','key','Left'],check=True);pump(w)
    assert p.target_subtabs.get_current_page()==0
    assert p.chats_tab_label.get_active() and not p.pings_tab_label.get_active()
    assert w.get_focus() is p.chats_tab_label
    assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
finally:w.destroy()
''')


def test_target_subtab_arrows_do_not_steal_custom_message_editing():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    p.select_recipient(a.key);p.show_chat_tab();pump(w)
    p.message_buffer.set_text('Cursor movement')
    p.message_buffer.place_cursor(p.message_buffer.get_iter_at_offset(3))
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    p.message.grab_focus();pump(w)
    assert w.get_focus() is p.message
    before=p.message_buffer.get_iter_at_mark(p.message_buffer.get_insert()).get_offset()
    subprocess.run(['xdotool','key','Right'],check=True);pump(w)
    after=p.message_buffer.get_iter_at_mark(p.message_buffer.get_insert()).get_offset()
    assert p.target_subtabs.get_current_page()==0
    assert after==before+1,(before,after)
finally:w.destroy()
''')


def test_explicit_chat_and_ping_routes_switch_tabs():
    run_gui(r'''
from recharge_ai_task import ping_ui, new_chat_ui
class Dialog:
    def __init__(self,*args,**kwargs): self.closed=False
    def show_all(self): pass
    def present(self): pass
ping_ui.PingDialog=Dialog
new_chat_ui.NewChatDialog=Dialog
w=make();p=w.recipient_panel
try:
    p.show_chat_tab();assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
    w.new_ping();assert p.target_subtabs.get_current_page()==1
    assert p.pings_tab_label.get_style_context().has_class('recipient-section-tab-active')
    w.ping_dialog.closed=True
    p.show_chat_tab();w.new_ping(ping=object());assert p.target_subtabs.get_current_page()==1
    assert p.pings_tab_label.get_style_context().has_class('recipient-section-tab-active')
    w.new_chat();assert p.target_subtabs.get_current_page()==0
    p.show_quota_pings_tab();p.select_recipient(a.key);assert p.target_subtabs.get_current_page()==0
    assert p.chats_tab_label.get_style_context().has_class('recipient-section-tab-active')
finally:w.destroy()
''')


def test_target_subtabs_narrow_screenshot():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    w.resize(800,600);p.show_quota_pings_tab();pump(w)
    width,height=w.get_size()
    shot=Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height)
    assert shot is not None
    Path('.agent/verification').mkdir(parents=True, exist_ok=True)
    shot.savev('.agent/verification/2026-12-27_target-subtabs.png','png',[],[])
finally:w.destroy()
''')


def test_target_subtab_labels_are_equal_and_usable_at_both_widths():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    for width,height,suffix in ((1000,760,'1000x760'),(1440,980,'1440x980')):
        w.resize(width,height);pump(w)
        chat=p.chats_tab_label;ping=p.pings_tab_label
        assert chat.get_visible() and ping.get_visible()
        assert p.chats_tab_title.get_visible() and p.chats_tab_count.get_visible()
        assert p.pings_tab_title.get_visible() and p.pings_tab_count.get_visible()
        assert abs(chat.get_allocated_width()-ping.get_allocated_width())<=1,(p.target_subtabs.get_allocated_width(),chat.get_allocated_width(),ping.get_allocated_width(),chat.get_size_request(),ping.get_size_request())
        assert chat.get_allocated_height()==ping.get_allocated_height()
        assert p.chats_tab_label.get_accessible().get_name().endswith(f'{len(p._visible_rows())} target'+('s' if len(p._visible_rows())!=1 else '')+')')
        assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 0 paused)'
        click(p.pings_tab_label,w);assert p.target_subtabs.get_current_page()==1
        pump(w);xid=str(w.get_window().get_xid());p.target_subtabs.grab_focus();pump(w)
        subprocess.run(['xdotool','key','Left'],check=True);pump(w)
        assert p.target_subtabs.get_current_page()==0
        click(p.pings_tab_label,w);assert p.target_subtabs.get_current_page()==1
        suffix_path=f'.agent/verification/2026-12-28_quota-tabs-{suffix}.png'
        Path('.agent/verification').mkdir(parents=True,exist_ok=True)
        Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev(suffix_path,'png',[],[])
        click(p.chats_tab_label,w);assert p.target_subtabs.get_current_page()==0
        suffix_path=f'.agent/verification/2026-12-28_chats-tabs-{suffix}.png'
        Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev(suffix_path,'png',[],[])
finally:w.destroy()
''')


def test_small_window_retains_scrollable_list_and_message_controls():
    run_gui(r'''
w=make();p=w.recipient_panel
try:
    w.resize(1000,760);pump(w)
    assert w.get_size().width<=1000 and w.get_size().height<=760,w.get_size()
    assert p.list_scroller.get_allocated_height()>=60
    for widget in (w.provider_filter,w.technical_toggle,w.search,w.list_toolbar,w.compose_frame,w.log_header,w.status):
        x,y=pos(widget,w.left_workspace)
        assert widget.get_mapped() and y>=0 and y+widget.get_allocated_height()<=w.left_workspace.get_allocated_height(),(widget,y,w.get_size())
    assert w.search.get_parent() is w.filter_toolbar and w.search.get_allocated_width()>=160
    chat_scroller=w.list_area.get_children()[1]
    assert chat_scroller.get_allocated_height()>=85
    visible=w.table.get_visible_rect()
    for row in w.filtered:
        area=w.table.get_cell_area(row.path,w.title_column)
        assert area.y>=visible.y and area.y+area.height<=visible.y+visible.height,(area,visible)
    Path('.agent/verification').mkdir(parents=True,exist_ok=True)
    width,height=w.get_size()
    Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev('.agent/verification/2026-12-27_narrow-filters-final.png','png',[],[])
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid())
    subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    x,y=pos(w.main_split,w);x+=20;y+=w.main_split.get_position()+3
    subprocess.run(['xdotool','mousemove','--window',xid,str(x),str(y),'mousedown','1'],check=True)
    subprocess.run(['xdotool','mousemove','--window',xid,str(x),'1','mouseup','1'],check=True);pump(w)
    assert w.list_area.get_allocated_height()>=w.list_area.get_preferred_height_for_width(w.main_split.get_allocated_width())[0]
    assert p.list_scroller.get_allocated_height()>=60
    w.main_split.set_position(9999);pump(w)
    assert w.message_area.get_allocated_height()>=w.message_area.get_preferred_height_for_width(w.main_split.get_allocated_width())[0]
    w.resize(1440,980);pump(w)
    assert w.search.get_parent() is w.search_row and w.search.get_allocated_width()>400
    width,height=w.get_size()
    Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev('.agent/verification/2026-12-27_normal-filters-final.png','png',[],[])
finally:w.destroy()
''')


def test_responsive_search_keeps_focus_and_text_across_resize():
    run_gui(r'''
w=make()
try:
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    w.search.grab_focus();w.search.set_text('Goal');pump(w,.5)
    assert w.get_focus() is w.search and len(w.filtered)==1
    w.resize(1000,760);pump(w)
    assert w.search.get_parent() is w.filter_toolbar and w.get_focus() is w.search
    assert w.search.get_text()=='Goal' and len(w.filtered)==1
    w.resize(1440,980);pump(w)
    assert w.search.get_parent() is w.search_row and w.get_focus() is w.search
    assert w.search.get_text()=='Goal' and len(w.filtered)==1
finally:w.destroy()
''')


def test_compact_provider_strip_scrolls_with_many_providers():
    run_gui(r'''
providers=('codex','claude','muse','gemini','antigravity','opencode')
targets=[replace(a,id='provider-'+key,title=key,provider=key) for key in providers]
target_ui.discover_targets=lambda:Inventory(targets,providers=providers,installed_providers=providers)
target_ui.TargetPicker.refresh_quota=lambda *args:None
AppConfig(desktop_targets=[t.to_dict() for t in targets],continue_prompt='Default').save()
w=make()
try:
    w.resize(1000,760);pump(w)
    assert w.get_size().width<=1000 and w.get_size().height<=760
    assert w.provider_scroll is not None and w.search.get_allocated_width()>=160
    for widget in (w.provider_scroll,w.search,w.technical_toggle):
        x,y=pos(widget,w.left_workspace)
        assert widget.get_mapped() and x>=0 and y>=0 and x+widget.get_allocated_width()<=w.left_workspace.get_allocated_width() and y+widget.get_allocated_height()<=w.left_workspace.get_allocated_height()
    adjustment=w.provider_scroll.get_hadjustment()
    assert adjustment.get_upper()>adjustment.get_page_size()
    w.set_accept_focus(True);w.set_focus_on_map(True);pump(w)
    xid=str(w.get_window().get_xid());subprocess.run(['xdotool','windowactivate','--sync',xid],check=True)
    w.provider_filter.buttons['all'].grab_focus();pump(w)
    subprocess.run(['xdotool','key','End'],check=True);pump(w)
    key=w.provider_filter.get_active_id();assert key==w.provider_filter.order[-1],key
    button=w.provider_filter.buttons[key]
    x,_=pos(button,w.provider_filter)
    assert adjustment.get_value()<=x and x+button.get_allocated_width()<=adjustment.get_value()+adjustment.get_page_size()+1
    Path('.agent/verification').mkdir(parents=True,exist_ok=True)
    width,height=w.get_size()
    Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev('.agent/verification/2026-12-27_narrow-many-providers-final.png','png',[],[])
    w.resize(1440,980);pump(w)
    assert w.provider_scroll is None and w.search.get_parent() is w.search_row
    assert w.search.get_allocated_width()>400 and w.provider_filter.get_active_id()==key
    assert w.get_focus() is button
finally:w.destroy()
''')
