from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
import subprocess

import pytest

from recharge_ai_task import desktop_router as router
from recharge_ai_task.targets import Target


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    router._LOCKS.clear()
    router._LAST_OPEN.clear()
    monkeypatch.setattr(router.AppConfig, "load", lambda: SimpleNamespace(launch_codex_desktop=True))


@pytest.fixture
def target(tmp_path):
    return Target("thread", "chat/id", "Chat", instance=str(tmp_path))


def test_ready_does_not_launch(target, monkeypatch):
    monkeypatch.setattr(router, "_probe", lambda *args: True)
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: pytest.fail("launched"))
    assert router.ensure_router(target) == str(Path(target.instance) / "ipc" / "ipc.sock")


def test_launches_correct_profile_and_waits_for_readiness(target, monkeypatch):
    checks = iter([False, False, True])
    monkeypatch.setattr(router, "_probe", lambda *args: next(checks))
    calls = []
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: calls.append((a, k)) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(router.time, "sleep", lambda _: None)
    assert router.ensure_router(target) == str(Path(target.instance) / "ipc" / "ipc.sock")
    assert calls[0][0][0] == ["xdg-open", "codex://threads/chat%2Fid"]
    assert calls[0][1]["env"]["CODEX_HOME"] == target.instance


def test_mismatched_endpoint_never_probes_or_launches(target, monkeypatch):
    monkeypatch.setattr(router, "_probe", lambda *a: pytest.fail("probed"))
    with pytest.raises(ValueError, match="does not match"):
        router.ensure_router(replace(target, endpoint="/other/ipc.sock"))


def test_disabled_does_not_launch(target, monkeypatch):
    monkeypatch.setattr(router, "_probe", lambda *args: False)
    monkeypatch.setattr(router.AppConfig, "load", lambda: SimpleNamespace(launch_codex_desktop=False))
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(RuntimeError, match="disabled"):
        router.ensure_router(target)


@pytest.mark.parametrize("cause", [PermissionError(), TimeoutError(), ValueError("schema")])
def test_non_missing_probe_error_does_not_launch(target, monkeypatch, cause):
    class BadIPC:
        def __init__(self, *a, **k): pass
        def __enter__(self): raise RuntimeError("failed") from cause
        def __exit__(self, *a): pass
    monkeypatch.setattr(router, "DesktopIPC", BadIPC)
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: pytest.fail("launched"))
    with pytest.raises(RuntimeError, match="failed"):
        router.ensure_router(target)


def test_dispatch_failure_and_cooldown(target, monkeypatch):
    monkeypatch.setattr(router, "_probe", lambda *args: False)
    calls = []
    monkeypatch.setattr(router.subprocess, "run", lambda *a, **k: calls.append(1) or SimpleNamespace(returncode=1))
    with pytest.raises(RuntimeError, match="handler"):
        router.ensure_router(target, timeout=.01)
    with pytest.raises(TimeoutError, match="router"):
        router.ensure_router(target, timeout=.01)
    assert len(calls) == 1


def test_missing_and_refused_are_launchable(monkeypatch):
    for cause in (FileNotFoundError(), ConnectionRefusedError()):
        class BadIPC:
            def __init__(self, *a, **k): pass
            def __enter__(self): raise RuntimeError("failed") from cause
            def __exit__(self, *a): pass
        monkeypatch.setattr(router, "DesktopIPC", BadIPC)
        assert router._probe("unused", 1) is False


def test_concurrent_calls_coalesce_start(target, monkeypatch):
    import threading
    ready = threading.Event()
    entered = threading.Event()
    release = threading.Event()
    calls = []
    errors = []
    results = []
    monkeypatch.setattr(router, "_probe", lambda *args: ready.is_set())
    def dispatch(*args, **kwargs):
        calls.append(1)
        entered.set()
        assert release.wait(2)
        ready.set()
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(router.subprocess, "run", dispatch)
    def run():
        try:
            results.append(router.ensure_router(target, timeout=3))
        except Exception as exc:
            errors.append(exc)
    first = threading.Thread(target=run)
    second = threading.Thread(target=run)
    first.start()
    assert entered.wait(2)
    second.start()
    release.set()
    first.join(3)
    second.join(3)
    assert not errors
    assert len(results) == 2
    assert len(calls) == 1
