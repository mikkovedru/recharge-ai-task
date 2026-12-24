"""Persistent user settings."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields as dataclass_fields, replace
import errno
import json
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Literal

from ._migration import LEGACY_CONTINUE_PROMPT, environment_value, import_settings
from .desktop_input import DEFAULT_WINDOW_TITLES
from .fs_security import ensure_private_dir, ensure_private_file

Mode = Literal["cli", "desktop"]
PROVIDER_LABELS = {"codex": "OpenAI Codex", "claude": "Anthropic Claude", "muse": "Meta Muse Code", "gemini": "Google Gemini CLI", "antigravity": "Google Antigravity", "opencode": "OpenCode"}
DEFAULT_CONTINUE_PROMPT = "Continue, and ping subagents if needed."
LOG_PRIVACY_LEVELS = ("minimal", "standard", "full")
PROVIDERS = tuple(PROVIDER_LABELS)
PROVIDER_SHORT_NAMES = {"codex": "Codex", "claude": "Claude", "muse": "Muse", "gemini": "Gemini", "antigravity": "Antigravity", "opencode": "OpenCode"}
TERMINAL_PROVIDERS = ()


def config_dir() -> Path:
    explicit = environment_value("CONFIG_DIR")
    root = Path(explicit).expanduser() if explicit else Path.home() / ".recharge-ai-task"
    ensure_private_dir(root)
    if not explicit:
        import_settings(root)
    return root


def config_path() -> Path:
    return config_dir() / "config.json"


_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCKS: dict[Path, threading.RLock] = {}
_THREAD_LOCKS = threading.local()


def _process_lock(lock_file: Path) -> threading.RLock:
    with _PROCESS_LOCKS_GUARD:
        lock = _PROCESS_LOCKS.get(lock_file)
        if lock is None:
            lock = threading.RLock()
            _PROCESS_LOCKS[lock_file] = lock
        return lock


def _acquire_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EDEADLK):
                    raise
                time.sleep(0.01)
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX)


def _release_file_lock(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def config_lock(root: Path | None = None) -> Iterator[None]:
    """Serialize config read-modify-write operations across threads and processes."""
    lock_dir = ensure_private_dir(Path(root) if root is not None else config_dir())
    lock_file = (lock_dir / ".config.lock").resolve(strict=False)
    thread_lock = _process_lock(lock_file)
    held: dict[Path, tuple[int, int]] | None = getattr(_THREAD_LOCKS, "held", None)
    if held is None:
        held = {}
        _THREAD_LOCKS.held = held

    thread_lock.acquire()
    entry = held.get(lock_file)
    if entry is not None:
        fd, depth = entry
        held[lock_file] = (fd, depth + 1)
        try:
            yield
        finally:
            held[lock_file] = (fd, depth)
            thread_lock.release()
        return

    fd: int | None = None
    locked = False
    try:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_file, flags, 0o600)
        ensure_private_file(lock_file)
        _acquire_file_lock(fd)
        locked = True
        held[lock_file] = (fd, 1)
        yield
    finally:
        held.pop(lock_file, None)
        try:
            if locked and fd is not None:
                _release_file_lock(fd)
        finally:
            if fd is not None:
                os.close(fd)
            thread_lock.release()


def normalize_log_privacy_level(value: object, *, strict: bool = False) -> str:
    """Normalize a log privacy level to ``minimal``, ``standard``, or ``full``."""
    if isinstance(value, str):
        candidate = value.strip().lower()
        if candidate in LOG_PRIVACY_LEVELS:
            return candidate
    if strict:
        raise ValueError(
            f"Invalid log_privacy_level: {value!r} (expected one of {', '.join(LOG_PRIVACY_LEVELS)})"
        )
    return "standard"


def normalize_max_concurrent_deliveries(value: object) -> int:
    """Clamp bounded headless/IPC delivery concurrency to ``1..4``."""
    if isinstance(value, bool):
        return 2
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 2
    return max(1, min(4, parsed))


def normalize_paused_providers(value: object, *, strict: bool = False) -> list[str]:
    """Normalize a list of paused provider IDs to known, deduplicated providers."""
    if value is None:
        return []
    if not isinstance(value, (list, tuple, set, frozenset)):
        if strict:
            raise ValueError("paused_providers must be a sequence of provider names")
        return []
    normalized: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, str):
            if strict:
                raise ValueError(f"Invalid provider in paused_providers: {entry!r}")
            continue
        provider = entry.strip().lower()
        if provider not in PROVIDERS:
            if strict:
                raise ValueError(
                    f"Unknown provider in paused_providers: {entry!r} (expected one of {', '.join(PROVIDERS)})"
                )
            continue
        if provider not in seen:
            seen.add(provider)
            normalized.append(provider)
    return normalized


@dataclass
class AppConfig:
    mode: Mode = "cli"
    goal_mode: bool = True
    grace_seconds: int = 60
    continue_prompt: str = DEFAULT_CONTINUE_PROMPT
    monitoring_enabled: bool = False
    launch_codex_desktop: bool = True
    continue_prompt_version: int = 1
    autostart: bool = False
    codex_path: str | None = None
    codex_args: list[str] | None = None
    desktop_window_titles: list[str] | None = None
    poll_seconds: int = 30
    desktop_targets: list[dict] | None = None
    recipient_keys: list[str] | None = None
    show_technical_columns: bool = False
    table_layout: dict | None = None
    ui_layout: dict | None = None
    color_theme: str = "auto"
    prompt_limit: int | None = None
    goal_limit: int | None = None
    provider: str = "codex"
    claude_path: str | None = None
    claude_args: list[str] | None = None
    muse_path: str | None = None
    muse_args: list[str] | None = None
    gemini_path: str | None = None
    gemini_args: list[str] | None = None
    antigravity_path: str | None = None
    antigravity_args: list[str] | None = None
    opencode_path: str | None = None
    opencode_args: list[str] | None = None
    chat_provider_filter: str = "all"
    log_privacy_level: str = "standard"
    retention_policy: dict | None = None
    max_concurrent_deliveries: int = 2
    budget_policy: dict | None = None
    power_policy: dict | None = None
    global_paused: bool = False
    paused_providers: list[str] = field(default_factory=list)

    @classmethod
    def _from_dict(cls, data: dict) -> AppConfig:
        prompt = str(data.get("continue_prompt", DEFAULT_CONTINUE_PROMPT))
        if prompt == LEGACY_CONTINUE_PROMPT or prompt == "Continue" and not data.get("continue_prompt_version"):
            prompt = DEFAULT_CONTINUE_PROMPT
        return cls(
            mode=data.get("mode", "cli"),
            goal_mode=bool(data.get("goal_mode", True)),
            grace_seconds=int(data.get("grace_seconds", 60)),
            continue_prompt=prompt,
            monitoring_enabled=bool(data.get("monitoring_enabled", False)),
            launch_codex_desktop=bool(data.get("launch_codex_desktop", True)),
            autostart=bool(data.get("autostart", False)),
            codex_path=data.get("codex_path"),
            codex_args=data.get("codex_args"),
            desktop_window_titles=data.get("desktop_window_titles"),
            poll_seconds=int(data.get("poll_seconds", 30)),
            desktop_targets=data.get("desktop_targets"),
            recipient_keys=data.get("recipient_keys") if isinstance(data.get("recipient_keys"), list) else None,
            show_technical_columns=bool(data.get("show_technical_columns", False)),
            table_layout=data.get("table_layout") if isinstance(data.get("table_layout"), dict) else None,
            ui_layout=data.get("ui_layout") if isinstance(data.get("ui_layout"), dict) else None,
            color_theme=data.get("color_theme") if data.get("color_theme") in ("dark", "light", "auto") else "auto",
            prompt_limit=data.get("prompt_limit"),
            goal_limit=data.get("goal_limit"),
            provider=data.get("provider") if data.get("provider") in PROVIDERS else "codex",
            claude_path=data.get("claude_path"),
            claude_args=data.get("claude_args"),
            muse_path=data.get("muse_path"),
            muse_args=data.get("muse_args"),
            gemini_path=data.get("gemini_path"),
            gemini_args=data.get("gemini_args"),
            antigravity_path=data.get("antigravity_path"),
            antigravity_args=data.get("antigravity_args"),
            opencode_path=data.get("opencode_path"),
            opencode_args=data.get("opencode_args"),
            chat_provider_filter=data.get("chat_provider_filter") if data.get("chat_provider_filter") in ("all", *PROVIDERS) else "all",
            log_privacy_level=normalize_log_privacy_level(data.get("log_privacy_level")),
            retention_policy=data.get("retention_policy") if isinstance(data.get("retention_policy"), dict) else None,
            max_concurrent_deliveries=normalize_max_concurrent_deliveries(data.get("max_concurrent_deliveries", 2)),
            budget_policy=data.get("budget_policy") if isinstance(data.get("budget_policy"), dict) else None,
            power_policy=data.get("power_policy") if isinstance(data.get("power_policy"), dict) else None,
            global_paused=bool(data.get("global_paused", False)),
            paused_providers=normalize_paused_providers(data.get("paused_providers")),
        )

    @classmethod
    def load(cls) -> AppConfig:
        path = config_path()
        if not path.exists():
            return cls()
        ensure_private_file(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        return cls._from_dict(data if isinstance(data, dict) else {})

    def export_json(self, path: str | Path) -> Path:
        """Atomically export this configuration to a private JSON file (``0600``)."""
        target = Path(path)
        ensure_private_dir(target.parent)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=target.parent,
                prefix="config-export-",
                suffix=".tmp",
                delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump(asdict(self), stream, ensure_ascii=False, indent=2)
            ensure_private_file(temporary)
            os.replace(temporary, target)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return target

    @classmethod
    def import_json(cls, path: str | Path, *, save: bool = True) -> AppConfig:
        """Load configuration from a JSON export file and optionally persist it."""
        source = Path(path)
        ensure_private_file(source)
        data = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Configuration import file must contain a JSON object")
        config = cls._from_dict(data)
        if save:
            config.save()
        return config

    @classmethod
    def update(cls, mutator: Callable[[AppConfig], None] | None = None, **fields) -> AppConfig:
        """Atomically load, mutate, and save config under ``config_lock``."""
        valid_fields = {field.name for field in dataclass_fields(cls)}
        unknown = sorted(set(fields) - valid_fields)
        if unknown:
            raise TypeError(f"Unknown AppConfig field(s): {', '.join(unknown)}")
        if "log_privacy_level" in fields:
            fields["log_privacy_level"] = normalize_log_privacy_level(fields["log_privacy_level"], strict=True)
        if "max_concurrent_deliveries" in fields:
            fields["max_concurrent_deliveries"] = normalize_max_concurrent_deliveries(
                fields["max_concurrent_deliveries"]
            )
        if "global_paused" in fields:
            fields["global_paused"] = bool(fields["global_paused"])
        if "paused_providers" in fields:
            fields["paused_providers"] = normalize_paused_providers(fields["paused_providers"], strict=True)
        path = config_path()
        with config_lock(path.parent):
            config = cls.load()
            for name, value in fields.items():
                setattr(config, name, value)
            if mutator is not None:
                mutator(config)
            config.log_privacy_level = normalize_log_privacy_level(config.log_privacy_level, strict=True)
            config.max_concurrent_deliveries = normalize_max_concurrent_deliveries(
                config.max_concurrent_deliveries
            )
            config.global_paused = bool(config.global_paused)
            config.paused_providers = normalize_paused_providers(config.paused_providers, strict=True)
            config.save()
            return config

    def save(self) -> None:
        path = config_path()
        with config_lock(path.parent):
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                                 prefix="config-", suffix=".tmp", delete=False) as stream:
                    temporary = Path(stream.name)
                    json.dump(asdict(self), stream, ensure_ascii=False, indent=2)
                ensure_private_file(temporary)
                os.replace(temporary, path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            try:
                from .storage.revisions import bump_revision

                bump_revision("config", root=path.parent)
            except Exception:
                pass

    def is_provider_paused(self, provider: str) -> bool:
        """Return True when automatic deliveries are paused globally or for ``provider``."""
        normalized = str(provider or "").strip().lower()
        return bool(self.global_paused or normalized in self.paused_providers)

    @classmethod
    def set_global_paused(cls, paused: bool) -> AppConfig:
        """Atomically persist the global pause flag."""
        return cls.update(global_paused=bool(paused))

    @classmethod
    def set_provider_paused(cls, provider: str, paused: bool) -> AppConfig:
        """Atomically pause or resume automatic deliveries for one provider."""
        normalized = str(provider or "").strip().lower()
        if normalized not in PROVIDERS:
            raise ValueError(f"Unknown provider: {provider!r} (expected one of {', '.join(PROVIDERS)})")

        def _mutate(cfg: AppConfig) -> None:
            current = set(cfg.paused_providers)
            if paused:
                current.add(normalized)
            else:
                current.discard(normalized)
            cfg.paused_providers = [p for p in PROVIDERS if p in current]

        return cls.update(_mutate)

    def effective_retention_policy(self):
        from .storage.retention import RetentionPolicy
        return RetentionPolicy.from_dict(self.retention_policy)

    def effective_budget_policy(self):
        from .scheduler.budgets import BudgetPolicy
        return BudgetPolicy.from_dict(self.budget_policy)

    def effective_power_policy(self):
        from .power import PowerPolicy
        return PowerPolicy.from_dict(self.power_policy)

    def window_titles(self) -> tuple[str, ...]:
        if self.desktop_window_titles:
            return tuple(self.desktop_window_titles)
        return DEFAULT_WINDOW_TITLES

    def all_targets(self):
        from .targets import Target
        from .delivery_policy import clear_consumed_custom_prompts
        targets = [Target.from_dict(value) for value in self.desktop_targets or []]
        if any(t.new_chat is not None for t in targets):
            from .queued_chats import hydrate_many
            targets = hydrate_many(targets)
        targets = clear_consumed_custom_prompts(targets)
        result = []
        for target in targets:
            prompt, goal = target.signal_actions(self.goal_mode)
            result.append(target.with_policy(replace(target.policy, send_prompt=prompt, send_goal=goal)))
        return result

    def targets(self, provider=None):
        return [t for t in self.all_targets() if (provider is None or t.provider == provider) and any(t.signal_actions())]

    def monitored_targets(self, provider=None):
        """Targets needing monitoring: active recovery actions or pending follow-ups."""
        from .followup_queue import pending_target_keys
        followup_keys = pending_target_keys()
        result = []
        seen = set()
        for target in self.chosen_targets():
            if provider is not None and target.provider != provider:
                continue
            if any(target.signal_actions()) or target.key in followup_keys:
                if target.key not in seen:
                    seen.add(target.key)
                    result.append(target)
        return result

    def recipients(self):
        """Compatibility alias for older callers and saved tray integrations."""
        return self.chosen_targets()

    def chosen_targets(self):
        """Saved panel membership, independent of the enabled delivery actions.

        Older settings contain disabled preferences for removed targets, so
        only enabled targets are migrated into the panel on the first save.
        """
        if self.recipient_keys is None:
            return self.targets()
        keys = set(self.recipient_keys)
        return [t for t in self.all_targets() if t.key in keys or any(t.signal_actions())]
