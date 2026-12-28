"""Native GTK checks for explicit uncertain-delivery resolution."""
import os

import pytest

from test_ping_ui import run_ui

pytestmark = pytest.mark.skipif(os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1", reason="Requires GTK display")


def test_review_dialog_maps_explicit_outcomes_and_never_resends():
    run_ui(r'''
from types import SimpleNamespace
from recharge_ai_task import delivery_recovery_ui
from recharge_ai_task.delivery_recovery import UncertainDelivery
from recharge_ai_task.delivery_recovery_ui import DeliveryRecoveryDialog

record = SimpleNamespace(idempotency_key="exact-key", created_at=1.0,
                        detail="Verified empty composer and no matching user step")
delivery = UncertainDelivery(record, "Exact chat", "antigravity", "prompt", None)
calls=[]
delivery_recovery_ui.resolve_delivery = lambda d, resolution, *, evidence, store=None: (
    calls.append((resolution, evidence)) or SimpleNamespace(state=resolution))
w = Gtk.Window(); w.show_all(); pump(w)
try:
    for response, expected in ((1, "accepted"), (2, "rejected"), (3, "cancelled")):
        d = DeliveryRecoveryDialog(w, delivery)
        try:
            assert d.get_title() == "Review delivery"
            assert "Delivery needs confirmation" in d.get_content_area().get_children()[0].get_text()
            responses=[]
            d.connect("response", lambda _dialog, value: responses.append(value))
            d.show_all(); pump(d)
            click(d.get_widget_for_response(response), d)
            assert responses == [response]
            result = d.resolve(response)
            assert result.state == expected
        finally:
            d.destroy()
    assert [item[0] for item in calls] == ["accepted", "rejected", "cancelled"]
    assert all("send" not in evidence.lower() or "not sent" in evidence.lower() for _, evidence in calls)
finally:
    w.destroy()
''')


def test_target_summary_exposes_review_button_only_when_uncertain():
    run_ui(r'''
w = make()
try:
    from types import SimpleNamespace
    target_ui.unresolved_deliveries = lambda targets: [
        SimpleNamespace(provider_label="Antigravity", action_label="Message", title="Message target",
                        target=next(target for target in targets if target.id == "b"))]
    reviewed=[]
    w.review_uncertain_delivery = lambda target: reviewed.append(target.id)
    w._summary()
    assert w.review_delivery_button.get_visible()
    assert "Antigravity Message" in w.review_delivery_button.get_tooltip_text()
    click(w.review_delivery_button, w)
    assert reviewed == ["b"]
finally:
    w.destroy()
''')


def test_review_click_uses_same_sorted_target_as_summary_tooltip():
    run_ui(r'''
from types import SimpleNamespace
w=make()
try:
    selected=sorted(w.selected.values(),key=lambda target:target.key)
    assert len(selected)>=2
    projected=selected[:2]
    selection=list(reversed(projected))
    w.selected={target.key:target for target in selection}
    target_ui.unresolved_deliveries=lambda targets:[
        SimpleNamespace(
            provider_label=target.provider.title(),
            action_label='Message',
            title=target.title,
            target=target,
        )
        for target in sorted(targets,key=lambda item:item.key)
    ]
    reviewed=[]
    w.review_uncertain_delivery=lambda target:reviewed.append(target.key)
    assert list(w.selected)==[target.key for target in selection]
    assert projected[0].key != selection[0].key
    w._summary()
    tooltip=w.review_delivery_button.get_tooltip_text()
    assert projected[0].title in tooltip
    click(w.review_delivery_button,w)
    assert reviewed==[projected[0].key],(tooltip,reviewed,selection[0].title)
finally:
    w.destroy()
''')


def test_review_dialog_wraps_realistic_long_evidence_within_tray_width():
    run_ui(r'''
from types import SimpleNamespace
from recharge_ai_task.delivery_recovery import UncertainDelivery
from recharge_ai_task.delivery_recovery_ui import DeliveryRecoveryDialog

record = SimpleNamespace(idempotency_key="exact-key", created_at=1.0,
    detail=("Unresolved uncertain prompt operation "
            "antigravity|/home/mikko/.gemini/antigravity|"
            '["antigravity","session","/home/mikko/.gemini/antigravity",'
            '"f5352351-728e-4596-a469-b9526856ebce"]|'
            "497d686feccd42018ad65c33792ecf9d|"
            "prompt/f4cc49c957984d8eba09d2e50b5def9a; inspect and resolve "
            "before dispatching again. " * 3))
delivery = UncertainDelivery(record, "Improving Presentation And Navigation Performance",
                             "antigravity", "prompt", None)
w = Gtk.Window(); w.set_default_size(1000, 760); w.show_all(); pump(w)
d = DeliveryRecoveryDialog(w, delivery)
try:
    d.show_all(); pump(d)
    assert d.get_allocated_width() <= 900
    assert d.get_allocated_height() <= 760
    assert d.get_default_widget() is d.get_widget_for_response(Gtk.ResponseType.CANCEL)
finally:
    d.destroy(); w.destroy()
''')
