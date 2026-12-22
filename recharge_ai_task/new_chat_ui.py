"""Project/provider-aware new-chat composer with isolated background startup."""
import threading

from gi.repository import Gdk, GLib, Gtk, Pango

from .config import PROVIDER_LABELS, TERMINAL_PROVIDERS
from .model_options import ModelCatalog, discover_models, provider_model_spec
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
        self.set_default_size(640, 700)
        self.set_resizable(True)
        self.busy = False
        self.finished = False
        self.closed = False
        self.target = None
        self.on_created = on_created
        self._current_provider = None
        self._model_context = None
        self._model_load_gen = 0
        self._model_loading = False
        self._model_catalog = None
        self._model_choices = {}
        self._model_display_to_id = {}
        self._model_id_to_display = {}
        self._provider_model_state = {}
        self._pending_effort_restore = ""
        self._updating_model_controls = False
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
        scroller.get_child().set_vscroll_policy(Gtk.ScrollablePolicy.NATURAL)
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
        self.model_frame = Gtk.Frame(label="Model & effort")
        model_body = Gtk.Grid(column_spacing=8, row_spacing=6, margin=8)
        self.model_frame.add(model_body)
        self.model_label = Gtk.Label.new_with_mnemonic("_Model")
        self.model_label.set_xalign(0)
        self.model = Gtk.ComboBoxText.new_with_entry()
        self.model.set_hexpand(True)
        for renderer in self.model.get_cells():
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            renderer.set_property("max-width-chars", 48)
        self.model.get_child().set_activates_default(True)
        self.model.get_child().set_tooltip_text("Select a model or enter a raw model ID; leave empty for provider default (Alt+M)")
        self.model_label.set_mnemonic_widget(self.model.get_child())
        self.model_spinner = Gtk.Spinner()
        self.model_spinner.set_no_show_all(True)
        self.model_refresh = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        self.model_refresh.set_tooltip_text("Refresh available models for the selected provider (Enter / Space)")
        self.model_refresh.get_accessible().set_name("Refresh models")
        self.model_refresh.connect("clicked", self._refresh_models)
        model_row = Gtk.Box(spacing=6, hexpand=True)
        model_row.pack_start(self.model, True, True, 0)
        model_row.pack_start(self.model_spinner, False, False, 0)
        model_row.pack_start(self.model_refresh, False, False, 0)
        model_body.attach(self.model_label, 0, 0, 1, 1)
        model_body.attach(model_row, 1, 0, 1, 1)
        self.effort_label = Gtk.Label.new_with_mnemonic("_Effort")
        self.effort_label.set_xalign(0)
        self.effort = Gtk.ComboBoxText()
        self.effort.set_hexpand(True)
        self.effort.set_no_show_all(True)
        self.effort_entry = Gtk.ComboBoxText.new_with_entry()
        self.effort_entry.set_hexpand(True)
        self.effort_entry.set_no_show_all(True)
        self.effort_entry.get_child().set_activates_default(True)
        effort_row = Gtk.Box(spacing=6, hexpand=True)
        effort_row.pack_start(self.effort, True, True, 0)
        effort_row.pack_start(self.effort_entry, True, True, 0)
        model_body.attach(self.effort_label, 0, 1, 1, 1)
        model_body.attach(effort_row, 1, 1, 1, 1)
        self.model_note = Gtk.Label(xalign=0, hexpand=True)
        self.model_note.get_style_context().add_class("dim-label")
        self.model_note.set_line_wrap(True)
        self.model_note.set_line_wrap_mode(Pango.WrapMode.WORD_CHAR)
        self.model_note.set_width_chars(1)
        self.model_note.set_max_width_chars(72)
        model_body.attach(self.model_note, 0, 2, 2, 1)
        self.form.pack_start(self.model_frame, False, False, 0)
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
        self.profile.get_child().connect("changed", self._profile_changed)
        self.model.get_child().connect("changed", self._model_changed)
        self.effort.connect("changed", self._effort_changed)
        self.effort_entry.get_child().connect("changed", self._effort_changed)
        self.folder.get_child().connect("changed", self._validate)
        for entry in (self.folder.get_child(), self.profile.get_child()):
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
            project_name=project.name if project else "",
            model=self._selected_model(),
            effort=self._selected_effort())

    def _selected_model(self):
        raw = self.model.get_child().get_text().strip()
        if not raw or raw == "Provider default":
            return ""
        return self._model_display_to_id.get(raw, raw)

    def _selected_model_choice(self):
        model_id = self._selected_model()
        return self._model_choices.get(model_id) if model_id else None

    def _selected_effort(self):
        provider = self.provider.get_active_id()
        spec = provider_model_spec(provider)
        if not spec.effort_supported:
            return ""
        if spec.effort_editable:
            raw = self.effort_entry.get_child().get_text().strip()
            return "" if raw == "Provider default" else raw
        return self.effort.get_active_id() or ""

    def _populate_model_choices(self, choices, selected_model=""):
        prev = self._updating_model_controls
        self._updating_model_controls = True
        try:
            self._model_choices = {}
            self._model_display_to_id = {"Provider default": ""}
            self._model_id_to_display = {}
            self.model.remove_all()
            self.model.append("", "Provider default")
            for choice in choices:
                if not choice.id or choice.id in self._model_choices:
                    continue
                display = f"{choice.label} — {choice.id}" if choice.label and choice.label != choice.id else choice.id
                self._model_choices[choice.id] = choice
                self._model_display_to_id[display] = choice.id
                self._model_id_to_display[choice.id] = display
                self.model.append(choice.id, display)
            if not selected_model:
                self.model.get_child().set_text("")
            elif selected_model in self._model_id_to_display:
                self.model.set_active_id(selected_model)
            else:
                self.model.get_child().set_text(selected_model)
        finally:
            self._updating_model_controls = prev

    def _sync_effort_sensitivity(self, spec):
        if not spec.effort_editable:
            return
        model_val = self._selected_model()
        effort_val = self._selected_effort()
        enabled = (not spec.effort_requires_model) or bool(model_val) or bool(effort_val)
        self.effort_entry.set_sensitive(enabled)
        if not enabled:
            self.effort_entry.set_tooltip_text("Select or enter a provider/model first to set an OpenCode variant (Alt+E)")
            self.effort_entry.get_child().set_tooltip_text("Select or enter a provider/model first to set an OpenCode variant (Alt+E)")
        else:
            self.effort_entry.set_tooltip_text("Enter an OpenCode model variant, or leave empty for provider default (Alt+E)")
            self.effort_entry.get_child().set_tooltip_text("Enter an OpenCode model variant, or leave empty for provider default (Alt+E)")

    def _sync_effort_controls(self, *, preserve_effort="", reset_editable=False):
        provider = self.provider.get_active_id()
        spec = provider_model_spec(provider)
        prev = self._updating_model_controls
        self._updating_model_controls = True
        try:
            self.effort_label.set_text_with_mnemonic(spec.effort_label)
            self.effort.set_visible(not spec.effort_editable)
            self.effort_entry.set_visible(spec.effort_editable)
            if spec.effort_editable:
                self.effort_label.set_mnemonic_widget(self.effort_entry.get_child())
                if reset_editable:
                    self.effort_entry.remove_all()
                    self.effort_entry.append("", "Provider default")
                    for effort in spec.default_efforts:
                        self.effort_entry.append(effort, effort)
                    self.effort_entry.get_child().set_placeholder_text(spec.effort_placeholder)
                    self.effort_entry.get_child().set_text(preserve_effort)
                self._sync_effort_sensitivity(spec)
                return
            self.effort_label.set_mnemonic_widget(self.effort)
            self.effort.remove_all()
            if not spec.effort_supported:
                self.effort.append("", "Not supported by Gemini CLI")
                self.effort.set_active_id("")
                self.effort.set_sensitive(False)
                self.effort.set_tooltip_text(
                    "Gemini CLI has no CLI effort/thinking flag; configure thinkingConfig via "
                    "modelConfigs.customAliases in settings.json and enter that alias in Model. (Alt+E)"
                )
                return
            if provider == "codex":
                choice = self._selected_model_choice()
                efforts = choice.efforts if (choice and choice.efforts) else spec.default_efforts
                default_label = (
                    f"Provider default ({choice.default_effort})"
                    if (choice and choice.default_effort)
                    else "Provider default"
                )
            else:
                efforts = spec.default_efforts
                default_label = "Provider default"
            self.effort.append("", default_label)
            for effort in efforts:
                self.effort.append(effort, effort)
            self.effort.set_active_id(preserve_effort if preserve_effort in efforts else "")
            self.effort.set_sensitive(True)
            self.effort.set_tooltip_text("Choose reasoning effort for the new chat, or leave on Provider default (Alt+E)")
        finally:
            self._updating_model_controls = prev

    def _update_model_note(self):
        provider = self.provider.get_active_id()
        spec = provider_model_spec(provider)
        parts = [spec.limitation_note]
        if self._model_loading:
            parts.append("Loading available models…")
        elif self._model_catalog is not None and self._model_catalog.provider == provider and self._model_catalog.note:
            if self._model_catalog.note not in spec.limitation_note:
                parts.append(self._model_catalog.note)
        self.model_note.set_text("\n".join(part for part in parts if part))

    def _model_changed(self, *_):
        if self._updating_model_controls:
            return
        provider = self.provider.get_active_id()
        spec = provider_model_spec(provider)
        if provider == "codex":
            self._sync_effort_controls(preserve_effort=self._selected_effort())
        elif spec.effort_requires_model:
            self._sync_effort_sensitivity(spec)
        self._validate()

    def _effort_changed(self, *_):
        if self._updating_model_controls:
            return
        self._pending_effort_restore = ""
        spec = provider_model_spec(self.provider.get_active_id())
        if spec.effort_requires_model:
            self._sync_effort_sensitivity(spec)
        self._validate()

    def _profile_changed(self, *_):
        self.projects.change_context()
        if self.provider.get_active_id() == "codex":
            context = ("codex", self.profile.get_child().get_text())
            if context != self._model_context:
                self._refresh_models()
        self._validate()

    def _refresh_models(self, *_):
        provider = self.provider.get_active_id()
        if not provider:
            return
        profile = self.profile.get_child().get_text() if provider == "codex" else ""
        self._model_context = (provider, profile)
        self._model_load_gen += 1
        generation = self._model_load_gen
        self._model_loading = True
        self._model_catalog = None
        self.model_spinner.set_visible(True)
        self.model_spinner.start()
        self._update_model_note()

        def work():
            try:
                catalog = discover_models(provider, profile=profile)
            except Exception as exc:
                spec = provider_model_spec(provider)
                detail = " ".join(str(exc).split())[:200] or f"Could not list models for {provider}."
                catalog = ModelCatalog(provider, spec.fallback_models, "unavailable", note=detail)
            if not self.closed:
                GLib.idle_add(self._apply_model_catalog, generation, catalog)

        threading.Thread(target=work, daemon=True).start()

    def _apply_model_catalog(self, generation, catalog):
        if self.closed or generation != self._model_load_gen:
            return False
        self._model_loading = False
        self.model_spinner.stop()
        self.model_spinner.set_visible(False)
        self._model_catalog = catalog
        current_model = self._selected_model()
        current_effort = self._pending_effort_restore or self._selected_effort()
        self._pending_effort_restore = ""
        self._populate_model_choices(catalog.models, selected_model=current_model)
        spec = provider_model_spec(self.provider.get_active_id())
        if spec.effort_editable:
            self._sync_effort_sensitivity(spec)
        else:
            self._sync_effort_controls(preserve_effort=current_effort)
        self._update_model_note()
        self._validate()
        return False

    def _provider_changed(self, *_):
        if self._current_provider is not None:
            self._provider_model_state[self._current_provider] = (
                self._selected_model(),
                self._selected_effort(),
            )
        previous = self.mode.get_active_id()
        provider = self.provider.get_active_id()
        self._current_provider = provider
        spec = provider_model_spec(provider)
        saved_model, saved_effort = self._provider_model_state.get(provider, ("", ""))
        self._pending_effort_restore = saved_effort if (spec.effort_supported and not spec.effort_editable) else ""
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
        self.model.get_child().set_placeholder_text(spec.model_placeholder)
        self._populate_model_choices(spec.fallback_models, selected_model=saved_model)
        self._sync_effort_controls(preserve_effort=saved_effort, reset_editable=True)
        self.goal.set_tooltip_text(
            ("Native Antigravity /goal objective for this new chat" if provider == "antigravity"
             else "Native Codex Goal objective for this new chat")
            + " (Ctrl+Enter to start; Enter inserts a line)"
        )
        self.projects.change_context()
        self._refresh_models()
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
        if event.keyval in (Gdk.KEY_Left, Gdk.KEY_Right) and not (
            event.state & (Gdk.ModifierType.CONTROL_MASK | Gdk.ModifierType.MOD1_MASK | Gdk.ModifierType.SHIFT_MASK)
        ):
            focused = self.get_focus()
            if focused is self.cancel and event.keyval == Gdk.KEY_Right and self.create.get_sensitive():
                self.create.grab_focus()
                return True
            if focused is self.create and event.keyval == Gdk.KEY_Left and self.cancel.get_sensitive():
                self.cancel.grab_focus()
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
