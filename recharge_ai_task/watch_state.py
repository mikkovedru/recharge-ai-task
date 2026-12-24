"""Atomic recovery checkpoints scoped independently per (mode, provider, profile)."""
from contextlib import closing
import hashlib
import json
import os
import tempfile
import time
from dataclasses import fields
from copy import deepcopy
from pathlib import Path

from .config import config_dir
from .fs_security import ensure_private_dir, ensure_private_file
from .quota import codex_target_profile, normalize_profile_path
from .storage.database import open_recharge_db, recharge_db_path


def codex_profile_worker_key(profile: str) -> str:
    """Return the deterministic worker key for one normalized Codex profile."""
    digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()[:12]
    return f"codex:{digest}"


def scope_profile(provider: str, profile: str | None = None) -> str:
    """Return the canonical normalized profile path for one (provider, profile) scope."""
    canonical = normalize_profile_path(profile)
    if canonical:
        return canonical
    name = (provider or "codex").strip().lower()
    if name == "codex":
        from .targets import codex_home
        return normalize_profile_path(codex_home())
    if name == "claude":
        from .claude import claude_home
        return normalize_profile_path(claude_home())
    if name == "muse":
        from .session_catalog import muse_home
        return normalize_profile_path(muse_home())
    if name == "antigravity":
        from .antigravity import antigravity_cli_home
        return normalize_profile_path(antigravity_cli_home())
    if name == "gemini":
        from .google_ai import gemini_home
        return normalize_profile_path(gemini_home())
    if name == "opencode":
        from .opencode import opencode_data_home
        return normalize_profile_path(opencode_data_home())
    return ""


def scope_state_path(provider: str, profile: str | None = None, *, mode: str = "desktop") -> Path:
    """Return the stable checkpoint path keyed only by (mode, provider, canonical_profile)."""
    canonical_mode = (mode or "desktop").strip().lower()
    canonical_provider = (provider or "codex").strip().lower()
    canonical_profile = scope_profile(canonical_provider, profile)
    payload = json.dumps([canonical_mode, canonical_provider, canonical_profile], separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]
    return config_dir() / f"watch-state-{canonical_mode}-{canonical_provider}-{digest}.json"


def _config_mode(_config) -> str:
    # Recovery checkpoints track desktop watch state regardless of AppConfig's CLI mode default.
    return "desktop"


def config_scopes(config) -> list[tuple[str, str, str]]:
    """Return active (worker_key, provider, canonical_profile) scopes for AppConfig or WatchConfig."""
    if not hasattr(config, "monitored_targets"):
        provider = (getattr(config, "provider", "codex") or "codex").strip().lower()
        if provider != "all":
            return [(provider, provider, scope_profile(provider, getattr(config, "profile", None)))]
        targets = tuple(getattr(config, "desktop_targets", ()))
    else:
        targets = tuple(config.monitored_targets())
    providers = sorted({t.provider for t in targets})
    scopes: list[tuple[str, str, str]] = []
    for provider in providers:
        if provider != "codex":
            scopes.append((provider, provider, scope_profile(provider, None)))
            continue
        profiles = sorted({
            scope_profile("codex", codex_target_profile(t))
            for t in targets
            if t.provider == "codex"
        })
        if len(profiles) == 1:
            scopes.append(("codex", "codex", profiles[0]))
        else:
            for profile in profiles:
                scopes.append((codex_profile_worker_key(profile), "codex", profile))
    return scopes


def legacy_state_path(config) -> Path:
    """Return the legacy combined-hash checkpoint path for read-only migration fallback."""
    targets = (
        config.monitored_targets()
        if hasattr(config, "monitored_targets")
        else list(getattr(config, "desktop_targets", ()))
    )
    identity = [getattr(config, "codex_path", None), sorted({t.instance for t in targets})]
    providers = {t.provider for t in targets}
    if providers != {"codex"}:
        from .claude import claude_home
        from .session_catalog import muse_home
        from .antigravity import antigravity_cli_home
        profiles = {
            "claude": str(claude_home().resolve()),
            "muse": str(muse_home().resolve()),
            "antigravity": str(antigravity_cli_home().resolve()),
        }
        identity = [
            sorted({(t.provider, t.instance or profiles.get(t.provider, "")) for t in targets}),
            [(p, profiles.get(p), getattr(config, p + "_path", None)) for p in sorted(providers)],
        ]
    key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()[:20]
    return config_dir() / f"watch-state-{key}.json"


def state_path(config) -> Path:
    """Return the stable per-scope checkpoint path for single-scope configs, or legacy combined path."""
    scopes = config_scopes(config)
    if len(scopes) == 1:
        _worker_key, provider, profile = scopes[0]
        return scope_state_path(provider, profile, mode=_config_mode(config))
    return legacy_state_path(config)


def to_dict(state):
    data = {f.name: getattr(state, f.name) for f in fields(state) if f.name != "progress"}
    data["delivered"] = sorted(state.delivered)
    data["seen_resets"] = sorted(state.seen_resets)[-32:]
    data["repeated_block"] = sorted(state.repeated_block)
    return deepcopy(data)


def _atomic_write_json(path: Path, data: dict) -> None:
    ensure_private_dir(path.parent)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(data, stream)
        ensure_private_file(Path(temporary))
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _read_json_file(path: Path) -> dict:
    ensure_private_file(path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, TypeError, KeyError) as exc:
        raise RuntimeError(f"Cannot read recovery checkpoint {path.name}: {exc}") from exc


def _save_scope_db(mode: str, provider: str, canonical_profile: str, data: dict) -> Path:
    db_path = recharge_db_path()
    with closing(open_recharge_db(db_path)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO watch_state(mode, provider, profile, payload_json, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (mode, provider, canonical_profile, json.dumps(data), time.time()),
        )
    return db_path


def _load_scope_db(mode: str, provider: str, canonical_profile: str) -> dict | None:
    db_path = recharge_db_path()
    with closing(open_recharge_db(db_path)) as db:
        row = db.execute(
            "SELECT payload_json FROM watch_state WHERE mode=? AND provider=? AND profile=?",
            (mode, provider, canonical_profile),
        ).fetchone()
    if row is None:
        return None
    try:
        parsed = json.loads(row[0])
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError) as exc:
        raise RuntimeError(f"Cannot read recovery checkpoint {mode}/{provider}: {exc}") from exc


def save_scope(provider: str, state, profile: str | None = None, *, mode: str = "desktop") -> Path:
    """Persist one (mode, provider, profile) WatchState in unified ``recharge.sqlite``."""
    canonical_mode = (mode or "desktop").strip().lower()
    canonical_provider = (provider or "codex").strip().lower()
    canonical_profile = scope_profile(canonical_provider, profile)
    return _save_scope_db(canonical_mode, canonical_provider, canonical_profile, to_dict(state))


def load_scope(
    provider: str,
    profile: str | None = None,
    *,
    mode: str = "desktop",
    legacy_state=None,
    legacy_key: str | None = None,
):
    """Load one (mode, provider, profile) WatchState from ``recharge.sqlite`` or legacy JSON."""
    from .watch import WatchState
    canonical_mode = (mode or "desktop").strip().lower()
    canonical_provider = (provider or "codex").strip().lower()
    canonical_profile = scope_profile(canonical_provider, profile)
    stored = _load_scope_db(canonical_mode, canonical_provider, canonical_profile)
    if stored is not None:
        return from_dict(stored)
    path = scope_state_path(canonical_provider, canonical_profile, mode=canonical_mode)
    if path.exists():
        return from_dict(_read_json_file(path))
    if legacy_state is not None:
        raw_children = (
            legacy_state.get("provider_states")
            if isinstance(legacy_state, dict)
            else getattr(legacy_state, "provider_states", None)
        )
        if isinstance(raw_children, dict) and raw_children:
            key = legacy_key or provider
            child = raw_children.get(key)
            if isinstance(child, dict):
                return from_dict(child)
            return WatchState()
        if isinstance(legacy_state, dict):
            return from_dict(legacy_state)
        return from_dict(to_dict(legacy_state))
    return WatchState()


def save(path_or_config, state):
    """Save WatchState to an explicit file path or independently per config scope in ``recharge.sqlite``."""
    if isinstance(path_or_config, (str, os.PathLike)):
        _atomic_write_json(Path(path_or_config), to_dict(state))
        return
    mode = _config_mode(path_or_config)
    scopes = config_scopes(path_or_config)
    if not scopes:
        return
    if len(scopes) == 1 and not state.provider_states:
        _worker_key, provider, profile = scopes[0]
        save_scope(provider, state, profile, mode=mode)
        return
    if len(scopes) == 1:
        _worker_key, provider, profile = scopes[0]
        _save_scope_db(mode, provider, profile, to_dict(state))
        return
    db_path = recharge_db_path()
    now = time.time()
    with closing(open_recharge_db(db_path)) as db, db:
        for worker_key, provider, profile in scopes:
            raw = state.provider_states.get(worker_key)
            if isinstance(raw, dict):
                db.execute(
                    "INSERT OR REPLACE INTO watch_state(mode, provider, profile, payload_json, updated_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (mode, provider, profile, json.dumps(raw), now),
                )


def from_dict(data):
    from .watch import WatchState
    data = {f.name: data[f.name] for f in fields(WatchState) if f.name in data and f.name != "progress"}
    data["delivered"] = set(data.get("delivered", []))
    data["seen_resets"] = {tuple(row) for row in data.get("seen_resets", [])}
    data["repeated_block"] = {tuple(row) for row in data.get("repeated_block", [])}
    state = WatchState(**data)
    if state.in_flight:
        from .activity import record
        from .delivery_status import append_status
        from .targets import Target
        identity = json.loads(state.in_flight[0])
        target = Target(identity[-3], identity[-1], state.in_flight[1], instance=identity[-2],
                        provider=identity[0] if len(identity) == 4 else "codex",
                        project_name=state.in_flight[2] if len(state.in_flight) > 2 else "")
        record(target, "automatic", "signals", "uncertain",
               append_status("The previous worker stopped during delivery. Check this chat before sending again manually.", target))
        state.delivered.add(state.in_flight[0])
        state.in_flight = None
    return state


def load(path_or_config):
    """Load WatchState from an explicit file path or independently per config scope."""
    from .watch import WatchState
    if isinstance(path_or_config, (str, os.PathLike)):
        path = Path(path_or_config)
        if not path.exists():
            return WatchState()
        return from_dict(_read_json_file(path))
    mode = _config_mode(path_or_config)
    scopes = config_scopes(path_or_config)
    if not scopes:
        return WatchState()
    missing = any(
        _load_scope_db(mode, provider, profile) is None
        and not scope_state_path(provider, profile, mode=mode).exists()
        for _worker_key, provider, profile in scopes
    )
    legacy_raw = None
    if missing:
        legacy_path = legacy_state_path(path_or_config)
        if legacy_path.exists():
            legacy_raw = _read_json_file(legacy_path)
    if len(scopes) == 1:
        worker_key, provider, profile = scopes[0]
        return load_scope(
            provider,
            profile,
            mode=mode,
            legacy_state=legacy_raw,
            legacy_key=worker_key,
        )
    has_legacy_children = isinstance(legacy_raw, dict) and bool(legacy_raw.get("provider_states"))
    scoped_legacy = legacy_raw if has_legacy_children else None
    children = {
        worker_key: load_scope(
            provider,
            profile,
            mode=mode,
            legacy_state=scoped_legacy,
            legacy_key=worker_key,
        )
        for worker_key, provider, profile in scopes
    }
    return WatchState(
        provider_states={worker_key: to_dict(child) for worker_key, child in children.items()},
        awaiting_initial_block=any(child.awaiting_initial_block for child in children.values()),
    )
