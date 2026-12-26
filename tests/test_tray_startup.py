"""Tray startup errors must identify the actual failing dependency or backend."""


from recharge_ai_task import tray_backend


def test_missing_source_tray_dependency_has_install_hint(monkeypatch):
    monkeypatch.delattr(tray_backend.sys, "frozen", raising=False)
    error = ModuleNotFoundError("No module named 'pystray'", name="pystray")
    message = tray_backend.startup_error(error)
    assert "pip install 'recharge-ai-task[tray]'" in message
    assert "ModuleNotFoundError: No module named 'pystray'" in message


def test_gtk_initialization_failure_is_not_reported_as_missing_package(monkeypatch):
    monkeypatch.setattr(tray_backend.sys, "platform", "linux")
    message = tray_backend.startup_error(ImportError("Gtk could not be initialised"))
    assert "Gtk could not be initialised" in message
    assert "active graphical session" in message
    assert "pip install" not in message


def test_frozen_tray_dependency_failure_does_not_suggest_pip(monkeypatch):
    monkeypatch.setattr(tray_backend.sys, "frozen", True, raising=False)
    message = tray_backend.startup_error(ModuleNotFoundError("No module named 'pystray'", name="pystray"))
    assert "bundles its Python dependencies" in message
    assert "Tray app requires:" not in message
    assert "ModuleNotFoundError" in message


def test_wayland_failure_retains_backend_guidance_and_cause(monkeypatch):
    monkeypatch.setattr(tray_backend.sys, "platform", "linux")
    monkeypatch.setenv("XDG_SESSION_TYPE", "wayland")
    message = tray_backend.startup_error(ValueError("Namespace AyatanaAppIndicator3 not available"))
    assert "ValueError: Namespace AyatanaAppIndicator3 not available" in message
    assert "gir1.2-ayatanaappindicator3-0.1" in message
    assert "StatusNotifier/AppIndicator" in message
