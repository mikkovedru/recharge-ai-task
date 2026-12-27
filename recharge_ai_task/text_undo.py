"""Undo and redo for editable GTK 3 text widgets."""
from __future__ import annotations

import gi
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, GObject, Gtk

_MAX_HISTORY = 100
# Limit retained Unicode characters across snapshots as well as their count.
_MAX_HISTORY_CHARS = 1_000_000
_installed = False


class _UndoController:
    def __init__(self, widget):
        self.widget = widget
        self.buffer = widget.get_buffer() if isinstance(widget, Gtk.TextView) else None
        self.undo_stack = []
        self.redo_stack = []
        self.applying = False
        self.user_action = 0
        self.before_action = None
        self.entry_key = False
        self.entry_before = None
        self.entry_recorded = False
        self.current = self._text()
        widget.connect("key-press-event", self._key)
        widget.connect("populate-popup", self._popup)
        if self.buffer is not None:
            self.buffer.connect("begin-user-action", self._begin)
            self.buffer.connect("end-user-action", self._end)
            self.buffer.connect("changed", self._changed)
        else:
            widget.connect("changed", self._changed)
            if isinstance(widget, Gtk.SearchEntry):
                widget.connect("icon-release", self._mouse_edit)
            for signal in ("paste-clipboard", "cut-clipboard"):
                widget.connect(signal, self._begin)
                widget.connect_after(signal, self._end)

    def _text(self):
        if self.buffer is None:
            return self.widget.get_text()
        start, end = self.buffer.get_bounds()
        return self.buffer.get_text(start, end, True)

    def _begin(self, *_):
        if not self.user_action:
            self.before_action = self._snapshot()
        self.user_action += 1

    def _end(self, *_):
        self.user_action = max(0, self.user_action - 1)
        if not self.user_action and self.before_action is not None:
            self._record(self.before_action, self.current)
            self.before_action = None

    def _snapshot(self):
        if self.buffer is None:
            return self.current, self.widget.get_position(), self.widget.get_property("selection-bound")
        insert = self.buffer.get_iter_at_mark(self.buffer.get_insert()).get_offset()
        bound = self.buffer.get_iter_at_mark(self.buffer.get_selection_bound()).get_offset()
        return self.current, insert, bound

    def _record(self, before, after):
        if before[0] != after:
            self.undo_stack.append(before)
            del self.undo_stack[:-_MAX_HISTORY]
            while len(self.undo_stack) > 1 and sum(len(snapshot[0]) for snapshot in self.undo_stack) > _MAX_HISTORY_CHARS:
                self.undo_stack.pop(0)
            self.redo_stack.clear()

    def _changed(self, *_):
        text = self._text()
        if self.applying or self.user_action:
            self.current = text
            return
        if self.buffer is None and self.entry_key and self.widget.has_focus():
            if not self.entry_recorded:
                self._record(self.entry_before, text)
                self.entry_recorded = True
        else:
            self.undo_stack.clear()
            self.redo_stack.clear()
        self.current = text

    def _restore(self, source, destination):
        if not self.widget.get_editable() or not source:
            return
        destination.append(self._snapshot())
        value, insert, bound = source.pop()
        self.applying = True
        try:
            if self.buffer is None:
                self.widget.set_text(value)
                self.widget.select_region(bound, insert)
            else:
                self.buffer.set_text(value)
                self.buffer.select_range(self.buffer.get_iter_at_offset(insert), self.buffer.get_iter_at_offset(bound))
        finally:
            self.applying = False
        self.current = value

    def _key(self, _widget, event):
        if self.buffer is None:
            self.entry_key = True
            self.entry_before = self._snapshot()
            self.entry_recorded = False
            GLib.idle_add(self._clear_entry_key)
        if not self.widget.get_editable() or not (event.state & Gdk.ModifierType.CONTROL_MASK):
            return False
        if event.state & (Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SUPER_MASK):
            return False
        key = Gdk.keyval_to_lower(event.keyval)
        shift = bool(event.state & Gdk.ModifierType.SHIFT_MASK)
        if key == Gdk.KEY_z:
            self._restore(self.redo_stack, self.undo_stack) if shift else self._restore(self.undo_stack, self.redo_stack)
            return True
        if key == Gdk.KEY_y and not shift:
            self._restore(self.redo_stack, self.undo_stack)
            return True
        return False

    def _clear_entry_key(self):
        self.entry_key = False
        return False

    def _popup(self, _widget, menu):
        if not self.widget.get_editable() or not isinstance(menu, Gtk.Menu):
            return
        def wrap_items(container):
            for existing in container.get_children():
                if isinstance(existing, Gtk.MenuItem):
                    existing._recharge_undo_owner = self
                    existing.connect_after("activate", self._end)
                    submenu = existing.get_submenu()
                    if submenu is not None:
                        wrap_items(submenu)
        wrap_items(menu)
        menu.prepend(Gtk.SeparatorMenuItem())
        for label, source, destination in (("Redo", self.redo_stack, self.undo_stack),
                                            ("Undo", self.undo_stack, self.redo_stack)):
            item = Gtk.MenuItem.new_with_mnemonic(label)
            item.set_sensitive(bool(source))
            item.connect("activate", lambda _item, s=source, d=destination: self._restore(s, d))
            menu.prepend(item)
        menu.show_all()

    def _mouse_edit(self, *_):
        self._begin()
        GLib.idle_add(self._end_mouse_edit)

    def _end_mouse_edit(self):
        self._end()
        return False


def _focus_hook(widget, _event):
    if isinstance(widget, (Gtk.Entry, Gtk.TextView)) and widget.get_editable():
        if not hasattr(widget, "_recharge_undo_controller"):
            widget._recharge_undo_controller = _UndoController(widget)
    return True


def _menu_activate_hook(item):
    controller = getattr(item, "_recharge_undo_owner", None)
    if controller is not None:
        controller._begin()
    return True


def install_text_undo():
    """Install before text fields get focus, including in later dialogs."""
    global _installed
    if not _installed:
        GObject.type_class_ref(Gtk.Widget)
        GObject.add_emission_hook(Gtk.Widget, "focus-in-event", _focus_hook)
        GObject.type_class_ref(Gtk.MenuItem)
        GObject.add_emission_hook(Gtk.MenuItem, "activate", _menu_activate_hook)
        _installed = True


def reset_text_undo(widget):
    """Discard history when a widget starts editing a different document."""
    controller = getattr(widget, "_recharge_undo_controller", None)
    if controller is not None:
        controller.undo_stack.clear()
        controller.redo_stack.clear()
        controller.current = controller._text()
