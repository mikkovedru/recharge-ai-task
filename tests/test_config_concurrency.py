"""Regression tests for cross-thread and cross-process AppConfig locking."""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import threading
import time
from types import ModuleType, SimpleNamespace

import pytest

from recharge_ai_task import configure, queued_chats, tray
from recharge_ai_task.config import AppConfig, config_dir, config_lock, config_path
from recharge_ai_task.new_chat import NewChatRequest
from recharge_ai_task.targets import Target


class _GiNamespaceStub:
    def __getattr__(self, _name: str):
        return object


@contextmanager
def _layout_and_settings_classes(monkeypatch):
    try:
        from recharge_ai_task.table_layout import TableLayout
        from recharge_ai_task.window_layout import WindowLayout
        from recharge_ai_task.settings_ui import SettingsDialog
    except ImportError:
        stub_names = (
            "recharge_ai_task.table_layout",
            "recharge_ai_task.window_layout",
            "recharge_ai_task.settings_ui",
            "recharge_ai_task.provider_ui",
            "recharge_ai_task.theme_ui",
            "recharge_ai_task.branding",
            "recharge_ai_task.status_display",
        )
        previous_modules = {name: sys.modules.get(name) for name in stub_names}
        gi_mod = ModuleType("gi")
        gi_mod.require_version = lambda *_args, **_kwargs: None
        repo_mod = ModuleType("gi.repository")
        for attr in ("GLib", "Gtk", "Gdk", "Pango", "GObject", "GdkPixbuf", "Gio"):
            setattr(repo_mod, attr, _GiNamespaceStub())
        repo_mod.GObject = SimpleNamespace(SignalFlags=SimpleNamespace(RUN_FIRST=1))
        monkeypatch.setitem(sys.modules, "gi", gi_mod)
        monkeypatch.setitem(sys.modules, "gi.repository", repo_mod)
        for name in stub_names:
            sys.modules.pop(name, None)
        try:
            from recharge_ai_task.table_layout import TableLayout
            from recharge_ai_task.window_layout import WindowLayout
            from recharge_ai_task.settings_ui import SettingsDialog
            yield WindowLayout, TableLayout, SettingsDialog
        finally:
            for name, previous in previous_modules.items():
                if previous is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = previous
    else:
        yield WindowLayout, TableLayout, SettingsDialog


def test_app_config_update_preserves_independent_field_writes():
    AppConfig(autostart=False, poll_seconds=30, grace_seconds=60).save()

    updated_autostart = AppConfig.update(autostart=True)
    updated_poll = AppConfig.update(poll_seconds=12)

    assert updated_autostart.autostart is True
    assert updated_poll.autostart is True
    assert updated_poll.poll_seconds == 12

    loaded = AppConfig.load()
    assert loaded.autostart is True
    assert loaded.poll_seconds == 12
    assert loaded.grace_seconds == 60


def test_config_lock_reentrancy_privacy_and_field_validation():
    AppConfig(poll_seconds=45).save()
    lock_file = config_dir() / ".config.lock"

    if os.name == "posix":
        lock_file.write_bytes(b"")
        os.chmod(lock_file, 0o644)

    with config_lock():
        with config_lock():
            updated = AppConfig.update(grace_seconds=90)
            assert updated.grace_seconds == 90

    if os.name == "posix":
        assert stat.S_IMODE(os.lstat(lock_file).st_mode) == 0o600

    with pytest.raises(TypeError, match="Unknown AppConfig field"):
        AppConfig.update(nonexistent_setting=True)

    loaded = AppConfig.load()
    assert loaded.poll_seconds == 45
    assert loaded.grace_seconds == 90


def test_app_config_update_multithreaded_concurrent_writes():
    AppConfig(ui_layout={}).save()

    workers = (
        ("autostart", True),
        ("poll_seconds", 11),
        ("grace_seconds", 77),
        ("color_theme", "dark"),
        ("prompt_limit", 5),
        ("goal_limit", 3),
        ("chat_provider_filter", "claude"),
        ("show_technical_columns", True),
    )
    rounds = 20
    barrier = threading.Barrier(len(workers))
    errors: list[BaseException] = []

    def run_worker(field_name: str, final_value) -> None:
        try:
            barrier.wait(timeout=10)
            for idx in range(rounds):
                marker = f"{field_name}:{idx}"

                def _mutate(cfg: AppConfig, *, _name=field_name, _val=final_value, _marker=marker) -> None:
                    setattr(cfg, _name, _val)
                    layouts = dict(cfg.ui_layout or {})
                    events = list(layouts.get("events", []))
                    events.append(_marker)
                    layouts["events"] = events
                    layouts[_name] = _marker
                    cfg.ui_layout = layouts

                AppConfig.update(_mutate)
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            errors.append(exc)

    threads = [threading.Thread(target=run_worker, args=item) for item in workers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
        assert not thread.is_alive()

    assert errors == []

    data = json.loads(config_path().read_text(encoding="utf-8"))
    loaded = AppConfig.load()
    for field_name, final_value in workers:
        assert getattr(loaded, field_name) == final_value
        assert data["ui_layout"][field_name] == f"{field_name}:{rounds - 1}"
    assert len(data["ui_layout"]["events"]) == len(workers) * rounds


def test_app_config_update_multiprocess_concurrent_writes(tmp_path):
    cfg_dir = tmp_path / "mp-config"
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    go_file = sync_dir / "go"
    repo_root = Path(__file__).resolve().parents[1]

    env = os.environ.copy()
    env["RECHARGE_AI_TASK_CONFIG_DIR"] = str(cfg_dir)
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(repo_root) if not existing_pythonpath else os.pathsep.join([str(repo_root), existing_pythonpath])

    script = (
        "import json, pathlib, sys, time\n"
        "from recharge_ai_task.config import AppConfig\n"
        "name, field, raw_value, rounds, ready_path, go_path = sys.argv[1:]\n"
        "value = json.loads(raw_value)\n"
        "rounds = int(rounds)\n"
        "pathlib.Path(ready_path).write_text('ready', encoding='utf-8')\n"
        "deadline = time.monotonic() + 15\n"
        "while not pathlib.Path(go_path).exists():\n"
        "    if time.monotonic() > deadline:\n"
        "        raise TimeoutError('Timed out waiting for go signal')\n"
        "    time.sleep(0.005)\n"
        "for idx in range(rounds):\n"
        "    def _mutate(cfg, _idx=idx):\n"
        "        setattr(cfg, field, value)\n"
        "        layouts = dict(cfg.ui_layout or {})\n"
        "        events = list(layouts.get('events', []))\n"
        "        events.append(f'{name}:{_idx}')\n"
        "        layouts['events'] = events\n"
        "        layouts[name] = _idx\n"
        "        cfg.ui_layout = layouts\n"
        "    AppConfig.update(_mutate)\n"
    )

    rounds = 25
    specs = (
        ("p1", "autostart", True),
        ("p2", "poll_seconds", 19),
    )
    ready_files = [sync_dir / f"ready-{name}" for name, _, _ in specs]
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, name, field, json.dumps(value), str(rounds), str(ready), str(go_file)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for (name, field, value), ready in zip(specs, ready_files)
    ]
    try:
        deadline = time.monotonic() + 15
        while not all(path.exists() for path in ready_files):
            if time.monotonic() > deadline:
                raise TimeoutError("Child processes did not reach barrier")
            time.sleep(0.01)
        go_file.write_text("go", encoding="utf-8")

        for proc in procs:
            stdout, stderr = proc.communicate(timeout=30)
            assert proc.returncode == 0, f"Child failed (rc={proc.returncode}): stdout={stdout!r} stderr={stderr!r}"
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

    final_file = cfg_dir / "config.json"
    data = json.loads(final_file.read_text(encoding="utf-8"))
    assert data["autostart"] is True
    assert data["poll_seconds"] == 19
    assert data["ui_layout"]["p1"] == rounds - 1
    assert data["ui_layout"]["p2"] == rounds - 1
    assert len(data["ui_layout"]["events"]) == len(specs) * rounds
    assert {e.split(":")[0] for e in data["ui_layout"]["events"]} == {"p1", "p2"}


def test_layout_and_tray_updates_preserve_unrelated_config_fields(tmp_path, monkeypatch):
    with _layout_and_settings_classes(monkeypatch) as (WindowLayout, TableLayout, SettingsDialog):
        # Initial state loaded by stale actors before concurrent disk edits.
        AppConfig(
            autostart=False,
            monitoring_enabled=False,
            poll_seconds=30,
            grace_seconds=60,
            ui_layout={"existing": {"size": [800, 600]}},
        ).save()
        stale_config = AppConfig.load()

        # Tray updates refresh self.config and keep unrelated edits.
        fake_tray = tray.TrayApp.__new__(tray.TrayApp)
        fake_tray.config = stale_config
        fake_tray._icon = SimpleNamespace(update_menu=lambda: None)
        monkeypatch.setattr(tray, "is_autostart_enabled", lambda: False)
        monkeypatch.setattr(tray, "sync_autostart", lambda _enabled: None)

        AppConfig.update(poll_seconds=15)
        fake_tray._save_monitoring_intent(True)
        assert fake_tray.config.monitoring_enabled is True
        assert fake_tray.config.poll_seconds == 15

        AppConfig.update(grace_seconds=95)
        fake_tray.toggle_autostart()
        assert fake_tray.config.autostart is True
        assert fake_tray.config.monitoring_enabled is True
        assert fake_tray.config.poll_seconds == 15
        assert fake_tray.config.grace_seconds == 95

        # WindowLayout preserves sibling namespaces and unrelated fields.
        fake_window_layout = WindowLayout.__new__(WindowLayout)
        fake_window_layout.timer = None
        fake_window_layout.pending = True
        fake_window_layout.namespace = "main"
        fake_window_layout.initial = {"size": [100, 100]}
        fake_window_layout.snapshot = lambda: {"layout_version": 1, "size": [1024, 768]}
        fake_window_layout.window = SimpleNamespace()
        fake_window_layout._save()

        # TableLayout preserves ui_layout and unrelated fields.
        table_snapshot = {"density": 2, "order": ["title"], "widths": {"title": 320}}
        fake_table_layout = TableLayout.__new__(TableLayout)
        fake_table_layout.timer = None
        fake_table_layout.dirty = True
        fake_table_layout.snapshot = lambda: table_snapshot
        fake_table_layout.message = lambda *_args, **_kwargs: None
        fake_table_layout._save()

        # Queued new-chat insertion preserves layout, tray, and timing fields.
        project_dir = tmp_path / "project"
        project_dir.mkdir()
        queued_chats.queue_chat(NewChatRequest(provider="opencode", cwd=str(project_dir), message="Hello"))

        # SettingsDialog preserves targets, monitoring, and layout fields modified concurrently.
        import recharge_ai_task.settings_ui as settings_ui_mod
        monkeypatch.setattr(settings_ui_mod, "is_autostart_enabled", lambda: True)
        monkeypatch.setattr(settings_ui_mod, "set_autostart", lambda _enabled: None)
        text_entry = lambda value="": SimpleNamespace(get_text=lambda: value)
        fake_settings = SettingsDialog.__new__(SettingsDialog)
        fake_settings.mode = SimpleNamespace(get_active_id=lambda: "desktop")
        fake_settings.path = text_entry("")
        fake_settings.args = text_entry("")
        fake_settings.provider = SimpleNamespace(get_active_id=lambda: "codex")
        fake_settings.claude_path = text_entry("")
        fake_settings.claude_args = text_entry("")
        fake_settings.muse_path = text_entry("")
        fake_settings.muse_args = text_entry("")
        fake_settings.google_fields = {"gemini": (text_entry(""), text_entry("")), "antigravity": (text_entry(""), text_entry(""))}
        fake_settings.opencode_path = text_entry("")
        fake_settings.opencode_args = text_entry("")
        fake_settings.grace = SimpleNamespace(get_value_as_int=lambda: 95)
        fake_settings.poll = SimpleNamespace(get_value_as_int=lambda: 22)
        fake_settings.autostart = SimpleNamespace(get_active=lambda: True, set_active=lambda _v: None)
        fake_settings.launch_desktop = SimpleNamespace(get_active=lambda: True)
        fake_settings.theme = SimpleNamespace(get_active_id=lambda: "dark")
        fake_settings.save_settings()

        # configure.run_configure(non_interactive=...) preserves unrelated fields.
        configure.run_configure(non_interactive={"color_theme": "light"})

        loaded = AppConfig.load()
        assert loaded.monitoring_enabled is True
        assert loaded.autostart is True
        assert loaded.poll_seconds == 22
        assert loaded.grace_seconds == 95
        assert loaded.color_theme == "light"
        assert loaded.ui_layout == {
            "existing": {"size": [800, 600]},
            "main": {"layout_version": 1, "size": [1024, 768]},
        }
        assert loaded.table_layout == table_snapshot
        assert len(loaded.desktop_targets or []) == 1
        assert loaded.recipient_keys == [Target.from_dict(loaded.desktop_targets[0]).key]
