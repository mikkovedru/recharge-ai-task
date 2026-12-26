"""Google provider pages, persistence and narrow layout in native GTK."""
import os
import pytest
from test_monitoring_status_ui import run_gui

pytestmark=pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS')!='1',reason='Requires GTK/X11')


def test_google_tabs_configuration_and_dashboard_capabilities():
    run_gui(r'''
target_ui.discover_targets=lambda:Inventory([a,b],providers=('codex','gemini','antigravity','opencode'),installed_providers=('codex','gemini','antigravity','opencode'))
now=int(time.time())
ag_partial=Quota('Antigravity',
    RateWindow(10.0,300,now+3600,'Gemini 5-hour',group='Gemini'),
    RateWindow(25.0,10080,now+86400,'Gemini Weekly',group='Gemini'),
    False,
    additional=(
        RateWindow(0.0,300,0,'Claude/GPT 5-hour',group='Claude/GPT',disabled=True),
        RateWindow(100.0,10080,now+86400,'Claude/GPT Weekly',group='Claude/GPT'),
    ))
ag_both=Quota('Antigravity',
    RateWindow(100.0,300,now+3600,'Gemini 5-hour',group='Gemini'),
    RateWindow(25.0,10080,now+86400,'Gemini Weekly',group='Gemini'),
    True,
    additional=(
        RateWindow(0.0,300,0,'Claude/GPT 5-hour',group='Claude/GPT',disabled=True),
        RateWindow(100.0,10080,now+86400,'Claude/GPT Weekly',group='Claude/GPT'),
    ))
ag_quota=[ag_partial]
target_ui.fetch_antigravity_quota=lambda _=None:ag_quota[0]
w=make()
try:
    assert list(w.monitor_tabs.pages)==['codex','claude','muse','gemini','antigravity','opencode']
    assert list(w.provider_filter.buttons)==['all','codex','claude','muse','gemini','antigravity','opencode']
    gemini_page=w.monitor_tabs.pages['gemini']
    assert 'recharge-ai-task run --provider gemini' in gemini_page.get_text()
    assert 'No shared quota' in gemini_page.get_text()
    assert 'local Gemini storage' in gemini_page.get_text()
    assert 'Plan: Unavailable' not in gemini_page.get_text()
    assert not w.quota_errors.get('gemini')
    click(w.provider_filter.buttons['gemini'],w)
    assert len(w.filtered)==0 and len(w.selected)==2
    assert 'local Gemini storage' in w.provider_filter.buttons['gemini'].get_tooltip_text()
    ag_page=w.monitor_tabs.pages['antigravity']
    assert 'Antigravity' in ag_page.get_text()
    assert 'Shared dashboard quota' not in ag_page.get_text()
    click(w.provider_filter.buttons['antigravity'],w)
    assert len(w.filtered)==0 and len(w.selected)==2
    # Dual-provider Antigravity quota: partial exhaustion (only Claude/GPT) is NOT red Quota exhausted,
    # and Claude/GPT 5-hour disabled bucket remains visible; red Quota exhausted appears only when both are exhausted.
    w.refresh_quota();pump(w)
    ag_text=ag_page.get_text()
    assert 'Quota available (Claude/GPT exhausted)' in ag_text, ag_text
    assert 'Quota exhausted' not in ag_text, ag_text
    assert 'Claude/GPT 5-hour: disabled' in ag_text, ag_text
    assert 'Claude/GPT Weekly: 0% left' in ag_text, ag_text
    ag_quota[0]=ag_both
    w.refresh_quota();pump(w)
    assert 'Quota exhausted' in ag_page.get_text(), ag_page.get_text()
    # Antigravity session row has Resume goal enabled (not greyed out) and toggles cleanly.
    ag_chat=Target('session','ag-chat-1','AG Goal Chat',instance='/tmp/agy',endpoint='/tmp/agy/conversations/ag-chat-1.db',
                   cwd='/tmp',status='Saved agy CLI conversation',task_status='Idle',goal_status='Stopped by quota',
                   provider='antigravity',project_name='AGProj',last_active_at=now)
    w._apply_inventory(Inventory([a,b,ag_chat],providers=('codex','gemini','antigravity','opencode'),
                                 installed_providers=('codex','gemini','antigravity','opencode')))
    pump(w)
    assert len(w.filtered)==1
    it=w.filtered.get_iter_first()
    toggle_renderer=Gtk.CellRendererToggle()
    w._goal_cell(None,toggle_renderer,w.filtered,it,None)
    assert toggle_renderer.get_property('activatable') is True
    assert toggle_renderer.get_property('sensitive') is True
    w._toggle(None,'0','send_goal');pump(w)
    assert w.selected[ag_chat.key].send_goal is True
    w.recipient_panel.select_recipient(ag_chat.key);pump(w)
    assert w.recipient_panel.goal_limit.modes['unlimited'].get_sensitive() is True
    dialog=settings_ui.SettingsDialog(w)
    dialog.show_all();pump(w)
    for provider in ('gemini','antigravity'):
        dialog.provider.set_active_id(provider)
        path,args=dialog.google_fields[provider]
        path.set_text('/custom/'+provider)
        args.set_text('--model "selected model"')
    dialog.save_settings()
    stored=AppConfig.load()
    assert stored.provider=='antigravity'
    assert stored.gemini_path=='/custom/gemini' and stored.antigravity_path=='/custom/antigravity'
    assert stored.gemini_args==stored.antigravity_args==['--model','selected model']
    dialog.destroy();pump(w)
    for dark in (False,True):
        Gtk.Settings.get_default().set_property('gtk-application-prefer-dark-theme',dark)
        w.resize(1120,820);pump(w)
        deadline=time.monotonic()+2
        while (w.get_size().width>1120 or w.get_size().height>820) and time.monotonic()<deadline:pump(w)
        assert w.get_size().width<=1120 and w.get_size().height<=820,(w.get_size(),w.get_preferred_width(),w.get_preferred_height(),w.recipient_panel.provider_filter.get_preferred_width(),w.provider_filter.get_preferred_width())
        for key,button in w.provider_filter.buttons.items():
            x,y=pos(button,w.provider_filter)
            assert x>=0 and x+button.get_allocated_width()<=w.provider_filter.get_allocated_width(),(key,x,w.provider_filter.get_allocated_width())
        for key,header in w.monitor_tabs.tab_headers.items():
            # Reveal scrollable notebook tabs before using their real pointer coordinates.
            w.monitor_tabs.set_current_page(list(w.monitor_tabs.pages).index(key)+1);pump(w)
            click(header,w)
            assert w.monitor_tabs.get_current_page()==list(w.monitor_tabs.pages).index(key)+1,key
            x,y=pos(header,w.monitor_tabs)
            assert x>=0 and x+header.get_allocated_width()<=w.monitor_tabs.get_allocated_width(),(key,x,w.monitor_tabs.get_allocated_width())
        w.check_resize();surface=cairo.ImageSurface(cairo.FORMAT_ARGB32,*w.get_size());w.draw(cairo.Context(surface))
        surface.write_to_png('/tmp/2026-11-11_google-tabs-'+('dark' if dark else 'light')+'.png')
finally:w.destroy()
''')
