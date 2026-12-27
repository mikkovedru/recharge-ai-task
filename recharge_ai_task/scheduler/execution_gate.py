"""Centralized fail-closed execution policy gate evaluated before task dispatch."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import os

from .. import session_catalog
from .budgets import BudgetDecision
from ..domain.errors import UnsupportedCapability
from ..domain.statuses import TaskStatus, parse_task_status
from ..provider_registry import provider_capabilities
from ..targets import Target


class BlockReason(str, Enum):
    """Canonical reasons an execution gate withholds or blocks a dispatch."""

    GLOBAL_PAUSED = "global_paused"
    PROVIDER_PAUSED = "provider_paused"
    UNKNOWN_QUOTA = "unknown_quota"
    UNVERIFIED_TARGET = "unverified_target"
    UNREADABLE_SETTINGS = "unreadable_settings"
    PROFILE_MISMATCH = "profile_mismatch"
    UNRESOLVED_UNCERTAIN = "unresolved_uncertain"
    PAUSED_GOAL = "paused_goal"
    ACTIVE_PROVIDER_RETRY = "active_provider_retry"
    CHANGED_PROJECT_PATH = "changed_project_path"
    APPROVAL_REQUIRED = "approval_required"
    SESSION_BUSY = "session_busy"
    BUDGET_EXCEEDED = "budget_exceeded"
    QUIET_HOURS = "quiet_hours"
    QUOTA_RESERVE = "quota_reserve"
    POWER_POLICY = "power_policy"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class GateDecision:
    """Result of evaluating the fail-closed execution gate."""

    allowed: bool
    reasons: tuple[BlockReason, ...] = ()
    detail: str = ""

    @property
    def primary_reason(self) -> BlockReason | None:
        return self.reasons[0] if self.reasons else None


@dataclass(frozen=True)
class ExecutionContext:
    """Inputs evaluated by :func:`evaluate_execution_gate`."""

    target: Target
    action: str = "prompt"
    manual: bool = False
    global_paused: bool = False
    paused_providers: frozenset[str] = frozenset()
    quota_known: bool | None = None
    settings_readable: bool = True
    current_profile: str | None = None
    expected_cwd: str = ""
    unresolved_uncertain: bool = False
    active_retry_backoff: bool = False
    retry_detail: str = ""
    require_live_status: bool = False
    defer_codex_thread_status: bool = False
    budget_decision: BudgetDecision | None = None
    power_blocked_detail: str = ""


_APPROVAL_STATUSES = frozenset({
    TaskStatus.WAITING_FOR_APPROVAL,
    TaskStatus.WAITING_FOR_INPUT,
})
_BUSY_STATUSES = frozenset({
    TaskStatus.ACTIVE,
    TaskStatus.RUNNING,
    TaskStatus.STOPPING,
})
_UNAVAILABLE_STATUSES = frozenset({
    TaskStatus.UNAVAILABLE,
    TaskStatus.DESKTOP_UNAVAILABLE,
})


def _normalize_path(path: str) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return os.path.realpath(os.path.expanduser(raw))


def _provider_has_shared_quota(provider: str) -> bool:
    try:
        return bool(provider_capabilities(provider).shared_quota)
    except UnsupportedCapability:
        return False


def evaluate_execution_gate(ctx: ExecutionContext) -> GateDecision:
    """Evaluate all fail-closed execution policy checks for ``ctx``.

    Safety invariants (``UNREADABLE_SETTINGS``, ``UNVERIFIED_TARGET``,
    ``PROFILE_MISMATCH``, ``UNRESOLVED_UNCERTAIN``, and ``CHANGED_PROJECT_PATH``)
    cannot be bypassed by ``manual=True``.
    """
    target = ctx.target
    defer_status = ctx.defer_codex_thread_status and target.provider == "codex" and target.kind == "thread"
    reasons: list[BlockReason] = []
    notes: list[str] = []

    if not ctx.manual and ctx.global_paused:
        reasons.append(BlockReason.GLOBAL_PAUSED)
        notes.append("Automatic execution is paused globally.")

    if not ctx.manual and target.provider in ctx.paused_providers:
        reasons.append(BlockReason.PROVIDER_PAUSED)
        notes.append(f"Automatic execution is paused for {target.provider}.")

    if not ctx.settings_readable:
        reasons.append(BlockReason.UNREADABLE_SETTINGS)
        notes.append("Live settings could not be read.")

    if (
        not ctx.manual
        and ctx.quota_known is False
        and _provider_has_shared_quota(target.provider)
    ):
        reasons.append(BlockReason.UNKNOWN_QUOTA)
        notes.append("Current quota state is unknown.")

    task_state = parse_task_status(target.task_status)
    unverified_identity = target.kind != "new_chat" and not str(target.id or "").strip()
    routing_error = str(getattr(target, "routing_error", "") or "").strip()
    if unverified_identity or routing_error or (ctx.require_live_status and task_state in _UNAVAILABLE_STATUSES):
        reasons.append(BlockReason.UNVERIFIED_TARGET)
        notes.append(routing_error or "Target identity or live status is unverified.")

    if ctx.current_profile is not None:
        profile_ok = (
            session_catalog.quota_profile_matches(target, current_profile=ctx.current_profile)
            if ctx.current_profile
            else session_catalog.quota_profile_matches(target)
        )
        if not profile_ok:
            reasons.append(BlockReason.PROFILE_MISMATCH)
            notes.append(
                "This saved chat belongs to another provider profile; its quota was not checked. "
                "Restore that profile or choose a currently discovered chat."
            )

    if ctx.unresolved_uncertain:
        reasons.append(BlockReason.UNRESOLVED_UNCERTAIN)
        notes.append("An unresolved uncertain delivery requires inspection before dispatching again.")

    if (
        not ctx.manual
        and not defer_status
        and ctx.action == "goal"
        and parse_task_status(target.goal_status) == TaskStatus.PAUSED
    ):
        reasons.append(BlockReason.PAUSED_GOAL)
        notes.append("Goal is paused; automatic activation skipped.")

    if not ctx.manual and ctx.active_retry_backoff:
        reasons.append(BlockReason.ACTIVE_PROVIDER_RETRY)
        notes.append(ctx.retry_detail or "Retry backoff is active.")

    expected_cwd = _normalize_path(ctx.expected_cwd)
    if expected_cwd:
        actual_cwd = _normalize_path(target.cwd)
        if actual_cwd != expected_cwd:
            reasons.append(BlockReason.CHANGED_PROJECT_PATH)
            notes.append(f"Project path changed ({actual_cwd or 'missing'} != {expected_cwd}).")

    if not ctx.manual and not defer_status and task_state in _APPROVAL_STATUSES:
        reasons.append(BlockReason.APPROVAL_REQUIRED)
        notes.append(f"Chat is waiting ({target.task_status}).")

    if not ctx.manual and not defer_status and task_state in _BUSY_STATUSES:
        reasons.append(BlockReason.SESSION_BUSY)
        notes.append(f"Chat is busy ({target.task_status}).")

    if not ctx.manual and ctx.budget_decision is not None and not ctx.budget_decision.allowed:
        if ctx.budget_decision.reason == "quiet_hours":
            reasons.append(BlockReason.QUIET_HOURS)
        elif ctx.budget_decision.reason == "quota_reserve":
            reasons.append(BlockReason.QUOTA_RESERVE)
        else:
            reasons.append(BlockReason.BUDGET_EXCEEDED)
        notes.append(
            ctx.budget_decision.detail
            or f"Delivery budget withheld ({ctx.budget_decision.reason})."
        )

    if not ctx.manual and ctx.power_blocked_detail:
        reasons.append(BlockReason.POWER_POLICY)
        notes.append(ctx.power_blocked_detail)

    return GateDecision(
        allowed=not reasons,
        reasons=tuple(reasons),
        detail=" ".join(notes),
    )
