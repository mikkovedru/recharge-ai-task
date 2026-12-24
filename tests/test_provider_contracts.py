"""Shared capability-driven contract test suite across all registered providers."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
import sqlite3
import threading
import time

import pytest

from recharge_ai_task import config, followup_store, targets
from recharge_ai_task.domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProviderUnavailable,
    classify_execution_error,
)
from recharge_ai_task.domain.outcomes import (
    DeliveryOutcome,
    derive_delivery_outcome,
    outcome_to_flags,
)
from recharge_ai_task.followup_ui_helpers import followup_cancellation_info
from recharge_ai_task.parser import LimitWatcher
from recharge_ai_task.provider_registry import (
    PROVIDER_REGISTRY,
    PermissionControlContract,
    ProviderAdapter,
    ProviderCapabilities,
    assert_safe_provider_command,
    get_provider_adapter,
)
from recharge_ai_task.scheduler.concurrency import (
    DELIVERY_CHANNELS,
    ConcurrencyPolicy,
    DeliveryCoordinator,
    delivery_channel_for,
)
from recharge_ai_task.scheduler.execution_gate import (
    BlockReason,
    ExecutionContext,
    evaluate_execution_gate,
)
from recharge_ai_task.scheduler.lifecycle import (
    TaskLifecycleState,
    outcome_to_lifecycle_state,
)
from recharge_ai_task.storage.database import recharge_db_path
from recharge_ai_task.storage.idempotency import IdempotencyStore, make_operation_key
from recharge_ai_task.target_delivery import DeliveryResult
from recharge_ai_task.targets import Target

ALL_PROVIDERS = tuple(PROVIDER_REGISTRY.keys())
VALID_DELIVERY_MODES = frozenset({"window", "desktop_ipc", "headless", "queued_new_chat", "unsupported"})


def _primary_target_kind(provider: str) -> str:
    adapter = get_provider_adapter(provider)
    return "thread" if adapter.build_delivery_mode("thread") != "unsupported" else "session"


def _profile_dir_for_provider(provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    profile = tmp_path / f"profile-{provider}"
    profile.mkdir(parents=True, exist_ok=True)
    if provider == "codex":
        monkeypatch.setenv("CODEX_HOME", str(profile))
    elif provider == "claude":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(profile))
    elif provider == "muse":
        xdg = tmp_path / "xdg-muse"
        xdg.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg))
        profile = xdg / "muse"
        profile.mkdir(parents=True, exist_ok=True)
    elif provider == "gemini":
        gem_root = tmp_path / "gemini-home"
        gem_root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("GEMINI_CLI_HOME", str(gem_root))
        profile = gem_root / ".gemini"
        profile.mkdir(parents=True, exist_ok=True)
    elif provider == "antigravity":
        monkeypatch.setenv("ANTIGRAVITY_CLI_HOME", str(profile))
    elif provider == "opencode":
        monkeypatch.setenv("OPENCODE_DATA_HOME", str(profile))
    return profile


def _sample_target(provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, session_id: str = "sess-1") -> Target:
    profile = _profile_dir_for_provider(provider, tmp_path, monkeypatch)
    cwd = tmp_path / "project"
    cwd.mkdir(parents=True, exist_ok=True)
    kind = _primary_target_kind(provider)
    return Target(
        kind=kind,
        id=session_id,
        title=f"{provider} chat",
        cwd=str(cwd),
        provider=provider,
        instance=str(profile),
        task_status="Idle",
    )


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_adapter_and_registry_conformance(provider: str):
    assert tuple(PROVIDER_REGISTRY.keys()) == config.PROVIDERS
    adapter = get_provider_adapter(provider)
    assert isinstance(adapter, ProviderAdapter)
    assert adapter.name == provider
    assert adapter.display_name
    assert isinstance(adapter.capabilities, ProviderCapabilities)
    assert adapter.capabilities.notes
    assert isinstance(adapter.permission_contract, PermissionControlContract)

    caps = adapter.capabilities
    for kind in ("window", "thread", "session", "new_chat", "unknown"):
        mode = adapter.build_delivery_mode(kind)
        assert mode in VALID_DELIVERY_MODES
        if kind == "window":
            assert (mode == "window") is caps.desktop_delivery
        elif kind == "new_chat":
            assert mode == "queued_new_chat"
        elif kind == "session":
            if caps.headless_delivery:
                assert mode == "headless"
            elif caps.desktop_delivery:
                assert mode == "desktop_ipc"
            else:
                assert mode == "unsupported"
        elif kind == "unknown":
            assert mode == "unsupported"


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_unavailability_handling_contract(provider: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    adapter = get_provider_adapter(provider)
    missing = tmp_path / f"missing-{provider}-cli"
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "empty-home"))
    assert adapter.discover_executable(str(missing)) is None
    assert adapter.discover_executable("") is None

    exc = ProviderUnavailable(f"{provider} unavailable")
    assert exc.retryable is True
    assert classify_execution_error(exc) is DeliveryOutcome.TEMPORARILY_WITHHELD


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_invalid_session_profile_and_cwd_rejection_contract(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    target = _sample_target(provider, tmp_path, monkeypatch)
    empty_id = replace(target, id="")
    decision = evaluate_execution_gate(ExecutionContext(target=empty_id, manual=True))
    assert not decision.allowed
    assert BlockReason.UNVERIFIED_TARGET in decision.reasons

    routed_err = replace(target, routing_error="ambiguous route")
    decision = evaluate_execution_gate(ExecutionContext(target=routed_err, manual=True))
    assert not decision.allowed
    assert BlockReason.UNVERIFIED_TARGET in decision.reasons

    other_cwd = tmp_path / "other-project"
    other_cwd.mkdir()
    cwd_decision = evaluate_execution_gate(
        ExecutionContext(target=target, expected_cwd=str(other_cwd), manual=True)
    )
    assert not cwd_decision.allowed
    assert BlockReason.CHANGED_PROJECT_PATH in cwd_decision.reasons

    wrong_profile = tmp_path / "wrong-profile"
    wrong_profile.mkdir()
    caps = get_provider_adapter(provider).capabilities
    if caps.multiple_profiles:
        mismatch = evaluate_execution_gate(
            ExecutionContext(target=target, current_profile=str(wrong_profile), manual=True)
        )
        assert not mismatch.allowed
        assert BlockReason.PROFILE_MISMATCH in mismatch.reasons
        match = evaluate_execution_gate(
            ExecutionContext(target=target, current_profile=target.instance, manual=True)
        )
        assert match.allowed
    else:
        wrong_target = replace(target, instance=str(wrong_profile))
        mismatch = evaluate_execution_gate(
            ExecutionContext(target=wrong_target, current_profile=str(wrong_profile), manual=True)
        )
        assert not mismatch.allowed
        assert BlockReason.PROFILE_MISMATCH in mismatch.reasons
        match = evaluate_execution_gate(
            ExecutionContext(target=target, current_profile=target.instance, manual=True)
        )
        assert match.allowed


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_delivery_outcomes_lifecycle_and_idempotency_contract(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    target = _sample_target(provider, tmp_path, monkeypatch)
    expected_states = {
        DeliveryOutcome.ACCEPTED: TaskLifecycleState.ACCEPTED,
        DeliveryOutcome.PERMANENTLY_REJECTED: TaskLifecycleState.REJECTED,
        DeliveryOutcome.TEMPORARILY_WITHHELD: TaskLifecycleState.WAITING_FOR_CONDITIONS,
        DeliveryOutcome.UNCERTAIN: TaskLifecycleState.UNCERTAIN,
    }
    for outcome, expected_state in expected_states.items():
        result = DeliveryResult(target=target, outcome=outcome)
        flags = outcome_to_flags(outcome)
        assert result.outcome is outcome
        assert result.success is flags["success"]
        assert result.retryable is flags["retryable"]
        assert result.skipped is flags["skipped"]
        assert result.uncertain is flags["uncertain"]
        assert derive_delivery_outcome(**flags) is outcome
        assert outcome_to_lifecycle_state(outcome) is expected_state

    store = IdempotencyStore(recharge_db_path())
    op_key = make_operation_key(
        provider=provider,
        profile=target.instance,
        session_key=target.key,
        recovery_cycle="cycle-1",
        action="prompt",
        operation_uuid=f"op-{provider}-1",
    )
    store.reserve(op_key)
    store.mark_dispatched(op_key.idempotency_key)
    store.mark_outcome(op_key.idempotency_key, DeliveryOutcome.UNCERTAIN, detail="timeout")

    retry_key = make_operation_key(
        provider=provider,
        profile=target.instance,
        session_key=target.key,
        recovery_cycle="cycle-2",
        action="prompt",
        operation_uuid=f"op-{provider}-2",
    )
    with pytest.raises(DeliveryUncertain):
        store.reserve(retry_key)


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_pause_and_terminal_wrapper_contract(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    target = _sample_target(provider, tmp_path, monkeypatch)
    global_decision = evaluate_execution_gate(ExecutionContext(target=target, global_paused=True))
    assert not global_decision.allowed
    assert BlockReason.GLOBAL_PAUSED in global_decision.reasons
    assert evaluate_execution_gate(ExecutionContext(target=target, global_paused=True, manual=True)).allowed

    provider_decision = evaluate_execution_gate(
        ExecutionContext(target=target, paused_providers=frozenset({provider}))
    )
    assert not provider_decision.allowed
    assert BlockReason.PROVIDER_PAUSED in provider_decision.reasons
    assert evaluate_execution_gate(
        ExecutionContext(target=target, paused_providers=frozenset({provider}), manual=True)
    ).allowed

    if get_provider_adapter(provider).capabilities.terminal_wrapper:
        watcher = LimitWatcher(provider=provider)
        assert watcher.last_event is None
        watcher.feed("Rate limit reached. Try again in 30 minutes.\n")


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_concurrency_locking_contract(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    target = _sample_target(provider, tmp_path, monkeypatch)
    channel = delivery_channel_for(target)
    assert channel in DELIVERY_CHANNELS

    coordinator = DeliveryCoordinator(ConcurrencyPolicy.from_max_concurrent(4))
    in_flight = 0
    max_in_flight = 0
    lock = threading.Lock()

    def run_once(_item: Target) -> str:
        nonlocal in_flight, max_in_flight
        with lock:
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
        try:
            time.sleep(0.03)
            return "ok"
        finally:
            with lock:
                in_flight -= 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _with_lock(coordinator, target, run_once), range(2)))
    assert results == ["ok", "ok"]
    assert max_in_flight == 1
    assert coordinator.active_session_lock_count == 0

    if get_provider_adapter(provider).capabilities.desktop_delivery:
        win_a = Target("window", "w1", "Window 1", provider=provider)
        win_b = Target("window", "w2", "Window 2", provider=provider)
        assert delivery_channel_for(win_a) == "desktop_automation"
        assert delivery_channel_for(win_b) == "desktop_automation"
        win_active = 0
        win_max = 0

        def run_win(item: Target) -> str:
            nonlocal win_active, win_max
            with coordinator.acquire(item):
                with lock:
                    win_active += 1
                    win_max = max(win_max, win_active)
                try:
                    time.sleep(0.03)
                    return item.id
                finally:
                    with lock:
                        win_active -= 1

        with ThreadPoolExecutor(max_workers=2) as pool:
            win_results = list(pool.map(run_win, [win_a, win_b]))
        assert set(win_results) == {"w1", "w2"}
        assert win_max == 1


def _with_lock(coordinator: DeliveryCoordinator, target: Target, fn):
    with coordinator.acquire(target):
        return fn(target)


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_corrupted_store_degrades_gracefully(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    profile = _profile_dir_for_provider(provider, tmp_path, monkeypatch)
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path / "home"))
    monkeypatch.setattr(targets, "discover_windows", lambda *_a, **_kw: [])
    if provider == "codex":
        monkeypatch.setattr(targets, "discover_homes", lambda *_a, **_kw: {profile})
        (profile / "state_5.sqlite").write_bytes(b"not a sqlite database")
        (profile / ".codex-global-state.json").write_text("{corrupt", encoding="utf-8")
    elif provider == "claude":
        bad = profile / "projects" / "-proj" / "broken.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{corrupt\n", encoding="utf-8")
    elif provider == "muse":
        bad = profile / "sessions" / "2026" / "11" / "07" / "broken" / "session.jsonl"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{corrupt\n", encoding="utf-8")
    elif provider == "gemini":
        bad = profile / "tmp" / "proj" / "chats" / "broken.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_text("{corrupt", encoding="utf-8")
    elif provider == "antigravity":
        db_path = profile / "conversation_summaries.db"
        db_path.write_bytes(b"not a sqlite database")
    elif provider == "opencode":
        (profile / "opencode.db").write_bytes(b"not a sqlite database")

    inventory = targets.discover_targets(provider)
    assert isinstance(inventory.targets, list)
    assert isinstance(inventory.warnings, list)
    if provider in {"codex", "antigravity", "opencode"}:
        assert inventory.warnings, f"Expected warning for corrupt SQLite store in {provider}"
    assert not recharge_db_path().exists()

    if provider == "antigravity":
        db_path = profile / "conversation_summaries.db"
        db_path.unlink()
        with sqlite3.connect(db_path) as db:
            db.execute("CREATE TABLE unexpected_schema(id TEXT)")
        schema_inv = targets.discover_targets(provider)
        assert schema_inv.targets == []


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_followup_queue_deletion_and_stop_tracking_safety_contract(
    provider: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    adapter = get_provider_adapter(provider)
    target = _sample_target(provider, tmp_path, monkeypatch)
    cap = followup_store.provider_queue_capability(target)
    assert cap.supported is True
    assert cap.native_messages is adapter.capabilities.native_queue
    assert cap.supports_goal is adapter.capabilities.native_goals

    queued = followup_store.add_followup(target, text="queued step")
    assert followup_store.delete_followup(queued.id) is True
    assert followup_store.get_followup(queued.id) is None

    in_flight = followup_store.add_followup(target, text="dispatching step")
    claimed = followup_store.claim_item(in_flight.id)
    assert claimed is not None and claimed.status == "dispatching"
    with pytest.raises(RuntimeError, match="currently being sent"):
        followup_store.delete_followup(in_flight.id)
    followup_store.finish_item(in_flight.id, status="failed", detail="done")

    for status in ("native_queued", "uncertain"):
        item = followup_store.add_followup(target, text=f"{status} step")
        updated = followup_store.finish_item(item.id, status=status, detail="pending remote")
        if status == "native_queued":
            info = followup_cancellation_info(updated)
            assert info.remote_cancel_supported is adapter.capabilities.native_queue_cancellation
        assert followup_store.delete_followup(updated.id) is False
        assert followup_store.get_followup(updated.id) is not None
        assert followup_store.delete_followup(updated.id, allow_stop_tracking=True) is True
        assert followup_store.get_followup(updated.id) is None


@pytest.mark.parametrize("provider", ALL_PROVIDERS)
def test_permission_control_contract(provider: str):
    adapter = get_provider_adapter(provider)
    assert adapter.permission_contract.reject_interactive_permission_prompts is True

    for forbidden_argv in (
        [provider, "--dangerously-skip-permissions"],
        [provider, "--yolo"],
        [provider, "--permission-mode=bypassPermissions"],
        [provider, "--permission-mode", "bypassPermissions"],
        [provider, "--dangerously-bypass-approvals-and-sandbox"],
    ):
        with pytest.raises(DefinitiveRejection):
            assert_safe_provider_command(provider, forbidden_argv)

    assert_safe_provider_command(
        provider,
        [provider, "--", "explain", "--dangerously-skip-permissions", "--yolo", "bypassPermissions"],
    )
    assert_safe_provider_command(
        provider,
        [provider, "-p", "do not pass --dangerously-skip-permissions or --yolo or --permission-mode=bypassPermissions"],
    )
