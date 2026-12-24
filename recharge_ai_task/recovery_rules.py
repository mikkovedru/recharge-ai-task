"""Explicit exclusions for continuation; new nonempty statuses default to allow."""
from .domain.statuses import (
    ACTIVE_TASK_STATUSES,
    GOAL_PROTECTED_STATUSES,
    GOAL_STOPPED_STATUSES,
    TaskStatus,
    parse_task_status,
    parse_task_statuses,
)

GOAL_ERROR_STATUSES = {"error", "systemError"}
GOAL_PROTECTED = {"blocked", "budgetLimited", "budget_limited", "complete"}


def valid_status(value):
    return isinstance(value, str) and bool(value.strip())


def goal_allowed(status, *, manual=False):
    if not valid_status(status):
        return False
    parsed = parse_task_status(status)
    return parsed not in GOAL_PROTECTED_STATUSES and (manual or parsed != TaskStatus.PAUSED)


def task_allowed(status, *, manual=False):
    if not valid_status(status):
        return False
    if manual:
        return True
    return not any(parsed in ACTIVE_TASK_STATUSES for parsed in parse_task_statuses(status))


def activation_verified(status):
    # Native UI acknowledgement and identity checks remain required. A newly
    # introduced backend status does not invalidate that acknowledgement.
    if not valid_status(status):
        return False
    return parse_task_status(status) not in GOAL_STOPPED_STATUSES
