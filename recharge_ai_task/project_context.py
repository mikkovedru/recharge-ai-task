"""Display workspace context without inventing native chat membership."""
from contextlib import closing
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
import sqlite3
from urllib.parse import quote


def project_label(target):
    if isinstance(target.project_name, str) and target.project_name.strip():
        return target.project_name.strip()
    if isinstance(target.workspace_name, str) and target.workspace_name.strip():
        return target.workspace_name.strip()
    cwd = target.cwd.strip() if isinstance(target.cwd, str) else ""
    if cwd:
        path = PureWindowsPath(cwd) if "\\" in cwd or PureWindowsPath(cwd).drive else PurePosixPath(cwd)
        return path.name or str(path)
    return "Project unavailable"


def target_caption(target):
    return " · ".join(part for part in (project_label(target), target.title) if part)


def context_detail(target):
    if isinstance(target.project_name, str) and target.project_name.strip():
        return "Project: " + target.project_name.strip()
    if isinstance(target.workspace_name, str) and target.workspace_name.strip():
        return "Workspace: " + target.workspace_name.strip() + " (working-folder context; chat membership is not inferred)"
    if isinstance(target.cwd, str) and target.cwd.strip():
        return "Workspace folder: " + project_label(target) + " (named project unavailable)"
    return "Project and working folder unavailable"


def saved_workspace_names(home):
    """Return canonical roots with a unique project identity, else an empty label."""
    home = Path(home)
    names, roots, native_available = {}, [], False
    databases = sorted((p for p in home.glob("state_*.sqlite") if p.stem.split("_")[-1].isdigit()),
                       key=lambda p: int(p.stem.split("_")[-1]), reverse=True)
    for path in databases:
        with closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, timeout=1)) as db:
            if not {"id", "name"} <= {r[1] for r in db.execute("PRAGMA table_info(projects)")}:
                continue
            names = dict(db.execute("SELECT id,name FROM projects"))
            native_available = True
            if {"project_id", "path"} <= {r[1] for r in db.execute("PRAGMA table_info(project_roots)")}:
                roots = list(db.execute("SELECT project_id,path FROM project_roots"))
            break
    # Malformed desktop JSON must not hide valid native root metadata. The
    # membership reader reports that error separately during target discovery.
    try:
        from .targets import read_codex_global_state
        state = read_codex_global_state(home)
    except (OSError, sqlite3.Error, ValueError):
        state = {}
    state = state if isinstance(state, dict) else {}
    legacy = state.get("local-projects", {})
    mappings = state.get("app-server-project-id-by-legacy-project-id-by-host", {})
    mappings = mappings.get(f"local:{home}", {}) if isinstance(mappings, dict) else {}
    for identity, project in (legacy.items() if isinstance(legacy, dict) else ()):
        if not isinstance(project, dict):
            continue
        native_id = mappings.get(identity, identity) if isinstance(mappings, dict) else identity
        if not isinstance(native_id, str):
            native_id = identity
        if native_available and isinstance(mappings, dict) and identity in mappings and native_id not in names:
            continue  # Do not revive a deleted migrated project's old label.
        name = names.get(native_id, project.get("name"))
        paths = project.get("rootPaths", [])
        if not isinstance(name, str) or not name.strip() or not isinstance(paths, list):
            continue
        names[native_id] = name
        roots.extend((native_id, root) for root in paths)
    candidates = {}
    for identity, root in roots:
        name = names.get(identity)
        if not isinstance(root, str) or not Path(root).is_absolute() or not isinstance(name, str) or not name.strip():
            continue
        try:
            path = Path(root).resolve()
        except (OSError, RuntimeError):
            continue
        candidates.setdefault(path, {})[identity] = name.strip()
    return {path: next(iter(values.values())) if len(values) == 1 else "" for path, values in candidates.items()}


def workspace_name(cwd, roots):
    if not isinstance(cwd, str) or not cwd or not Path(cwd).is_absolute():
        return ""
    try:
        path = Path(cwd).expanduser().resolve()
    except (OSError, RuntimeError):
        return ""
    matches = [root for root in roots if path.is_relative_to(root)]
    return roots[max(matches, key=lambda root: len(root.parts))] if matches else ""
