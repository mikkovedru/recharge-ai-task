"""Named-project selection and creation, separate from workspace folders."""
from pathlib import Path
import threading
import uuid

from gi.repository import GObject, GLib, Gtk, Pango

from .projects import ProjectRequest, create_project, load_projects


def choose_folder(parent, entry):
    chooser = Gtk.FileChooserDialog(title="Choose working folder", transient_for=parent,
                                   action=Gtk.FileChooserAction.SELECT_FOLDER)
    chooser.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Choose folder", Gtk.ResponseType.OK)
    chooser.set_default_response(Gtk.ResponseType.OK)
    path = Path(entry.get_text()).expanduser()
    if path.is_dir():
        chooser.set_current_folder(str(path.resolve()))
    if chooser.run() == Gtk.ResponseType.OK:
        entry.set_text(chooser.get_filename())
    chooser.destroy()


class ProjectPicker(Gtk.Frame):
    __gsignals__ = {"changed": (GObject.SignalFlags.RUN_LAST, None, ())}

    def __init__(self, *, provider, profile, targets=(), cwd=""):
        super().__init__(label="Project")
        self.provider, self.profile = provider, profile
        self.targets = tuple(targets)
        self.records = {}
        self.generation = 0
        self.closed = False
        self.context = None
        self.loading = False
        self.missing_selection = None
        self.dialog = None
        self.connect("destroy", lambda *_: setattr(self, "closed", True))
        body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6, margin=8)
        self.add(body)
        row = Gtk.Box(spacing=6)
        self.choice = Gtk.ComboBoxText(hexpand=True)
        for renderer in self.choice.get_cells():
            renderer.set_property("ellipsize", Pango.EllipsizeMode.END)
            renderer.set_property("max-width-chars", 32)
        self.choice.set_tooltip_text("Choose a named project; its working folders appear below")
        self.choice.get_accessible().set_name("Project")
        self.choice.append("", "No project — use working folder")
        self.choice.set_active(0)
        self.choice.connect("changed", self._selected)
        row.pack_start(self.choice, True, True, 0)
        self.new_button = Gtk.Button(label="New project…")
        self.new_button.set_tooltip_text("Create a named project, with an existing or new working folder (Enter / Space)")
        self.new_button.connect("clicked", self._new)
        row.pack_start(self.new_button, False, False, 0)
        self.refresh_button = Gtk.Button.new_from_icon_name("view-refresh-symbolic", Gtk.IconSize.BUTTON)
        self.refresh_button.set_tooltip_text("Reload projects for this provider and profile (Enter / Space)")
        self.refresh_button.connect("clicked", lambda *_: self.refresh())
        row.pack_start(self.refresh_button, False, False, 0)
        body.pack_start(row, False, False, 0)
        self.folder = Gtk.ComboBoxText.new_with_entry()
        for path in sorted({target.cwd for target in targets if target.cwd}):
            self.folder.append_text(path)
        self.folder.get_child().set_text(cwd)
        self.folder.set_hexpand(True)
        self.folder.set_tooltip_text("Working folder for this chat; project identity is selected above")
        self.folder.get_child().set_activates_default(True)
        self.folder.get_child().connect("changed", lambda *_: self.emit("changed"))
        label = Gtk.Label.new_with_mnemonic("_Working folder")
        label.set_xalign(0)
        label.set_mnemonic_widget(self.folder.get_child())
        body.pack_start(label, False, False, 0)
        folders = Gtk.Box(spacing=6)
        folders.pack_start(self.folder, True, True, 0)
        browse = Gtk.Button(label="Browse…")
        browse.set_tooltip_text("Choose an existing working folder (Enter / Space)")
        browse.connect("clicked", lambda *_: choose_folder(self.get_toplevel(), self.folder.get_child()))
        folders.pack_start(browse, False, False, 0)
        body.pack_start(folders, False, False, 0)
        self.notice = Gtk.Label(xalign=0, wrap=True, max_width_chars=55)
        body.pack_start(self.notice, False, False, 0)

    def selected(self):
        return self.records.get(self.choice.get_active_id())

    def change_context(self):
        context = (self.provider(), self.profile() if self.provider() == "codex" else "")
        if context != self.context:
            self.context = context
            self.records = {}
            self.missing_selection = None
            self._fill()
            self.refresh()

    def _fill(self, selected=""):
        self.choice.remove_all()
        self.choice.append("", "No project — use working folder")
        for identity, project in self.records.items():
            root = project.roots[0] if project.roots else "choose a working folder below"
            self.choice.append(identity, f"{project.name} · {root}")
        self.choice.set_active_id(selected if selected in self.records else "")

    def _selected(self, *_):
        if self.choice.get_active_id() != self.missing_selection:
            self.missing_selection = None
        project = self.selected()
        if project:
            current = self.folder.get_child().get_text()
            self.folder.remove_all()
            for root in project.roots:
                self.folder.append_text(root)
            if not project.roots:
                folder = current or str(Path.home())
            elif current in project.roots:
                folder = current
            else:
                folder = next((root for root in project.roots if Path(root).is_dir()), project.roots[0])
            self.folder.get_child().set_text(folder)
            self.choice.set_tooltip_text(f"{project.name}\nID: {project.id}\n" + "\n".join(project.roots))
        self.emit("changed")

    def refresh(self):
        self.generation += 1
        generation, context = self.generation, self.context
        self.loading = True
        selected = self.choice.get_active_id()
        previous = self.selected()
        self.choice.set_sensitive(False)
        self.refresh_button.set_sensitive(False)
        self.notice.set_text("Loading projects…")
        self.emit("changed")
        def work():
            try:
                catalog, error = load_projects(*context, targets=self.targets), None
            except Exception as exc:
                catalog, error = None, str(exc) or type(exc).__name__
            def finish():
                if self.closed or generation != self.generation:
                    return False
                self.loading = False
                self.records = {project.id: project for project in catalog.projects} if catalog else {}
                missing = bool(selected and selected not in self.records and previous)
                if missing:
                    self.records[selected] = previous
                folder = self.folder.get_child().get_text()
                self._fill(selected)
                if self.choice.get_active_id() == selected:
                    self.folder.get_child().set_text(folder)
                self.missing_selection = selected if missing else None
                self.notice.set_text(error or catalog.notice or
                    ("Select a saved project or create a new one." if self.provider() in ("codex", "antigravity") else
                     "This provider uses folder-based workspaces. Named workspaces are remembered by Recharge."))
                if missing:
                    self.notice.set_text("The selected project is unavailable. Refresh projects or choose another project. " + self.notice.get_text())
                self.choice.set_sensitive(True)
                self.refresh_button.set_sensitive(True)
                self.emit("changed")
                return False
            GLib.idle_add(finish)
        threading.Thread(target=work, daemon=True).start()

    def _new(self, *_):
        if self.dialog is not None and not self.dialog.closed:
            self.dialog.present()
            return
        def created(project):
            self.generation += 1
            self.loading = False
            self.missing_selection = None
            self.records[project.id] = project
            self._fill(project.id)
            self.notice.set_text("Project created. Enter your instructions, then add the pending chat to targets.")
            self.refresh_button.set_sensitive(True)
            self.choice.set_sensitive(True)
        self.dialog = NewProjectDialog(self.get_toplevel(), provider=self.provider(), profile=self.profile(),
            cwd=self.folder.get_child().get_text(), on_created=created)


class NewProjectDialog(Gtk.Dialog):
    def __init__(self, parent, *, provider, profile, cwd="", on_created):
        super().__init__(title="New project", transient_for=parent, modal=True, destroy_with_parent=True)
        self.set_default_size(520, 300)
        self.provider, self.profile, self.on_created = provider, profile, on_created
        self.busy = False
        self.closed = False
        self.operation_id = str(uuid.uuid4())
        self.operation_signature = None
        self.connect("destroy", lambda *_: setattr(self, "closed", True))
        self.connect("delete-event", lambda *_: self.busy)
        self.cancel = self.add_button("Cancel", Gtk.ResponseType.CANCEL)
        self.create = self.add_button("Create project", Gtk.ResponseType.OK)
        self.create.get_style_context().add_class("suggested-action")
        self.create.set_tooltip_text("Create this named project and its folder if requested (Enter)")
        self.set_default_response(Gtk.ResponseType.OK)
        self.connect("response", self._response)
        self.body = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8, margin=12)
        self.get_content_area().pack_start(self.body, True, True, 0)
        self.name = Gtk.Entry(activates_default=True)
        self.name.set_placeholder_text("Project name")
        self.folder = Gtk.Entry(text=cwd, activates_default=True, hexpand=True)
        for caption, widget in (("_Name", self.name), ("Working _folder", self.folder)):
            label = Gtk.Label.new_with_mnemonic(caption)
            label.set_xalign(0)
            label.set_mnemonic_widget(widget)
            self.body.pack_start(label, False, False, 0)
            if widget is self.folder:
                row = Gtk.Box(spacing=6)
                row.pack_start(widget, True, True, 0)
                browse = Gtk.Button(label="Browse…")
                browse.set_tooltip_text("Choose an existing folder for the project (Enter / Space)")
                browse.connect("clicked", lambda *_: choose_folder(self, self.folder))
                row.pack_start(browse, False, False, 0)
                self.body.pack_start(row, False, False, 0)
            else:
                self.body.pack_start(widget, False, False, 0)
            widget.connect("changed", self._validate)
        self.make_folder = Gtk.CheckButton(label="Create folder if it doesn't exist")
        self.make_folder.set_tooltip_text("Create the entered folder and any missing parent folders when you create the project")
        self.make_folder.connect("toggled", self._validate)
        self.body.pack_start(self.make_folder, False, False, 0)
        self.status = Gtk.Label(xalign=0, wrap=True, max_width_chars=52)
        self.get_content_area().pack_start(self.status, False, False, 12)
        self.show_all()
        self._validate()
        self.name.grab_focus()

    def request(self):
        signature = (self.provider, self.name.get_text(), self.folder.get_text(), self.profile, self.make_folder.get_active())
        if signature != self.operation_signature:
            self.operation_id = str(uuid.uuid4())
            self.operation_signature = signature
        return ProjectRequest(*signature, operation_id=self.operation_id)

    def _validate(self, *_):
        if self.busy or not hasattr(self, "make_folder"):
            return
        try:
            self.request().validate()
        except ValueError as exc:
            self.create.set_sensitive(False)
            self.status.set_text(str(exc))
        else:
            self.create.set_sensitive(True)
            self.status.set_text("Creates a native Codex project." if self.provider == "codex" else
                                 "Creates a native Antigravity project." if self.provider == "antigravity" else
                                 "Saves a named workspace for this provider in Recharge.")

    def _response(self, _dialog, response):
        if self.busy:
            return
        if response != Gtk.ResponseType.OK:
            self.destroy()
            return
        self._validate()
        if not self.create.get_sensitive():
            return
        request = self.request()
        self.busy = True
        self.body.set_sensitive(False)
        self.cancel.set_sensitive(False)
        self.create.set_sensitive(False)
        self.status.set_text("Creating project…")
        def work():
            try:
                result, error = create_project(request), None
            except Exception as exc:
                result, error = None, str(exc) or type(exc).__name__
            def finish():
                if self.closed:
                    return False
                self.busy = False
                if error:
                    self.body.set_sensitive(True)
                    self.cancel.set_sensitive(True)
                    self.create.set_sensitive(True)
                    self.status.set_text(error + ". Retry with the same name and folder to check the same project request; any created folder is retained.")
                else:
                    self.on_created(result)
                    self.destroy()
                return False
            GLib.idle_add(finish)
        threading.Thread(target=work, daemon=True).start()
