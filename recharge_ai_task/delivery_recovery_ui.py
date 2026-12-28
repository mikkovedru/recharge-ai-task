"""GTK dialog for explicit uncertain-delivery resolution."""
from __future__ import annotations

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gtk

from .delivery_recovery import UncertainDelivery, resolve_delivery
from .target_delivery import open_target


_RESPONSES = {
    1: ("accepted", "User confirmed that the operation was already sent."),
    2: ("rejected", "User confirmed that the operation was not sent."),
    3: ("cancelled", "User discarded the uncertain operation."),
}


class DeliveryRecoveryDialog(Gtk.Dialog):
    """Require a deliberate user resolution; no automatic resend is offered."""

    def __init__(self, parent, delivery: UncertainDelivery, *, on_resolved=None):
        super().__init__(title="Review delivery", transient_for=parent, flags=Gtk.DialogFlags.MODAL)
        self.delivery = delivery
        self.on_resolved = on_resolved
        self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.add_button("Inspect chat", 4)
        self.add_button("Already sent", 1)
        self.add_button("Not sent", 2)
        self.add_button("Discard", 3)
        self.set_default_response(Gtk.ResponseType.CANCEL)
        box = self.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        heading = Gtk.Label(label=delivery.status_text, xalign=0)
        heading.set_markup(f"<b>{delivery.status_text}</b>")
        box.pack_start(heading, False, False, 0)
        details = Gtk.Label(
            label=(f"Provider: {delivery.provider_label}\nTarget: {delivery.title}\n"
                   f"Action: {delivery.action_label}\nTime: {delivery.time_text}\n"
                   f"Unresolved operations remaining: {delivery.remaining_count}\n\n"
                   f"Evidence: {delivery.evidence_text}\n\n"
                   "Quota count resets are separate and do not resolve this delivery."),
            xalign=0,
        )
        details.set_line_wrap(True)
        # Bound the natural width. Long provider diagnostics must wrap inside
        # the usable tray window instead of forcing a 1000x760 desktop dialog
        # wider than the screen.
        details.set_width_chars(72)
        details.set_max_width_chars(72)
        details.set_xalign(0)
        box.pack_start(details, False, False, 0)
        self.show_all()

    def resolve(self, response: int):
        if response == 4:
            if self.delivery.target is not None:
                open_target(self.delivery.target)
            return None
        choice = _RESPONSES.get(response)
        if choice is None:
            return None
        resolution, evidence = choice
        record = resolve_delivery(self.delivery, resolution, evidence=evidence)
        if self.on_resolved is not None:
            self.on_resolved(record)
        return record


def show_delivery_recovery_dialog(parent, delivery: UncertainDelivery):
    dialog = DeliveryRecoveryDialog(parent, delivery)
    response = dialog.run()
    try:
        return dialog.resolve(response)
    finally:
        dialog.destroy()


__all__ = ["DeliveryRecoveryDialog", "show_delivery_recovery_dialog"]
