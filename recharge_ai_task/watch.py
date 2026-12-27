"""Independent provider quota watches and selected-chat recovery."""

from __future__ import annotations

import hashlib
import logging
import math
import sqlite3
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field, replace
from typing import Callable

from .config import DEFAULT_CONTINUE_PROMPT, AppConfig, TERMINAL_PROVIDERS
from .power import (
    ClockDriftMonitor,
    NetworkMonitor,
    PowerPolicy,
    SuspendInhibitor,
    evaluate_power_policy,
    read_power_status,
)
from .scheduler.budgets import (
    BudgetPolicy,
    evaluate_budget,
    quota_remaining_percent,
    record_budget_event,
    sort_targets_by_priority,
)
from .scheduler.concurrency import ConcurrencyPolicy, DeliveryCoordinator
from .desktop_input import DEFAULT_WINDOW_TITLES
from .domain.errors import DeliveryUncertain, RechargeError, UnsupportedCapability, classify_execution_error
from .domain.outcomes import (
    FINAL_DELIVERY_OUTCOMES,
    RETRYABLE_DELIVERY_OUTCOMES,
    DeliveryOutcome,
)
from .domain.statuses import TaskStatus, parse_task_status
from .provider_registry import provider_capabilities
from .targets import Target, codex_home
from .activity import target_label
from .target_delivery import DeliveryResult, deliver_targets, recover_target, send_signals
from .goal_control import quota_stopped_targets
from .i18n import t
from .quota import (
    active_quota_windows,
    codex_target_profile,
    discover_codex,
    exhausted_windows,
    fetch_quota,
    next_recovery_reset_at,
    normalize_profile_path,
    quota_blocked,
    quota_to_snapshot,
)
from .pty_backend import StopEvent

_log = logging.getLogger("recharge-ai-task.watch")

GOAL_CONTINUATION_DELAYS = (5, 10, 20, 30, 30)
GOAL_CONTINUATION_WINDOW = 120


def _goal_continuation_record(profile, fingerprint, started_at):
    """Create persisted due-time state after Message acceptance and Goal rejection."""
    return {
        "state": "pending",
        "profile": str(profile or ""),
        "fingerprint": dict(fingerprint),
        "started_at": float(started_at),
        "deadline": float(started_at) + GOAL_CONTINUATION_WINDOW,
        "next_at": float(started_at) + GOAL_CONTINUATION_DELAYS[0],
        "attempts": 0,
    }


def _goal_continuation_delay(attempts):
    if not isinstance(attempts, int) or attempts < 0 or attempts >= len(GOAL_CONTINUATION_DELAYS):
        return None
    return GOAL_CONTINUATION_DELAYS[attempts]


def _next_goal_continuation_at(records):
    due = [
        value.get("next_at") for value in records.values()
        if isinstance(value, dict) and value.get("state", "pending") == "pending"
        and isinstance(value.get("next_at"), (int, float))
        and math.isfinite(float(value["next_at"]))
    ]
    return min(due) if due else None


def _retain_pending_goal_continuations(state):
    # Terminal records suppress repeat delivery only within the current quota cycle.
    state.goal_continuations = {
        key: record for key, record in state.goal_continuations.items()
        if isinstance(record, dict) and record.get("state", "pending") == "pending"
    }


def run_due_goal_continuations(now, state, config, signal_targets, status, checkpoint):
    """Retry only a previously rejected native Goal; never repeat its accepted Message."""
    if not state.goal_continuations or config.provider != "codex":
        return
    from .goal_control import GOAL_IDENTITY_FIELDS, NativeGoals
    from .recovery_rules import goal_allowed
    from .domain.statuses import TaskStatus, parse_task_status

    def finish(key, record, state_name, detail, *, satisfied=False):
        record.update(state=state_name, detail=detail)
        state.goal_continuations[key] = record
        state.delivered.add(key)
        if satisfied:
            state.completed_actions[key] = sorted(set(state.completed_actions.get(key, ())) | {"goal"})
        if not satisfied and state_name in {"expired", "retry_cap"}:
            status(f"Goal was not verified resumed: {detail}")
        checkpoint()

    live_by_key = {target.key: target for target in signal_targets}
    settings_readable = True
    if config.settings_provider is not None:
        try:
            settings = config.settings_provider()
            live_by_key = {target.key: target for target in settings.monitored_targets(config.provider)}
        except (OSError, ValueError, RuntimeError):
            settings_readable = False

    for key, record in tuple(state.goal_continuations.items()):
        if not isinstance(record, dict):
            state.goal_continuations[key] = {"state": "invalid", "detail": "Goal retry state was invalid"}
            state.delivered.add(key)
            checkpoint()
            continue
        if record.get("state", "pending") != "pending":
            continue
        if not settings_readable:
            deadline, next_at, attempts = record.get("deadline"), record.get("next_at"), record.get("attempts")
            fingerprint = record.get("fingerprint")
            if (not record.get("profile") or not isinstance(fingerprint, dict)
                    or not all(field in fingerprint for field in GOAL_IDENTITY_FIELDS)
                    or not isinstance(deadline, (int, float)) or not isinstance(next_at, (int, float))
                    or not math.isfinite(float(deadline)) or not math.isfinite(float(next_at))
                    or type(attempts) is not int or attempts < 0 or attempts > len(GOAL_CONTINUATION_DELAYS)):
                finish(key, record, "invalid", "Goal retry state was invalid")
            elif now >= deadline:
                finish(key, record, "expired", "Goal retry window expired while settings were unavailable")
            elif now >= next_at:
                attempts += 1
                record["attempts"] = attempts
                delay = _goal_continuation_delay(attempts)
                if delay is None or now + delay >= deadline:
                    finish(key, record, "retry_cap", "Goal retry limit reached while settings were unavailable")
                else:
                    record["next_at"] = now + delay
                    checkpoint()
            continue
        target = live_by_key.get(key)
        if target is None or not target.send_goal or target.provider != "codex" or target.kind != "thread":
            state.goal_continuations.pop(key, None)
            if target is not None:
                state.delivered.add(key)
            checkpoint()
            continue
        profile = str(target.instance or "")
        fingerprint = record.get("fingerprint")
        deadline, next_at, attempts = record.get("deadline"), record.get("next_at"), record.get("attempts")
        if (not profile or profile != record.get("profile") or not isinstance(fingerprint, dict)
                or not all(field in fingerprint for field in GOAL_IDENTITY_FIELDS)
                or not isinstance(deadline, (int, float)) or not isinstance(next_at, (int, float))
                or not math.isfinite(float(deadline)) or not math.isfinite(float(next_at))
                or type(attempts) is not int or attempts < 0 or attempts > len(GOAL_CONTINUATION_DELAYS)):
            finish(key, record, "invalid", "Goal retry state was invalid")
            continue
        if now >= deadline:
            finish(key, record, "expired", "Goal retry window expired")
            checkpoint()
            continue
        if now < next_at:
            continue
        try:
            with NativeGoals(profile) as goals:
                goal = goals.get(target.id)
            if goal is None or any(goal.get(field) != fingerprint.get(field) for field in GOAL_IDENTITY_FIELDS):
                terminal = "replaced"
            else:
                parsed = parse_task_status(goal.get("status"))
                terminal = ("active" if parsed == TaskStatus.ACTIVE else
                            "paused_or_protected" if not goal_allowed(goal.get("status")) else "")
        except Exception:
            # A failed or incomplete read cannot authorize activation or infer absence.
            previous_reads = record.get("read_failures", 0)
            record["read_failures"] = min(1000, previous_reads + 1) if type(previous_reads) is int and previous_reads >= 0 else 1
            attempts += 1
            record["attempts"] = attempts
            delay = _goal_continuation_delay(attempts)
            if delay is None or now + delay >= deadline:
                finish(key, record, "retry_cap", "Goal retry limit reached")
            else:
                record["next_at"] = now + delay
            checkpoint()
            continue
        if terminal == "active":
            finish(key, record, "satisfied", "Matching native Goal is already active", satisfied=True)
            continue
        if terminal:
            finish(key, record, terminal, "Goal changed or entered a protected state")
            continue
        goal_only = target.with_policy(replace(target.policy, send_prompt=False, send_goal=True))
        result = send_signals([goal_only], "",
                              enter_presses=config.enter_presses, key_delay=config.key_delay,
                              expected_goals={key: fingerprint})[0]
        if result.outcome == DeliveryOutcome.ACCEPTED or "goal" in result.completed_actions:
            finish(key, record, "satisfied", result.detail, satisfied=True)
        elif result.outcome == DeliveryOutcome.ALREADY_SATISFIED:
            try:
                with NativeGoals(profile) as goals:
                    current = goals.get(target.id)
                if current is not None and all(current.get(field) == fingerprint.get(field) for field in GOAL_IDENTITY_FIELDS):
                    current_status = parse_task_status(current.get("status"))
                    if current_status == TaskStatus.ACTIVE:
                        finish(key, record, "satisfied", "Matching native Goal is already active", satisfied=True)
                        continue
                    if not goal_allowed(current.get("status")):
                        finish(key, record, "paused_or_protected", "Goal changed or entered a protected state")
                        continue
                else:
                    finish(key, record, "replaced", "Goal changed before scheduled recovery")
                    continue
            except Exception:
                previous_reads = record.get("read_failures", 0)
                record["read_failures"] = min(1000, previous_reads + 1) if type(previous_reads) is int and previous_reads >= 0 else 1
            attempts += 1
            record["attempts"] = attempts
            delay = _goal_continuation_delay(attempts)
            if delay is None or now + delay >= deadline:
                finish(key, record, "retry_cap", "Goal retry limit reached")
            else:
                record["next_at"] = now + delay
        elif result.outcome in (DeliveryOutcome.UNCERTAIN, DeliveryOutcome.PERMANENTLY_REJECTED):
            finish(key, record, result.outcome.value, "Goal recovery stopped without verified activation")
        else:
            attempts += 1
            record["attempts"] = attempts
            delay = _goal_continuation_delay(attempts)
            if delay is None or now + delay >= deadline:
                finish(key, record, "retry_cap", "Goal retry limit reached")
            else:
                record["attempts"] = attempts
                record["next_at"] = now + delay
        checkpoint()
        status(f"{target_label(result.target)} [{result.target.id}]: {result.detail}")



@dataclass
class WatchState:
    """Delivery accounting retained when an active watch applies new settings."""
    startup_checked: bool = False
    delivered: set[str] = field(default_factory=set)
    seen_resets: set[tuple[int, int]] = field(default_factory=set)
    pending: bool = False
    wake_at: float = 0
    progress: dict = field(default_factory=dict)
    waiting_for_quota: bool = False
    recovered_at: float | None = None
    expected_reset_at: float | None = None
    repeated_block: set[tuple[int, int]] = field(default_factory=set)
    repeated_block_count: int = 0
    previous_windows: dict = field(default_factory=dict)
    near_limit_windows: dict = field(default_factory=dict)
    completed_actions: dict = field(default_factory=dict)
    in_flight: tuple | None = None
    provider_states: dict = field(default_factory=dict)
    awaiting_initial_block: bool = False
    noquota_attempts: dict = field(default_factory=dict)
    goal_continuations: dict = field(default_factory=dict)


@dataclass
class WatchConfig:
    codex_path: str | None = None
    continue_prompt: str = DEFAULT_CONTINUE_PROMPT
    goal_mode: bool = False
    grace_seconds: int = 60
    enter_presses: int = 1
    key_delay: float = 0.12
    poll_seconds: int = 30
    desktop_window_titles: tuple[str, ...] = DEFAULT_WINDOW_TITLES
    desktop_targets: tuple[Target, ...] = ()
    state: WatchState | None = None
    checkpoint: object = None
    provider: str = "codex"
    muse_path: str | None = None
    antigravity_path: str | None = None
    settings_provider: Callable[[], AppConfig] | None = None
    profile: str | None = None
    scope_checkpoint: Callable[[WatchConfig, WatchState], None] | None = None
    concurrency_policy: ConcurrencyPolicy | None = None
    budget_policy: BudgetPolicy | None = None
    power_policy: PowerPolicy | None = None


def _codex_worker_profile(target: Target) -> str:
    raw = codex_target_profile(target)
    if raw.strip():
        return normalize_profile_path(raw)
    return normalize_profile_path(codex_home())


def _codex_profile_worker_key(profile: str) -> str:
    from .watch_state import codex_profile_worker_key
    return codex_profile_worker_key(profile)


def _log_status(message: str) -> None:
    sys.stderr.write(message + "\n")
    sys.stderr.flush()
    _log.info(message)


def _advance_recovery_lifecycle(current, outcome_or_state):
    """Validate a recovery task lifecycle transition without altering WatchState schema."""
    from .scheduler.lifecycle import TaskLifecycleState, outcome_to_lifecycle_state, validate_transition

    target = (
        outcome_or_state
        if isinstance(outcome_or_state, TaskLifecycleState)
        else outcome_to_lifecycle_state(outcome_or_state)
    )
    return validate_transition(current, target)


def _run_noquota_watch(config: WatchConfig, stop) -> int:
    """No-shared-quota monitor (OpenCode, Gemini): no quota exists to poll.

    Automatic signals resume only sessions whose last turn ended with a
    quota/rate-limit error, after the grace period. Queued follow-ups
    dispatch when a session is idle. Queued new chats start after the grace
    period. Manual Send now is not gated by any of this.
    """
    def status(message):
        _log_status(f"[{config.provider.title()}] {message}")

    from .followup_queue import pending_target_keys, process_followups
    from .session_catalog import quota_profile_matches, validate_session
    from .storage.retry_records import RetryStore, make_failure_id
    retry_store = RetryStore()
    if config.provider == "gemini":
        from .google_ai import gemini_session_limit_state, limitation
        LIMITATION = limitation("gemini")

        def limit_state(fresh):
            return gemini_session_limit_state(fresh.endpoint)
    else:
        from .opencode import LIMITATION, session_limit_state

        def limit_state(fresh):
            return session_limit_state(fresh.instance, fresh.id)

    followup_keys = pending_target_keys()
    targets = tuple(
        t for t in config.desktop_targets
        if t.provider == config.provider and (any(t.signal_actions(config.goal_mode)) or t.key in followup_keys)
    )
    if not targets:
        status("Choose signal targets first: recharge-ai-task targets --gui")
        return 1
    state = config.state if config.state is not None else WatchState()
    interval = max(1, config.poll_seconds)
    started_at = time.time()
    delivered = state.noquota_attempts
    pending_since = {}

    def live_targets():
        if config.settings_provider is not None:
            try:
                return tuple(config.settings_provider().monitored_targets(config.provider))
            except (OSError, ValueError, RuntimeError) as exc:
                _log.warning("Could not load live targets for %s: %s", config.provider, exc)
                return ()
        return targets

    def observation(live, phase="monitoring", next_check_at=None):
        error = ""
        try:
            from .config import AppConfig
            from .delivery_policy import UsageLedger, Usage, effective_limit
            settings, usage = AppConfig.load(), UsageLedger().snapshot()
            recipients = messages = goals = 0
            for target in live:
                prompt, goal = target.signal_actions(config.goal_mode)
                for action, enabled in (("prompt", prompt), ("goal", goal)):
                    if enabled:
                        limit = effective_limit(target, action, settings)
                        if limit is None or usage.get((target.key, action), Usage()).used < limit:
                            recipients += 1
                            messages += bool(action == "prompt")
                            goals += bool(action == "goal")
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            recipients = messages = goals = 0
            error = f"Cannot read delivery allowances: {exc}"
        return {"phase": phase, "updated_at": time.time(), "checked_at": time.time(),
                "next_check_at": next_check_at, "quota_available": None,
                "recovered_at": None, "recovery_at": None, "expected_reset_at": None,
                "grace_seconds": config.grace_seconds, "pending_cycle": bool(pending_since),
                "pending_recipients": recipients if pending_since else 0,
                "pending_messages": messages if pending_since else 0,
                "pending_goals": goals if pending_since else 0,
                "selected_recipients": recipients, "selected_messages": messages,
                "selected_goals": goals, "count_error": error, "poll_seconds": interval,
                "quota_snapshot": None, "quota_error": LIMITATION}

    active_nq_power = config.power_policy if config.power_policy is not None else PowerPolicy()
    nq_clock = ClockDriftMonitor(
        threshold_seconds=active_nq_power.clock_jump_threshold_seconds,
        wall_clock=lambda: time.time(),
        monotonic_clock=lambda: time.monotonic(),
    )
    nq_network = NetworkMonitor()

    status(t("watch.started"))
    status(f"{config.provider.title()} has no shared quota; resuming only quota/rate-limit-stopped chats after the grace period.")
    try:
      while not stop.is_set():
        live = live_targets()
        live_keys = {target.key for target in live}
        for key in tuple(pending_since):
            if key not in live_keys:
                pending_since.pop(key, None)
        state.progress = observation(live, "delivering" if pending_since else "monitoring", time.time() + interval)
        if config.checkpoint:
            config.checkpoint(state)
        nq_global_paused = False
        nq_paused_providers: frozenset[str] = frozenset()
        if config.settings_provider is not None:
            try:
                _nq_cfg = config.settings_provider()
                nq_global_paused = bool(getattr(_nq_cfg, "global_paused", False))
                nq_paused_providers = frozenset(getattr(_nq_cfg, "paused_providers", ()) or ())
            except (OSError, ValueError, RuntimeError) as exc:
                _log.warning("Could not load live pause settings for %s: %s", config.provider, exc)
        for outcome in process_followups(
            live, provider=config.provider, enter_presses=config.enter_presses,
            key_delay=config.key_delay, stop=stop,
            global_paused=nq_global_paused, paused_providers=nq_paused_providers,
        ):
            status(f"Follow-up ({outcome.item.kind}) [{outcome.status}]: {outcome.detail}")
        now = time.time()
        noquota_max_concurrent: int | None = None
        noquota_budget: BudgetPolicy = config.budget_policy if config.budget_policy is not None else BudgetPolicy()
        loop_power: PowerPolicy = config.power_policy if config.power_policy is not None else PowerPolicy()
        ordered_live = sort_targets_by_priority(live, noquota_budget) if noquota_budget.target_priorities else live
        admitted_nq_total = 0
        admitted_nq_by_project: dict[str, int] = {}
        nq_power_checked = False
        nq_power_blocked = ""
        ready_recoveries: list[tuple[Target, Target, str, object, str]] = []
        for target in ordered_live:
            if stop.is_set():
                break
            if target.new_chat is not None:
                from .queued_chats import execute, hydrate, needs_start, snapshot
                target = hydrate(target)
                if needs_start(target):
                    row = snapshot(target.key)
                    raw_queued_at = row.get("queued_at") if row else None
                    task_queued_at = (
                        float(raw_queued_at)
                        if isinstance(raw_queued_at, (int, float))
                        else started_at
                    )
                    if now - task_queued_at >= config.grace_seconds:
                        try:
                            result = execute(target, config.continue_prompt,
                                             still_enabled=lambda: not stop.is_set(), startup_only=True)
                            status(f"{target_label(result.target)} [{result.target.id}]: {result.detail}")
                        except (RechargeError, OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
                            status(f"{target_label(target)} [{target.id}]: {exc}")
                    continue
                queued = snapshot(target.key)
                if not queued or queued["phase"] != "started":
                    continue
            if not any(target.signal_actions(config.goal_mode)):
                continue
            try:
                fresh = validate_session(target)
            except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                _log.debug("Could not validate %s session %s: %s", config.provider, target.id, exc)
                pending_since.pop(target.key, None)
                continue
            if not quota_profile_matches(fresh):
                continue
            fingerprint = fresh.last_active_at
            failure_id = make_failure_id(
                target.key,
                last_active_at=fingerprint,
                error_signature=f"{config.provider}:quota",
            )
            eligible, retry_reason = retry_store.is_eligible(target.key, failure_id=failure_id, now=now)
            if (target.key in delivered and delivered[target.key] == fingerprint) \
                    or parse_task_status(fresh.task_status) != TaskStatus.ERROR \
                    or limit_state(fresh) != "quota":
                pending_since.pop(target.key, None)
                continue
            message = config.continue_prompt
            refreshed = replace(
                fresh.snapshot,
                identity=replace(fresh.identity, tracking_key=target.tracking_key),
                new_chat=target.new_chat,
            )
            delivery_target = target.with_snapshot(refreshed)
            target_budget = noquota_budget
            target_power = loop_power
            target_global_paused = nq_global_paused
            target_paused_providers = nq_paused_providers
            if config.settings_provider is not None:
                try:
                    saved = config.settings_provider()
                    target_global_paused = bool(getattr(saved, "global_paused", False))
                    target_paused_providers = frozenset(getattr(saved, "paused_providers", ()) or ())
                    raw_limit = getattr(saved, "max_concurrent_deliveries", None)
                    if raw_limit is not None:
                        noquota_max_concurrent = raw_limit
                    if config.budget_policy is None and callable(getattr(saved, "effective_budget_policy", None)):
                        target_budget = saved.effective_budget_policy()
                        noquota_budget = target_budget
                    if config.power_policy is None and callable(getattr(saved, "effective_power_policy", None)):
                        target_power = saved.effective_power_policy()
                        loop_power = target_power
                    latest = next((t for t in saved.targets() if t.key == target.key), None)
                    if latest is None or stop.is_set():
                        continue
                    delivery_target = delivery_target.with_policy(latest.policy)
                    message = saved.continue_prompt
                except (OSError, ValueError, RuntimeError) as exc:
                    _log.warning("Could not load live settings for %s delivery: %s", config.provider, exc)
                    continue
            budget_decision = None
            project_key = str(fresh.project_name or target.project_name or "").strip()
            if not target_budget.is_default:
                attempt_count = 0
                if target_budget.max_retries is not None:
                    existing_rec = retry_store.get(target.key)
                    if existing_rec is not None and existing_rec.failure_id == failure_id:
                        attempt_count = existing_rec.attempt_count
                budget_decision = evaluate_budget(
                    target_budget,
                    target=delivery_target,
                    attempt_count=attempt_count,
                    now=now,
                    pending_daily=admitted_nq_total,
                    pending_weekly=admitted_nq_total,
                    pending_project_daily=admitted_nq_by_project.get(project_key, 0),
                )
            if not target_power.is_default:
                if not nq_power_checked:
                    power_status = read_power_status(
                        network_probe=nq_network.check_online if target_power.require_network else None,
                        check_network=target_power.require_network,
                    )
                    power_ok, power_detail = evaluate_power_policy(target_power, power_status)
                    nq_power_blocked = "" if power_ok else power_detail
                    nq_power_checked = True
            else:
                nq_power_blocked = ""
            from .scheduler.execution_gate import ExecutionContext, evaluate_execution_gate
            gate = evaluate_execution_gate(
                ExecutionContext(
                    target=fresh,
                    action="prompt",
                    expected_cwd=target.cwd,
                    active_retry_backoff=not eligible,
                    retry_detail=retry_reason,
                    budget_decision=budget_decision,
                    power_blocked_detail=nq_power_blocked,
                    global_paused=target_global_paused,
                    paused_providers=target_paused_providers,
                )
            )
            if not gate.allowed:
                pending_since.pop(target.key, None)
                continue
            since = pending_since.setdefault(target.key, now)
            if now - since < config.grace_seconds:
                continue
            admitted_nq_total += 1
            if project_key:
                admitted_nq_by_project[project_key] = admitted_nq_by_project.get(project_key, 0) + 1
            delivered[target.key] = fingerprint
            ready_recoveries.append((target, delivery_target, message, fresh, failure_id))
        if ready_recoveries:
            if config.checkpoint:
                config.checkpoint(state)
            budget_concurrency = noquota_budget.max_concurrency
            if config.concurrency_policy is not None:
                policy = config.concurrency_policy
            elif budget_concurrency is not None:
                policy = ConcurrencyPolicy.from_max_concurrent(budget_concurrency)
            elif noquota_max_concurrent is not None:
                policy = ConcurrencyPolicy.from_max_concurrent(noquota_max_concurrent)
            else:
                policy = ConcurrencyPolicy()
            coordinator = DeliveryCoordinator(policy)
            meta_by_key = {
                delivery_target.key: (orig, delivery_target, msg, fresh, failure_id)
                for orig, delivery_target, msg, fresh, failure_id in ready_recoveries
            }

            def _run_noquota_item(delivery_target: Target):
                from .scheduler.lifecycle import TaskLifecycleState
                _orig, _dt, msg, _fresh, _fid = meta_by_key[delivery_target.key]
                lifecycle = _advance_recovery_lifecycle(TaskLifecycleState.READY, TaskLifecycleState.CLAIMED)
                lifecycle = _advance_recovery_lifecycle(lifecycle, TaskLifecycleState.DISPATCHED)
                result = send_signals([delivery_target], msg,
                                      enter_presses=config.enter_presses, key_delay=config.key_delay)[0]
                _advance_recovery_lifecycle(lifecycle, result.outcome)
                return result

            def _record_noquota_result(delivery_target: Target, result: DeliveryResult) -> None:
                orig, _dt, _msg, fresh, failure_id = meta_by_key[delivery_target.key]
                if result.outcome in (DeliveryOutcome.ACCEPTED, DeliveryOutcome.UNCERTAIN):
                    try:
                        record_budget_event(
                            target=result.target,
                            action="prompt",
                            reset_cycle=f"{config.provider}:noquota:{failure_id}",
                        )
                    except (OSError, sqlite3.Error):
                        pass
                record = retry_store.record_attempt(
                    orig.key,
                    provider=config.provider,
                    profile=fresh.instance or "",
                    failure_id=failure_id,
                    outcome=result.outcome,
                    detail=result.detail,
                    now=time.time(),
                )
                if record.eligible and result.outcome in RETRYABLE_DELIVERY_OUTCOMES:
                    delivered.pop(orig.key, None)
                pending_since.pop(orig.key, None)

            with SuspendInhibitor(
                enabled=loop_power.inhibit_suspend_during_delivery,
                reason=f"Delivering {config.provider} recovery",
            ):
                batch_results = coordinator.execute_batch(
                    [item[1] for item in ready_recoveries],
                    _run_noquota_item,
                    stop=stop,
                    on_result=_record_noquota_result,
                )
            executed_keys = {dt.key for dt, _res in batch_results}
            cancelled_any = False
            for orig, dt, _msg, _fresh, _fid in ready_recoveries:
                if dt.key not in executed_keys:
                    delivered.pop(orig.key, None)
                    cancelled_any = True
            if cancelled_any and config.checkpoint:
                config.checkpoint(state)
            for _dt, result in batch_results:
                status(f"{target_label(result.target)} [{result.target.id}]: {result.detail}")
        state.progress = observation(live, "monitoring", time.time() + interval)
        if config.checkpoint:
            config.checkpoint(state)
        stop.wait(interval)
        active_nq_power = loop_power
        nq_clock.threshold_seconds = active_nq_power.clock_jump_threshold_seconds
        jump = nq_clock.check(expected_interval=interval)
        if jump is not None:
            status(f"Clock change detected ({jump.kind}); recalculating schedule.")
        if active_nq_power.require_network and nq_network.check_reconnected():
            status("Network reconnected; refreshing session status.")
    finally:
        if config.checkpoint:
            config.checkpoint(state)
    return 0


def run_desktop_watch(config: WatchConfig, stop: StopEvent | None = None) -> int:
    stop = stop or StopEvent()
    def status(message):
        _log_status(f"[{config.provider.title()}] {message}")
    if config.provider == "all":
        return _run_provider_watches(config, stop)
    if config.provider in TERMINAL_PROVIDERS:
        from .google_ai import limitation
        status(limitation(config.provider))
        return 1
    try:
        caps = provider_capabilities(config.provider)
    except UnsupportedCapability as exc:
        raise ValueError("Unknown AI provider") from exc
    if not caps.shared_quota:
        return _run_noquota_watch(config, stop)
    codex = None
    from .followup_queue import pending_target_keys, process_followups, push_ready_native_followups
    followup_keys = pending_target_keys()
    targets = tuple(
        t for t in config.desktop_targets
        if t.provider == config.provider and (any(t.signal_actions(config.goal_mode)) or t.key in followup_keys)
    )
    if not targets:
        status("Choose signal targets first: recharge-ai-task targets --gui")
        return 1
    signal_targets = tuple(t for t in targets if any(t.signal_actions(config.goal_mode)))
    state = config.state if config.state is not None else WatchState()
    active_codex_profile = (
        normalize_profile_path(config.profile)
        if config.provider == "codex" and config.profile and str(config.profile).strip()
        else ""
    )
    checked_at = None
    available = None
    last_quota = None
    quota_error = ""
    interval = max(1, config.poll_seconds)

    def remaining_target(target):
        done = state.completed_actions.get(target.key, [])
        prompt, goal = target.signal_actions(config.goal_mode)
        return target.with_policy(replace(
            target.policy,
            send_prompt=prompt and "prompt" not in done,
            send_goal=goal and "goal" not in done,
        ))

    def checkpoint():
        if config.scope_checkpoint is not None:
            config.scope_checkpoint(config, state)
        elif config.checkpoint:
            config.checkpoint(state)

    def counts(selected):
        from .config import AppConfig
        from .delivery_policy import UsageLedger, Usage, effective_limit
        settings, usage = AppConfig.load(), UsageLedger().snapshot()
        messages = goals = recipients = 0
        for target in selected:
            prompt, goal = target.signal_actions(config.goal_mode)
            def allowed(action):
                limit = effective_limit(target, action, settings)
                return limit is None or usage.get((target.key, action), Usage()).used < limit
            prompt = prompt and allowed("prompt")
            goal_available = not goal or allowed("goal")
            goal = goal and goal_available
            recipients += bool(prompt or goal)
            messages += bool(prompt)
            goals += bool(goal)
        return recipients, messages, goals

    def observation(phase, next_check_at=None):
        pending_cycle = state.pending and not state.awaiting_initial_block
        pending = [remaining_target(t) for t in signal_targets if t.key not in state.delivered] if pending_cycle else []
        error = ""
        try:
            recipients, messages, goals = counts(pending)
            selected_recipients, selected_messages, selected_goals = counts(signal_targets)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            recipients = messages = goals = selected_recipients = selected_messages = selected_goals = 0
            error = f"Cannot read delivery allowances: {exc}"
        return {"phase": phase, "updated_at": time.time(), "checked_at": checked_at,
                "next_check_at": next_check_at, "quota_available": available,
                "recovered_at": state.recovered_at,
                "recovery_at": state.wake_at if pending_cycle and available else None,
                "expected_reset_at": state.expected_reset_at, "grace_seconds": config.grace_seconds,
                "pending_cycle": pending_cycle, "pending_recipients": recipients,
                "pending_messages": messages, "pending_goals": goals,
                "selected_recipients": selected_recipients, "selected_messages": selected_messages,
                "selected_goals": selected_goals, "count_error": error, "poll_seconds": interval,
                "quota_snapshot": quota_to_snapshot(last_quota) if last_quota is not None else None, "quota_error": quota_error}

    active_power: PowerPolicy = config.power_policy if config.power_policy is not None else PowerPolicy()
    clock_monitor = ClockDriftMonitor(
        threshold_seconds=active_power.clock_jump_threshold_seconds,
        wall_clock=lambda: time.time(),
        monotonic_clock=lambda: time.monotonic(),
    )
    network_monitor = NetworkMonitor()

    def wait(seconds, phase):
        due = _next_goal_continuation_at(state.goal_continuations) if config.provider == "codex" else None
        if due is not None:
            seconds = min(seconds, max(0.0, due - time.time()))
        state.progress = observation(phase, time.time() + seconds)
        checkpoint()
        stop.wait(seconds)
        clock_monitor.threshold_seconds = active_power.clock_jump_threshold_seconds
        jump = clock_monitor.check(expected_interval=seconds)
        if jump is not None:
            status(f"Clock change detected ({jump.kind}); recalculating schedule and rechecking quota.")
        if active_power.require_network and network_monitor.check_reconnected():
            status("Network reconnected; refreshing quota status.")

    status(t("watch.started"))

    try:
      while not stop.is_set():
        run_due_goal_continuations(time.time(), state, config, signal_targets, status, checkpoint)
        state.progress = observation("checking_quota")
        try:
            if config.provider == "claude":
                from .claude import fetch_claude_quota
                quota = fetch_claude_quota()
            elif config.provider == "muse":
                from .muse import fetch_muse_quota
                quota = fetch_muse_quota(config.muse_path)
            elif config.provider == "antigravity":
                from .antigravity import fetch_antigravity_quota
                quota = fetch_antigravity_quota(config.antigravity_path)
            else:
                if codex is None:
                    codex = discover_codex(config.codex_path)
                if active_codex_profile:
                    quota = fetch_quota(codex, codex_home=config.profile)
                else:
                    quota = fetch_quota(codex)
        except Exception as exc:
            available = None
            quota_error = str(exc)
            status(t("cli.quota_fallback_failed", error=exc))
            wait(interval, "quota_unavailable")
            continue

        last_quota = quota
        quota_error = ""
        checked_at = time.time()

        exhausted = exhausted_windows(quota)
        available = not quota_blocked(quota)
        windows = active_quota_windows(quota)
        used = max((w.used_percent for w in windows), default=0.0)
        if state.awaiting_initial_block:
            if available:
                # Automatic startup must not resume a saved cycle or a stopped
                # Goal if quota recovered before this worker's first check.
                wait(interval, "monitoring")
                continue
            state.awaiting_initial_block = False
            state.startup_checked = True
            state.pending = False
            state.delivered.clear()
            state.completed_actions.clear()
            _retain_pending_goal_continuations(state)
            state.seen_resets.clear()
        missed_keys = set()
        near_windows = {}
        for window in windows:
            duration = window.label or str(window.window_duration_mins)
            previous = state.previous_windows.get(duration)
            near = state.near_limit_windows.get(duration, [window.resets_at, 0])
            if window.used_percent >= 95:
                near_windows[duration] = [window.resets_at, near[1] + 1 if near[0] == window.resets_at else 1]
            if previous and previous[0] >= 95 and window.used_percent < 95:
                rolled = window.resets_at > previous[1] and previous[1] <= checked_at
                refilled = previous[0] - window.used_percent >= 5
                key = (window.window_duration_mins, previous[1])
                # One stale near-limit frame must not replay a completed refill.
                if (rolled or refilled) and (key not in state.seen_resets or near[1] >= 2):
                    missed_keys.add(key)
        state.previous_windows = {w.label or str(w.window_duration_mins): [w.used_percent, w.resets_at] for w in windows}
        state.near_limit_windows = near_windows
        if available and missed_keys and not state.pending and signal_targets:
            state.seen_resets.update(missed_keys)
            state.pending = True
            state.delivered.clear()
            state.completed_actions.clear()
            _retain_pending_goal_continuations(state)
            state.waiting_for_quota = True
            status("Quota recovered between polls near the limit; scheduling selected signals.")
        if not state.pending:
            future = [w.resets_at for w in windows if w.resets_at > checked_at]
            state.expected_reset_at = min(future, default=None)

        if not available:
            state.startup_checked = True
            # A flag-only limit is a real block even before percentages reach
            # 100. Reset-credit inventory alone never counts as availability.
            keys = {(w.window_duration_mins, w.resets_at) for w in exhausted}
            if not keys:
                keys = {(-1, quota.primary.resets_at)}
            state.expected_reset_at = next_recovery_reset_at(quota)
            if keys == state.repeated_block:
                state.repeated_block_count += 1
            else:
                state.repeated_block, state.repeated_block_count = keys, 1
            # A second exhaustion after an early refill may keep the same reset
            # ID. Require two current-window observations so one stale frame
            # cannot replay an already completed recovery.
            repeated_current = (not state.pending and state.recovered_at is not None
                and any(reset > checked_at for _duration, reset in keys)
                and state.repeated_block_count >= 2)
            if signal_targets and (keys - state.seen_resets or repeated_current):
                state.seen_resets.update(keys)
                state.delivered.clear()
                state.completed_actions.clear()
                _retain_pending_goal_continuations(state)
                state.pending = True
            if state.pending:
                state.waiting_for_quota = True
                state.recovered_at = None
                state.wake_at = 0
            status("Quota is unavailable; polling for recovery, including early resets and added credits.")
            wait(interval, "waiting_quota")
            continue

        state.repeated_block.clear()
        state.repeated_block_count = 0
        if state.waiting_for_quota:
            state.waiting_for_quota = False
            state.recovered_at = checked_at
            state.wake_at = checked_at + config.grace_seconds
            status("Quota is available now; the recovery grace period starts from this check.")

        # A first chat can start without an observed exhaustion. Existing
        # recipients stay out of this startup-only cycle.
        from .queued_chats import needs_start
        queued = {target.key for target in signal_targets if needs_start(target)}
        if queued and not state.pending:
            state.pending = True
            state.delivered = {target.key for target in signal_targets} - queued
            state.recovered_at = checked_at
            state.wake_at = checked_at + config.grace_seconds
            status("Quota is available; queued new chats will start after the grace period.")

        if not state.startup_checked and not state.pending:
            state.startup_checked = True
            goal_targets = [t for t in signal_targets if t.signal_actions(config.goal_mode)[1]]
            if goal_targets:
                candidates, errors = quota_stopped_targets(goal_targets, stop=stop)
                state.startup_checked = not errors
                for error in errors:
                    status(error)
                if candidates:
                    state.delivered = {target.key for target in signal_targets} - candidates
                    state.pending = True
                    state.recovered_at = checked_at
                    state.wake_at = checked_at + config.grace_seconds
                    status("Quota is available; recovering selected quota-stopped goals after the grace period.")

        if not state.pending:
            live_targets = targets
            live_global_paused = False
            live_paused_providers: frozenset[str] = frozenset()
            if config.settings_provider is not None:
                try:
                    _live_cfg = config.settings_provider()
                    live_global_paused = bool(getattr(_live_cfg, "global_paused", False))
                    live_paused_providers = frozenset(getattr(_live_cfg, "paused_providers", ()) or ())
                    loaded = tuple(_live_cfg.monitored_targets(config.provider))
                    if active_codex_profile:
                        loaded = tuple(t for t in loaded if _codex_worker_profile(t) == active_codex_profile)
                    live_targets = loaded
                except (OSError, ValueError, RuntimeError) as exc:
                    _log.warning("Could not load live targets for %s follow-ups: %s", config.provider, exc)
                    live_targets = ()
            if live_targets:
                followup_kwargs = {
                    "provider": config.provider,
                    "enter_presses": config.enter_presses,
                    "key_delay": config.key_delay,
                    "stop": stop,
                    "global_paused": live_global_paused,
                    "paused_providers": live_paused_providers,
                }
                if active_codex_profile:
                    followup_kwargs["current_profile"] = config.profile
                for outcome in process_followups(live_targets, **followup_kwargs):
                    status(f"Follow-up ({outcome.item.kind}) [{outcome.status}]: {outcome.detail}")
            status(t("watch.polling", percent=max(0, min(100, 100-used))))
            wait(interval, "monitoring")
            continue

        remaining = clock_monitor.remaining_seconds(state.wake_at)
        if remaining > 0:
            wait(min(interval, remaining), "grace_period")
            continue

        state.progress = observation("delivering")
        live_max_concurrent: int | None = None
        active_budget: BudgetPolicy = config.budget_policy if config.budget_policy is not None else BudgetPolicy()
        loop_power: PowerPolicy = config.power_policy if config.power_policy is not None else active_power
        power_checked = False
        power_blocked_detail = ""
        remaining_pct = quota_remaining_percent(last_quota)
        if state.seen_resets:
            latest_reset = max(state.seen_resets, key=lambda pair: (pair[1], pair[0]))
            reset_cycle = f"{config.provider}:{active_codex_profile}:{latest_reset[0]}:{latest_reset[1]}"
        else:
            reset_cycle = f"{config.provider}:{active_codex_profile}:{last_quota.primary.resets_at}"
        deliver_now = time.time()
        ordered_signal_targets = (
            sort_targets_by_priority(signal_targets, active_budget)
            if active_budget.target_priorities
            else signal_targets
        )
        ordered_signal_targets = [
            target for target in ordered_signal_targets
            if target.key not in state.goal_continuations
        ]
        admitted_total = 0
        admitted_by_project: dict[str, int] = {}
        prepared_deliveries: dict[str, tuple[Target, Target, str]] = {}
        ready_targets: list[Target] = []
        for target in ordered_signal_targets:
            if stop.is_set():
                break
            if target.key in state.delivered:
                continue
            message = config.continue_prompt
            delivery_target = target
            target_budget = active_budget
            target_global_paused = False
            target_paused_providers: frozenset[str] = frozenset()
            if config.settings_provider is not None:
                # One atomic settings read supplies both inherited text and
                # the matching target override/token. Routing, actions and
                # limits stay with the worker until a structural restart.
                try:
                    saved = config.settings_provider()
                    target_global_paused = bool(getattr(saved, "global_paused", False))
                    target_paused_providers = frozenset(getattr(saved, "paused_providers", ()) or ())
                    raw_limit = getattr(saved, "max_concurrent_deliveries", None)
                    if raw_limit is not None:
                        live_max_concurrent = raw_limit
                    if config.budget_policy is None and callable(getattr(saved, "effective_budget_policy", None)):
                        target_budget = saved.effective_budget_policy()
                        active_budget = target_budget
                    if config.power_policy is None and callable(getattr(saved, "effective_power_policy", None)):
                        loop_power = saved.effective_power_policy()
                        active_power = loop_power
                    monitored_keys = {t.key for t in saved.monitored_targets(config.provider)}
                    latest = next((t for t in saved.targets() if t.key == target.key), None)
                except (OSError, ValueError, RuntimeError) as exc:
                    _log.warning("Could not load live settings for %s delivery: %s", config.provider, exc)
                    state.in_flight = None
                    checkpoint()
                    continue
                if latest is None or target.key not in monitored_keys:
                    from .activity import record
                    from .delivery_status import append_status
                    detail = "Skipped — target is no longer enabled"
                    record(target, "automatic", "signals", "skipped", append_status(detail, target))
                    state.delivered.add(target.key)
                    state.in_flight = None
                    checkpoint()
                    status(f"{target_label(target)} [{target.id}]: {append_status(detail, target)}")
                    continue
                delivery_target = target.with_policy(replace(
                    target.policy,
                    custom_prompt=latest.custom_prompt,
                    custom_prompt_once=latest.custom_prompt_once,
                ))
                message = saved.continue_prompt
                from .delivery_policy import invalid_messages
                if invalid_messages([remaining_target(delivery_target)], message, saved):
                    # A draft is temporary, not a completed/nonretryable
                    # delivery. Retain grace, verified actions and the cycle.
                    state.in_flight = None
                    checkpoint()
                    continue
            if target.kind == "session":
                # Startup snapshots age while waiting for quota. Validate the
                # session again before its state can admit or block delivery.
                from .session_catalog import validate_session
                try:
                    fresh = validate_session(target)
                    if ((fresh.provider, fresh.kind, fresh.id, fresh.instance) !=
                            (target.provider, target.kind, target.id, target.instance)):
                        raise ValueError("Session identity changed")
                    if parse_task_status(fresh.task_status) in {
                            TaskStatus.UNAVAILABLE, TaskStatus.DESKTOP_UNAVAILABLE, TaskStatus.UNKNOWN}:
                        raise ValueError("Current session status is unavailable")
                    delivery_target = delivery_target.with_snapshot(replace(
                        fresh.snapshot,
                        identity=replace(fresh.identity, tracking_key=target.tracking_key),
                        new_chat=target.new_chat,
                    ))
                except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
                    _log.warning("Could not validate %s session %s: %s", config.provider, target.id, exc)
                    from .activity import record
                    from .delivery_status import append_status
                    unknown = replace(target, task_status="Unavailable", goal_status="Unavailable")
                    detail = append_status(f"Session could not be validated; delivery withheld: {exc}", unknown)
                    record(unknown, "automatic", "signals", "skipped", detail)
                    status(f"{target_label(unknown)} [{unknown.id}]: {detail}")
                    state.in_flight = None
                    checkpoint()
                    continue
            budget_decision = None
            project_key = str(target.project_name or "").strip()
            if not target_budget.is_default:
                budget_decision = evaluate_budget(
                    target_budget,
                    target=target,
                    quota_remaining_percent=remaining_pct,
                    reset_cycle=reset_cycle,
                    now=deliver_now,
                    pending_reset=admitted_total,
                    pending_daily=admitted_total,
                    pending_weekly=admitted_total,
                    pending_project_daily=admitted_by_project.get(project_key, 0),
                )
            if not loop_power.is_default:
                if not power_checked:
                    power_status = read_power_status(
                        network_probe=network_monitor.check_online if loop_power.require_network else None,
                        check_network=loop_power.require_network,
                    )
                    power_ok, power_detail = evaluate_power_policy(loop_power, power_status)
                    power_blocked_detail = "" if power_ok else power_detail
                    power_checked = True
            else:
                power_blocked_detail = ""
            from .scheduler.execution_gate import BlockReason, ExecutionContext, evaluate_execution_gate
            gate = evaluate_execution_gate(
                ExecutionContext(
                    target=delivery_target,
                    action="goal" if target.send_goal and not target.send_prompt else "prompt",
                    defer_codex_thread_status=(target.provider == "codex" and target.kind == "thread"),
                    expected_cwd=target.cwd if target.kind == "session" else "",
                    quota_known=True,
                    current_profile=config.profile if active_codex_profile else "",
                    budget_decision=budget_decision,
                    power_blocked_detail=power_blocked_detail,
                    global_paused=target_global_paused,
                    paused_providers=target_paused_providers,
                )
            )
            if not gate.allowed:
                from .activity import record
                from .delivery_status import append_status
                primary = gate.primary_reason
                if primary in (BlockReason.PROFILE_MISMATCH, BlockReason.CHANGED_PROJECT_PATH):
                    record(target, "automatic", "signals", "failed", append_status(gate.detail, target))
                    result = DeliveryResult(target, detail=gate.detail, outcome=DeliveryOutcome.PERMANENTLY_REJECTED)
                elif primary is BlockReason.UNRESOLVED_UNCERTAIN:
                    record(target, "automatic", "signals", "uncertain", append_status(gate.detail, target))
                    result = DeliveryResult(target, detail=gate.detail, outcome=DeliveryOutcome.UNCERTAIN)
                else:
                    record(target, "automatic", "signals", "skipped", append_status(gate.detail, target))
                    result = DeliveryResult(target, detail=gate.detail, outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)
                completed = set(state.completed_actions.get(target.key, [])) | set(result.completed_actions)
                state.completed_actions[target.key] = sorted(completed)
                if result.outcome in FINAL_DELIVERY_OUTCOMES:
                    state.delivered.add(target.key)
                state.in_flight = None
                checkpoint()
                status(f"{target_label(result.target)} [{result.target.id}]: {append_status(result.detail, result.target)}")
                state.progress = observation("delivering")
                continue
            admitted_total += 1
            if project_key:
                admitted_by_project[project_key] = admitted_by_project.get(project_key, 0) + 1
            prepared_deliveries[target.key] = (target, delivery_target, message)
            ready_targets.append(target)

        if ready_targets:
            if active_budget.target_priorities:
                ready_targets = sort_targets_by_priority(ready_targets, active_budget)
            if config.concurrency_policy is not None:
                policy = config.concurrency_policy
            elif active_budget.max_concurrency is not None:
                policy = ConcurrencyPolicy.from_max_concurrent(active_budget.max_concurrency)
            elif live_max_concurrent is not None:
                policy = ConcurrencyPolicy.from_max_concurrent(live_max_concurrent)
            else:
                policy = ConcurrencyPolicy()
            coordinator = DeliveryCoordinator(policy)
            state_lock = threading.Lock()
            active_in_flight: dict[str, tuple[str, str, str]] = {}
            goal_fingerprints: dict[str, dict] = {}

            def _execute_ready(target: Target) -> DeliveryResult:
                _orig, delivery_target, message = prepared_deliveries[target.key]
                with state_lock:
                    marker = (target.key, target.title, target.project_name)
                    active_in_flight[target.key] = marker
                    state.in_flight = marker
                    checkpoint()
                try:
                    if target.new_chat is not None:
                        from .queued_chats import execute
                        return execute(
                            remaining_target(delivery_target),
                            message,
                            still_enabled=lambda: not stop.is_set(),
                            startup_only=target.key in queued,
                        )
                    if target.send_goal is not None or target.send_prompt is not None:
                        if target.send_goal and target.send_prompt and target.provider == "codex" and target.kind == "thread":
                            try:
                                from .goal_control import GOAL_IDENTITY_FIELDS, NativeGoals
                                with NativeGoals(target.instance) as goals:
                                    before_goal = goals.get(target.id)
                                if before_goal is not None:
                                    goal_fingerprints[target.key] = {
                                        field: before_goal.get(field) for field in GOAL_IDENTITY_FIELDS
                                    }
                            except Exception:
                                pass
                        return send_signals(
                            [remaining_target(delivery_target)],
                            message,
                            enter_presses=config.enter_presses,
                            key_delay=config.key_delay,
                            expected_goals=({target.key: goal_fingerprints[target.key]}
                                            if target.key in goal_fingerprints else None),
                        )[0]
                    if config.goal_mode and provider_capabilities(config.provider).native_goals:
                        return recover_target(
                            delivery_target,
                            message,
                            enter_presses=config.enter_presses,
                            key_delay=config.key_delay,
                        )
                    return deliver_targets(
                        [delivery_target],
                        message,
                        enter_presses=config.enter_presses,
                        key_delay=config.key_delay,
                    )[0]
                except DeliveryUncertain as exc:
                    from .activity import record
                    from .delivery_status import append_status
                    record(target, "automatic", "signals", "uncertain", append_status(str(exc), target))
                    return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.UNCERTAIN)
                except RechargeError as exc:
                    from .activity import record
                    from .delivery_status import append_status
                    outcome = classify_execution_error(exc)
                    record(
                        target,
                        "automatic",
                        "signals",
                        "uncertain" if outcome == DeliveryOutcome.UNCERTAIN else "failed",
                        append_status(str(exc), target),
                    )
                    return DeliveryResult(target, detail=str(exc), outcome=outcome)
                except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    from .activity import record
                    from .delivery_status import append_status
                    record(target, "automatic", "signals", "failed", append_status(str(exc), target))
                    return DeliveryResult(target, detail=str(exc), outcome=DeliveryOutcome.TEMPORARILY_WITHHELD)

            def _record_ready_result(target: Target, result: DeliveryResult) -> None:
                if result.outcome in (DeliveryOutcome.ACCEPTED, DeliveryOutcome.UNCERTAIN):
                    try:
                        record_budget_event(
                            target=result.target,
                            action="goal" if target.send_goal and not target.send_prompt else "prompt",
                            reset_cycle=reset_cycle,
                        )
                    except (OSError, sqlite3.Error):
                        pass
                with state_lock:
                    completed = set(state.completed_actions.get(target.key, [])) | set(result.completed_actions)
                    state.completed_actions[target.key] = sorted(completed)
                    outcomes = {item.action: item.outcome for item in result.action_outcomes}
                    fingerprint = goal_fingerprints.get(target.key)
                    if (target.provider == "codex" and target.send_goal and target.send_prompt
                            and fingerprint is not None
                            and outcomes.get("goal") == DeliveryOutcome.TEMPORARILY_WITHHELD
                            and outcomes.get("prompt") == DeliveryOutcome.ACCEPTED):
                        state.goal_continuations[target.key] = _goal_continuation_record(
                            target.instance, fingerprint, result.prompt_accepted_at or time.time())
                        # The accepted Message remains complete while the Goal
                        # continuation runs on its own due-time schedule.
                        state.completed_actions[target.key] = sorted(set(state.completed_actions[target.key]) | {"prompt"})
                    if result.outcome in FINAL_DELIVERY_OUTCOMES:
                        state.delivered.add(target.key)
                    active_in_flight.pop(target.key, None)
                    state.in_flight = next(iter(active_in_flight.values()), None)
                    checkpoint()

            with SuspendInhibitor(
                enabled=loop_power.inhibit_suspend_during_delivery,
                reason=f"Delivering {config.provider} recovery",
            ):
                batch_results = coordinator.execute_batch(
                    ready_targets,
                    _execute_ready,
                    stop=stop,
                    on_result=_record_ready_result,
                )
            from .delivery_status import append_status
            for _target, result in batch_results:
                status(f"{target_label(result.target)} [{result.target.id}]: {append_status(result.detail, result.target)}")
                if (result.outcome == DeliveryOutcome.ACCEPTED
                        and provider_capabilities(result.target.provider).native_queue
                        and "goal" not in result.completed_actions and parse_task_status(result.target.goal_status) != TaskStatus.ACTIVE):
                    for outcome in push_ready_native_followups(result.target, source="automatic", require_active=False):
                        status(f"Follow-up ({outcome.item.kind}) [{outcome.status}]: {outcome.detail}")
                state.progress = observation("delivering")

        state.pending = any(target.key not in state.delivered for target in signal_targets)
        if not state.pending:
            state.expected_reset_at = min((w.resets_at for w in windows if w.resets_at > checked_at), default=None)
        wait(interval, "retry_pending" if state.pending else "monitoring")
    finally:
        checkpoint()

    return 0


def _run_provider_watches(config, stop):
    """Keep quota cycles, failures and restart accounting independent per provider and Codex profile."""
    import threading
    from . import watch_state
    providers = sorted({t.provider for t in config.desktop_targets})
    if not providers:
        _log_status("Choose signal targets first: recharge-ai-task targets --gui")
        return 1
    default_codex = normalize_profile_path(codex_home())
    workers: list[tuple[str, str, str | None, tuple[Target, ...]]] = []
    for provider in providers:
        provider_targets = tuple(t for t in config.desktop_targets if t.provider == provider)
        if not provider_capabilities(provider).multiple_profiles:
            workers.append((provider, provider, None, provider_targets))
            continue
        groups: dict[str, list[Target]] = {}
        for target in provider_targets:
            groups.setdefault(_codex_worker_profile(target), []).append(target)
        if len(groups) == 1:
            only_profile, only_targets = next(iter(groups.items()))
            explicit_non_default = (
                only_profile != default_codex
                and any(codex_target_profile(t).strip() for t in only_targets)
            )
            workers.append((
                "codex",
                "codex",
                only_profile if explicit_non_default else None,
                tuple(only_targets),
            ))
        else:
            for profile in sorted(groups):
                workers.append((
                    _codex_profile_worker_key(profile),
                    "codex",
                    profile,
                    tuple(groups[profile]),
                ))
    # Preserve legacy single-provider checkpoint contents when upgrading.
    state = config.state if config.state is not None else WatchState()
    if len(workers) == 1 and not state.provider_states:
        _worker_key, provider, profile, worker_targets = workers[0]
        return run_desktop_watch(
            replace(config, provider=provider, profile=profile, desktop_targets=worker_targets, state=state),
            stop,
        )
    lock = threading.RLock()
    children, events, threads, errors = {}, {}, [], {}

    def publish():
        observations = {key: dict(child.progress) for key, child in children.items()}
        rows = list(observations.values())
        phases = [row.get("phase", "checking_quota") for row in rows]
        priority = ("delivering", "grace_period", "retry_pending", "waiting_quota", "quota_unavailable", "checking_quota", "monitoring")
        progress = {"providers": observations, "phase": next((p for p in priority if p in phases), "checking_quota"),
                    "updated_at": time.time(), "grace_seconds": config.grace_seconds,
                    "quota_available": all(row.get("quota_available") is True for row in rows),
                    "pending_cycle": any(row.get("pending_cycle") for row in rows),
                    "count_error": "; ".join(str(row["count_error"]) for row in rows if row.get("count_error"))}
        for field in ("pending_recipients", "pending_messages", "pending_goals", "selected_recipients", "selected_messages", "selected_goals"):
            progress[field] = sum(row.get(field, 0) for row in rows)
        for field in ("next_check_at", "recovery_at", "expected_reset_at", "checked_at"):
            progress[field] = min((row[field] for row in rows if isinstance(row.get(field), (int, float))), default=None)
        state.progress = progress

    def checkpoint(worker_key, child, child_config):
        with lock:
            state.provider_states = {**state.provider_states, worker_key: watch_state.to_dict(child)}
            publish()
            if config.scope_checkpoint is not None:
                config.scope_checkpoint(child_config, child)
            if config.checkpoint:
                config.checkpoint(state)

    for worker_key, _provider, _profile, _worker_targets in workers:
        saved = state.provider_states.get(worker_key)
        children[worker_key] = watch_state.from_dict(saved) if saved else WatchState()
        if state.awaiting_initial_block and not saved:
            children[worker_key].awaiting_initial_block = True
        events[worker_key] = StopEvent()

    def worker(worker_key, provider, profile, worker_targets):
        try:
            child_config = replace(
                config,
                provider=provider,
                profile=profile,
                state=children[worker_key],
                desktop_targets=worker_targets,
                scope_checkpoint=None,
            )
            child_config.checkpoint = lambda child, cfg=child_config, wk=worker_key: checkpoint(wk, child, cfg)
            code = run_desktop_watch(child_config, events[worker_key])
            if code:
                raise RuntimeError(f"Worker exited with code {code}")
        except Exception as exc:
            with lock:
                errors[worker_key] = str(exc)
                children[worker_key].progress = {"phase": "quota_unavailable", "quota_error": str(exc), "updated_at": time.time()}
                publish()
            _log.exception("%s watch failed", worker_key)

    for worker_key, provider, profile, worker_targets in workers:
        thread = threading.Thread(target=worker, args=(worker_key, provider, profile, worker_targets), daemon=True)
        threads.append(thread)
        thread.start()
    try:
        while not stop.is_set() and any(thread.is_alive() for thread in threads):
            if stop.wait_woken(.25):
                for event in events.values():
                    event.wake()
            with lock:
                publish()
    finally:
        for event in events.values():
            event.set()
        for thread in threads:
            thread.join()
        with lock:
            publish()
    return 1 if errors else 0
