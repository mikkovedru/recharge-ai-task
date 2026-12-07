"""Named native Codex projects and directory-based workspaces for other CLIs."""
from contextlib import closing
from dataclasses import dataclass, field
import json
from pathlib import Path
import sqlite3
import uuid

from .config import PROVIDERS, config_dir
from .goal_control import NativeGoals
from .targets import codex_home


@dataclass(frozen=True)
class Project:
    id: str
    name: str
    roots: tuple[str, ...]
    provider: str = "codex"
    profile: str = ""
    legacy: bool = False


@dataclass(frozen=True)
class ProjectCatalog:
    projects: tuple[Project, ...]
    notice: str = ""


def profile_home(profile):
    return str(Path(profile).expanduser().resolve() if profile else codex_home().resolve())


def _database():
    db = sqlite3.connect(config_dir() / "projects.sqlite", timeout=5)
    db.execute("CREATE TABLE IF NOT EXISTS workspaces (id TEXT PRIMARY KEY, provider TEXT, name TEXT, cwd TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS aliases (profile TEXT, legacy TEXT, native TEXT, PRIMARY KEY(profile,legacy))")
    return db


def _native(record, home):
    if not isinstance(record, dict) or not all(isinstance(record.get(k), str) and record[k] for k in ("id", "name")):
        raise ValueError("Codex returned an invalid project identity")
    roots = record.get("roots")
    if not isinstance(roots, list) or any(not isinstance(root, dict) or not isinstance(root.get("path"), str)
            or not Path(root["path"]).is_absolute() for root in roots):
        raise ValueError("Codex returned invalid project folders")
    return Project(record["id"], record["name"], tuple(root["path"] for root in roots), profile=home)


def _legacy(home):
    from .targets import read_codex_global_state
    state = read_codex_global_state(home)
    if not isinstance(state, dict):
        raise ValueError("Invalid saved Codex project state")
    records = state.get("local-projects", {})
    migrations = state.get("app-server-project-id-by-legacy-project-id-by-host", {})
    mapped = migrations.get(f"local:{home}", {}) if isinstance(migrations, dict) else {}
    if not isinstance(records, dict) or not isinstance(mapped, dict):
        raise ValueError("Invalid saved Codex projects")
    projects = []
    for identity, value in records.items():
        if not isinstance(value, dict) or not isinstance(value.get("name"), str) or not value["name"].strip():
            continue
        roots = value.get("rootPaths", [])
        if not isinstance(roots, list) or any(not isinstance(root, str) or not Path(root).is_absolute() for root in roots):
            continue
        projects.append(Project(identity, value["name"], tuple(roots), profile=home, legacy=True))
    return projects, mapped


def load_projects(provider, profile="", targets=()):
    if provider == "antigravity":
        import os
        from .antigravity import load_antigravity_projects
        projects = []
        seen_ids = set()
        known_roots = set()
        native = load_antigravity_projects()
        ordered = sorted(
            native.values(),
            key=lambda p: (p.id in ("default-cli-project", "outside-of-project"), p.name.casefold()),
        )
        for proj in ordered:
            if proj.id in ("default-cli-project", "outside-of-project") and not proj.roots:
                continue
            projects.append(Project(proj.id, proj.name, proj.roots, "antigravity"))
            seen_ids.add(proj.id)
            for root in proj.roots:
                known_roots.add(os.path.realpath(root))
        with closing(_database()) as db:
            records = db.execute("SELECT id,name,cwd FROM workspaces WHERE provider=? ORDER BY name", (provider,)).fetchall()
        for identity, name, cwd in records:
            if identity in seen_ids or os.path.realpath(cwd) in known_roots:
                continue
            projects.append(Project(identity, name, (cwd,), provider))
            seen_ids.add(identity)
            known_roots.add(os.path.realpath(cwd))
        for target in targets:
            if target.provider == provider and target.cwd and os.path.realpath(target.cwd) not in known_roots:
                projects.append(Project("folder:" + target.cwd, target.project_name or Path(target.cwd).name,
                                        (target.cwd,), provider))
                known_roots.add(os.path.realpath(target.cwd))
        return ProjectCatalog(tuple(projects))
    if provider != "codex":
        import os
        with closing(_database()) as db:
            records = db.execute("SELECT id,name,cwd FROM workspaces WHERE provider=? ORDER BY name", (provider,)).fetchall()
        projects = [Project(identity, name, (cwd,), provider) for identity, name, cwd in records]
        known = {os.path.realpath(root) for project in projects for root in project.roots}
        if provider == "claude":
            from .claude import claude_state_path
            try:
                state = json.loads(claude_state_path().read_text(encoding="utf-8"))
            except (OSError, ValueError):
                state = {}
            claude_projects = state.get("projects") if isinstance(state, dict) else None
            if isinstance(claude_projects, dict):
                for raw_path in sorted(claude_projects):
                    if not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
                        continue
                    resolved_dir = Path(raw_path)
                    if not resolved_dir.is_dir():
                        continue
                    canon = os.path.realpath(raw_path)
                    if canon in known:
                        continue
                    projects.append(Project("claude:" + raw_path, resolved_dir.name or raw_path, (raw_path,), provider))
                    known.add(canon)
        elif provider == "opencode":
            from urllib.parse import quote
            xdg = Path(os.environ.get("XDG_DATA_HOME", str(Path.home() / ".local/share"))).expanduser()
            db_path = xdg / "opencode" / "opencode.db"
            try:
                if db_path.is_file() and not db_path.is_symlink():
                    with closing(sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=1)) as db:
                        cols = {r[1] for r in db.execute("PRAGMA table_info(project)")}
                        if "worktree" in cols:
                            select_cols = [c for c in ("id", "worktree", "name") if c in cols]
                            where = " WHERE time_archived IS NULL" if "time_archived" in cols else ""
                            rows = db.execute(f"SELECT {','.join(select_cols)} FROM project{where}").fetchall()
                            for row in rows:
                                item = dict(zip(select_cols, row))
                                worktree = item.get("worktree")
                                if not isinstance(worktree, str) or not Path(worktree).is_absolute() or worktree == "/":
                                    continue
                                resolved_dir = Path(worktree)
                                if not resolved_dir.is_dir():
                                    continue
                                canon = os.path.realpath(worktree)
                                if canon in known:
                                    continue
                                label = str(item.get("name") or "").strip() or resolved_dir.name or worktree
                                pid = str(item.get("id") or ("opencode:" + worktree))
                                projects.append(Project("opencode:" + pid, label, (worktree,), provider))
                                known.add(canon)
            except (OSError, sqlite3.Error):
                pass
        for target in targets:
            if target.provider == provider and target.cwd and os.path.realpath(target.cwd) not in known:
                projects.append(Project("folder:" + target.cwd, target.project_name or Path(target.cwd).name,
                                        (target.cwd,), provider))
                known.add(os.path.realpath(target.cwd))
        return ProjectCatalog(tuple(projects))
    home = profile_home(profile)
    notices = []
    try:
        legacy, mapped = _legacy(home)
    except Exception as exc:
        legacy, mapped = [], {}
        notices.append(f"Could not read saved desktop projects: {exc}")
    with closing(_database()) as db:
        aliases = dict(db.execute("SELECT legacy,native FROM aliases WHERE profile=?", (home,)))
    aliases.update(mapped)
    native = []
    try:
        with NativeGoals(home, experimental=True) as goals:
            cursor, seen = None, set()
            while True:
                response = goals.server.call("project/list", {"limit": 100, "cursor": cursor})
                native.extend(_native(record, home) for record in response["data"])
                cursor = response.get("nextCursor")
                if not cursor:
                    break
                if cursor in seen:
                    raise ValueError("Codex repeated its project-list cursor")
                seen.add(cursor)
    except Exception as exc:
        notices.append(f"Could not load native Codex projects: {exc}. Open Codex for this profile and refresh projects.")
    ids = {project.id for project in native}
    # Never infer native membership by name or by an equal working folder.
    legacy = [project for project in legacy if aliases.get(project.id) not in ids]
    return ProjectCatalog(tuple(native + legacy), "\n".join(notices))


def resolve_project(server, identity, home, *, legacy=False):
    if not legacy:
        project = _native(server.call("project/read", {"projectId": identity})["project"], home)
        if project.id != identity:
            raise ValueError("Codex returned a different project")
        return project
    projects, mapped = _legacy(home)
    project = next((project for project in projects if project.id == identity), None)
    if project is None:
        raise ValueError("The saved project was removed; refresh projects")
    with closing(_database()) as db:
        row = db.execute("SELECT native FROM aliases WHERE profile=? AND legacy=?", (home, identity)).fetchone()
    native_id = mapped.get(identity) or (row[0] if row else None)
    if native_id:
        return resolve_project(server, native_id, home)
    # Match the desktop's import key. Repeated imports (including its later
    # migration) resolve to the same project, without editing its live JSON.
    imported = _native(server.call("project/import", {"idempotencyKey": identity, "name": project.name,
        "roots": [{"path": root} for root in project.roots]})["project"], home)
    with closing(_database()) as db, db:
        db.execute("INSERT OR REPLACE INTO aliases VALUES (?,?,?)", (home, identity, imported.id))
    return imported


@dataclass(frozen=True)
class ProjectRequest:
    provider: str
    name: str
    cwd: str
    profile: str = ""
    create_folder: bool = False
    operation_id: str = field(default_factory=lambda: str(uuid.uuid4()))

    def validate(self):
        if self.provider not in PROVIDERS:
            raise ValueError("Choose a supported provider")
        if not self.name.strip():
            raise ValueError("Enter the new project name")
        if not self.cwd.strip() or "\0" in self.cwd + self.name + self.profile:
            raise ValueError("Choose the new project's working folder")
        path = Path(self.cwd).expanduser()
        if path.exists() and not path.is_dir():
            raise ValueError("The project folder path points to a file")
        if not path.is_dir() and not self.create_folder:
            raise ValueError("Choose an existing folder or enable Create folder")
        if self.provider == "codex" and self.profile and not Path(self.profile).expanduser().is_dir():
            raise ValueError("Choose an existing Codex profile")


def create_project(request):
    request.validate()
    path = Path(request.cwd).expanduser().resolve()
    if request.create_folder:
        path.mkdir(parents=True, exist_ok=True)
    name = request.name.strip()
    home = profile_home(request.profile) if request.provider == "codex" else ""
    key = request.operation_id
    if request.provider == "codex":
        with NativeGoals(home, experimental=True) as goals:
            record = goals.server.call("project/create", {"idempotencyKey": "recharge:" + key,
                "name": name, "roots": [{"path": str(path)}]})["project"]
        project = _native(record, home)
        if project.name != name or project.roots != (str(path),):
            raise ValueError("Codex did not confirm the requested project; refresh projects before retrying")
        return project
    if request.provider == "antigravity":
        from .antigravity import create_antigravity_project
        created = create_antigravity_project(key, name, path)
        return Project(created.id, created.name, created.roots, "antigravity")
    with closing(_database()) as db, db:
        db.execute("INSERT OR IGNORE INTO workspaces VALUES (?,?,?,?)", (key, request.provider, name, str(path)))
    return Project(key, name, (str(path),), request.provider)
