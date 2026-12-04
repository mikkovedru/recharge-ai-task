"""All target rows retain project/workspace context, independent of order."""
import os
import subprocess
import sys

import pytest
from test_monitoring_status_ui import BOOT

pytestmark=pytest.mark.skipif(os.environ.get('RECHARGE_AI_TASK_GUI_TESTS')!='1',reason='Requires GTK display')


def test_each_target_has_project_context_after_refresh_and_shrink():
    result=subprocess.run([sys.executable,'-c',BOOT+r'''
from recharge_ai_task.project_context import target_caption
from recharge_ai_task.delivery_policy import Usage
from gi.repository import Pango
items=[
    replace(a,id='native',title='First chat',project_name='Named project',cwd='/work/first'),
    replace(b,id='workspace',title='Second <chat>',project_name='',workspace_name='Workspace & project',cwd='/work/repo'),
    replace(b,id='folder',title='Third chat',project_name='',cwd='/work/folder/'),
    replace(b,id='unknown',title='Fourth chat',project_name='',cwd=''),
]
AppConfig(desktop_targets=[t.to_dict() for t in items]).save()
target_ui.discover_targets=lambda:Inventory(list(items))
w=make();p=w.recipient_panel
try:
    expected=['Named project · First chat','Workspace & project · Second <chat>','folder · Third chat','Project unavailable · Fourth chat']
    for t,text in zip(items,expected):
        row=p.rows[t.key]
        assert row.title.get_text()==text,(t.id,row.title.get_text())
        assert row.title.get_ellipsize()==Pango.EllipsizeMode.END
        assert text in row.title.get_tooltip_text()
    assert 'membership is not inferred' in p.rows[items[1].key].title.get_tooltip_text()
    assert w.selected[items[1].key].project_name==''
    # Reset confirmation uses fresh display context, not stale stored metadata.
    w.preferences[items[1].key]=replace(items[1],workspace_name='')
    p.selected_keys={items[1].key}
    assert 'Workspace & project · Second <chat>' in p._reset_help(False,AppConfig.load(),{})
    # Discovery order/first-row changes cannot be responsible for the labels.
    items.reverse();w._apply_inventory(Inventory(list(items)));pump(w)
    for t in items:assert p.rows[t.key].title.get_text()==target_caption(t)
    w.resize(1120,820);pump(w)
    for t in items:
        row=p.rows[t.key]
        assert row.title.get_text()==target_caption(t) and row.title.get_allocated_height()>0
        assert not row.title.get_line_wrap()
    changed=replace(items[2],workspace_name='Renamed workspace')
    items[2]=changed;w._apply_inventory(Inventory(list(items)));pump(w)
    assert p.rows[changed.key].title.get_text()=='Renamed workspace · Second <chat>'
finally:w.destroy()
'''],capture_output=True,text=True,timeout=35)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'CRITICAL' not in result.stderr,result.stderr
