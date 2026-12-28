"""Quota-ping tab counts and controls remain available for empty filters."""
import os
import pytest
from test_ping_ui import run_ui

pytestmark = pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS') != '1', reason='Requires GTK')


def test_ping_tab_counts_and_controls_follow_filter_and_empty_state():
    run_ui(r'''
store=PingStore();w=make();p=w.recipient_panel;g=p.ping_group
try:
    p.show_quota_pings_tab();pump(w)
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 0 paused)'
    assert p.pings_tab_count.get_text()=='0 on · 0 paused'
    assert g.add_button.get_mapped() and g.bulk_toggle_button.get_mapped()
    assert not g.bulk_toggle_button.get_sensitive() and p.quota_empty_label.get_visible()
    adds=[];g.on_new=lambda:adds.append(True)
    click(g.add_button,w);assert adds==[True]
    store.save(PingConfig(id='cx',provider='codex',label='Codex',enabled=True))
    store.save(PingConfig(id='gm',provider='gemini',label='Gemini',enabled=False))
    p.refresh_pings();pump(w)
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (1 on · 1 paused)'
    assert p.pings_tab_count.get_text()=='1 on · 1 paused'
    assert g.bulk_toggle_button.get_sensitive() and g.bulk_toggle_button.get_label()=='Pause all'
    click(p.provider_filter.buttons['gemini'],w)
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 1 paused)'
    assert p.pings_tab_count.get_text()=='0 on · 1 paused'
    assert g.bulk_toggle_button.get_label()=='Resume all'
    click(g.bulk_toggle_button,w)
    assert store.get('gm').enabled and store.get('cx').enabled
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (1 on · 0 paused)'
    assert p.pings_tab_count.get_text()=='1 on · 0 paused'
    click(g.bulk_toggle_button,w)
    assert not store.get('gm').enabled and store.get('cx').enabled
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 1 paused)'
    assert p.pings_tab_count.get_text()=='0 on · 1 paused'
    store.delete('cx');p.refresh_pings();pump(w);click(p.provider_filter.buttons['codex'],w)
    assert p.pings_tab_label.get_accessible().get_name()=='Quota pings (0 on · 0 paused)'
    assert p.pings_tab_count.get_text()=='0 on · 0 paused'
    assert g.add_button.get_mapped() and g.bulk_toggle_button.get_mapped() and not g.bulk_toggle_button.get_sensitive()
    w.resize(1000,760);pump(w)
    assert w.get_size().width<=1000 and w.get_size().height<=760
    assert g.add_button.get_mapped() and g.bulk_toggle_button.get_mapped()
    Path('.agent/verification').mkdir(parents=True, exist_ok=True)
    width,height=w.get_size()
    Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev('.agent/verification/2026-12-27_quota-tab-narrow.png','png',[],[])
    p.show_chat_tab();pump(w)
    Gdk.pixbuf_get_from_window(w.get_window(),0,0,width,height).savev('.agent/verification/2026-12-27_chats-tab-narrow.png','png',[],[])
finally:w.destroy()
''')
