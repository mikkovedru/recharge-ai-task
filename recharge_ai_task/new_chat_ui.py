"""Project/provider-aware new-chat composer with isolated background startup."""
import threading

from gi.repository import Gdk, GLib, Gtk

from .config import PROVIDER_LABELS, TERMINAL_PROVIDERS
from .new_chat import NewChatRequest
from .queued_chats import queue_chat
from .resizable_editor import ResizableEditor
from .project_ui import ProjectPicker
from .targets import codex_home


class ComposerEditor(ResizableEditor):
    def _bounds(self):
        # The form scrolls instead of sharing a fixed-height dashboard pane.
        return max(100, self.get_parent().get_allocated_width()), max(100, self.get_toplevel().get_allocated_height() // 2)


class NewChatDialog(Gtk.Dialog):
    def __init__(self, parent, *, targets=(), provider="codex", cwd="", profile="", on_created=None):
        super().__init__(title="New chat", transient_for=parent, modal=True, destroy_with_parent=True)
        self.set_default_size(620, 640)
        self.set_resizable(True)
        self.busy = False
        self.finished = False
        self.closed = False
        self.target = None
        self.on_created = on_created
        self.connect("destroy", self._destroyed)
        self.connect("delete-event", lambda *_: self.busy)
        self.cancel = self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.create = self.add_button("Add to targets", Gtk.ResponseType.OK)
        self.create.get_style_context().add_class("suggested-action")
        self.create.set_tooltip_text("Queue a new-chat target. Creation and instructions wait for monitoring and verified quota (Ctrl+Enter)")
        self.set_default_response(Gtk.ResponseType.OK)
        self.connect("response", self._response)
        self.connect("key-press-event", self._key)
        content = self.get_content_area()
        content.set_spacing(10)
        content.set_border_width(12)
        scroller = Gtk.ScrolledWindow()
        scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
        content.pack_start(scroller, True, True, 0)
        self.form = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=4)
        scroller.add(self.form)
        self.provider = Gtk.ComboBoxText()
        for key, label in PROVIDER_LABELS.items():
            self.provider.append(key, label)
        self.provider.set_active_id(provider if provider in PROVIDER_LABELS else "codex")
        self._field("_Provider", self.provider)
        self.profile = Gtk.ComboBoxText.new_with_entry()
        profiles = {str(codex_home()), *(target.instance for target in targets
                                        if target.provider == "codex" and target.kind == "thread" and target.instance)}
        for path in sorted(profiles):
            self.profile.append_text(path)
        self.profile.get_child().set_text(profile or str(codex_home()))
        self.profile.set_tooltip_text("Codex profile used for the new chat; start its shared daemon first")
        self.profile_box = self._field("Codex _profile", self.profile)
        self.projects = ProjectPicker(provider=lambda: self.provider.get_active_id(),
            profile=lambda: self.profile.get_child().get_text(), targets=targets, cwd=cwd)
        self.project, self.folder = self.projects.choice, self.projects.folder
        self.form.pack_start(self.projects, False, False, 0)
        self.mode = Gtk.ComboBoxText()
        self._field("_Start with", self.mode)
        self.message, self.message_box = self._editor("_Message", "Initial message for this new chat")
        self.goal, self.goal_box = self._editor("_Goal", "Native Codex Goal objective for this new chat")
        self.hint = Gtk.Label(xalign=0)
        self.hint.set_line_wrap(True)
        self.hint.set_max_width_chars(55)
        self.form.pack_start(self.hint, False, False, 0)
        self.status = Gtk.Label(xalign=0, selectable=True)
        self.status.set_line_wrap(True)
        self.status.set_max_width_chars(60)
        content.pack_start(self.status, False, False, 0)
        self.open = Gtk.Button(label="Open created chat")
        self.open.set_no_show_all(True)
        self.open.set_tooltip_text("Open the created chat to inspect its current state (Enter / Space)")
        self.open.connect("clicked", self._open)
        content.pack_start(self.open, False, False, 0)
        self.provider.connect("changed", self._provider_changed)
        self.mode.connect("changed", self._mode_changed)
        self.projects.connect("changed", self._mode_changed)
        self.profile.get_child().connect("changed", lambda *_: self.projects.change_context())
        for entry in (self.folder.get_child(), self.profile.get_child()):
            entry.connect("changed", self._validate)
            entry.set_activates_default(True)
        for view in (self.message, self.goal):
            view.get_buffer().connect("changed", self._validate)
        self.show_all()
        self._provider_changed()
        self.project.grab_focus()

    def _field(self, title, widget, *, mnemonic=None):
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
        label = Gtk.Label.new_with_mnemonic(title)
        label.set_xalign(0)
        label.set_mnemonic_widget(mnemonic or widget)
        box.pack_start(label, False, False, 0)
        box.pack_start(widget, False, False, 0)
        self.form.pack_start(box, False, False, 0)
        return box

    def _editor(self, title, tooltip):
        view = Gtk.TextView(wrap_mode=Gtk.WrapMode.WORD_CHAR, left_margin=8, right_margin=8,
                            top_margin=6, bottom_margin=6)
        view.set_tooltip_text(tooltip + " (Ctrl+Enter to start; Enter inserts a line)")
        scroll = Gtk.ScrolledWindow()
        scroll.set_shadow_type(Gtk.ShadowType.IN)
        scroll.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
        scroll.add(view)
        editor = ComposerEditor(scroll, height=100)
        return view, self._field(title, editor, mnemonic=view)

    @staticmethod
    def _text(view):
        buffer = view.get_buffer()
        return buffer.get_text(buffer.get_start_iter(), buffer.get_end_iter(), True)

    def request(self):
        mode = self.mode.get_active_id()
        project = self.projects.selected()
        provider = self.provider.get_active_id()
        native_project_id = (
            project.id
            if project and project.provider == provider and provider in ("codex", "antigravity")
            and not project.id.startswith("folder:")
            else ""
        )
        return NewChatRequest(provider, self.folder.get_child().get_text(),
            message=self._text(self.message) if mode in ("message", "both") else "",
            goal=self._text(self.goal) if mode in ("goal", "both") else "",
            profile=self.profile.get_child().get_text() if provider == "codex" else "",
            project_id=native_project_id,
            legacy_project=bool(project and project.legacy and provider == "codex"),
            project_name=project.name if project else "")

    def _provider_changed(self, *_):
        previous = self.mode.get_active_id()
        provider = self.provider.get_active_id()
        self.mode.remove_all()
        self.mode.append("message", "Message")
        goal_supported = provider in ("codex", "antigravity")
        if goal_supported:
            self.mode.append("goal", "Goal")
            self.mode.append("both", "Message and Goal")
        self.mode.set_active_id(previous if goal_supported and previous else "message")
        codex = provider == "codex"
        self.profile_box.set_no_show_all(not codex)
        self.profile_box.set_visible(codex)
        self.goal.set_tooltip_text(
            ("Native Antigravity /goal objective for this new chat" if provider == "antigravity"
             else "Native Codex Goal objective for this new chat")
            + " (Ctrl+Enter to start; Enter inserts a line)"
        )
        self.projects.change_context()
        self._mode_changed()

    def _mode_changed(self, *_):
        mode = self.mode.get_active_id()
        provider = self.provider.get_active_id()
        introduction = ("This adds a pending target. The chat and its instructions wait for monitoring and the recovery grace period. "
                        if provider in ("opencode", "gemini") else
                        "This adds a pending target. The chat and its instructions wait for monitoring, verified provider quota and the recovery grace period. ")
        self.hint.set_text(introduction +
            ("This provider has no verified quota endpoint, so it will remain queued." if provider in TERMINAL_PROVIDERS else
             "This provider has no shared quota to verify; the chat is created headlessly while monitoring is on, after the grace period." if provider in ("opencode", "gemini") else
             "Starts a new Antigravity chat with /goal after quota verification." if provider == "antigravity" and mode in ("goal", "both") else
             "Native Goal startup requires Codex desktop accessibility." if provider == "codex" and mode in ("goal", "both") else ""))
        for box, visible in ((self.message_box, mode in ("message", "both")),
                             (self.goal_box, mode in ("goal", "both"))):
            box.set_no_show_all(not visible)
            box.set_visible(visible)
        self._validate()

    def _validate(self, *_):
        if self.busy or self.finished:
            return
        request = self.request()
        try:
            if self.projects.loading:
                raise ValueError("Loading projects…")
            if self.projects.missing_selection:
                raise ValueError("The selected project is unavailable; choose another project or refresh")
            mode = self.mode.get_active_id()
            if mode in ("message", "both") and not request.message.strip():
                raise ValueError("Enter the initial message")
            if mode in ("goal", "both") and not request.goal.strip():
                raise ValueError("Enter the native Goal objective")
            request.validate()
        except ValueError as exc:
            self.create.set_sensitive(False)
            self.status.set_text(str(exc))
        else:
            self.create.set_sensitive(True)
            self.status.set_text("Nothing is created or sent now. Add this task to Targets & actions.")

    def _key(self, _widget, event):
        if event.keyval in (Gdk.KEY_Return, Gdk.KEY_KP_Enter) and event.state & Gdk.ModifierType.CONTROL_MASK:
            if self.create.get_sensitive():
                self.response(Gtk.ResponseType.OK)
            return True
        return False

    def _response(self, _dialog, response):
        if self.busy:
            return
        if response != Gtk.ResponseType.OK or self.finished:
            self.destroy()
            return
        self._validate()
        if not self.create.get_sensitive():
            return
        request = self.request()
        self.busy = True
        self.form.set_sensitive(False)
        self.cancel.set_sensitive(False)
        self.create.set_sensitive(False)
        self.status.set_text("Saving pending new-chat target…")
        def work():
            try:
                result, error = queue_chat(request), None
            except Exception as exc:
                result, error = None, exc
            GLib.idle_add(self._complete, result, error)
        threading.Thread(target=work, daemon=True).start()

    def _complete(self, result, error):
        if self.closed:
            return False
        self.busy = False
        self.target = result.target if result else getattr(error, "target", None)
        self.finished = error is None or getattr(error, "attempted", False)
        self.cancel.set_sensitive(True)
        self.cancel.set_label("Close" if self.finished else "Cancel")
        self.status.set_text(str(error) if error else result.detail)
        self.form.set_sensitive(not self.finished)
        self.create.set_sensitive(not self.finished)
        self.open.set_visible(self.target is not None and bool(self.target.deeplink))
        if self.on_created and (result or self.target or self.finished):
            self.on_created(result, error)
        if self.finished:
            self.set_default_response(Gtk.ResponseType.CANCEL)
            self.cancel.grab_focus()
        return False

    def _open(self, *_):
        from .target_delivery import open_target
        try:
            open_target(self.target)
        except Exception as exc:
            self.status.set_text(str(exc))

    def _destroyed(self, *_):
        self.closed = True
