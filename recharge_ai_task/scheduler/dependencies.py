"""Verifiable task dependencies and conditional workflow checks for follow-ups."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import Enum
import json
import math
from pathlib import Path
import subprocess
from typing import Any

from ..domain.statuses import TaskStatus, parse_task_status
from ..targets import Target

VALID_ON_FAILURE = frozenset({"block", "fail"})
_COMPLETED_NATIVE_STATUSES = frozenset({
    TaskStatus.IDLE,
    TaskStatus.COMPLETED,
    TaskStatus.SAVED,
})


class DependencyKind(str, Enum):
    """Verifiable condition types gating a queued follow-up step."""

    FOLLOWUP_COMPLETED = "followup_completed"
    NATIVE_TASK_COMPLETED = "native_task_completed"
    EXIT_STATUS = "exit_status"
    STRUCTURED_RESULT = "structured_result"

    def __str__(self) -> str:
        return self.value


@dataclass(frozen=True)
class StepCondition:
    """One verifiable prerequisite attached to a queued follow-up item."""

    kind: DependencyKind
    depends_on_id: str | int | None = None
    command: tuple[str, ...] = ()
    expected_exit_code: int = 0
    cwd: str = ""
    timeout_seconds: float = 10.0
    result_path: str = ""
    result_field: str = ""
    expected_value: Any = None
    on_failure: str = "block"

    def __post_init__(self) -> None:
        kind = self.kind if isinstance(self.kind, DependencyKind) else DependencyKind(str(self.kind))
        object.__setattr__(self, "kind", kind)

        if self.on_failure not in VALID_ON_FAILURE:
            raise ValueError(
                f"Invalid on_failure {self.on_failure!r} (expected one of {', '.join(sorted(VALID_ON_FAILURE))})"
            )
        if isinstance(self.expected_exit_code, bool) or not isinstance(self.expected_exit_code, int):
            raise ValueError(
                f"expected_exit_code must be an integer, got {self.expected_exit_code!r}"
            )
        if isinstance(self.timeout_seconds, bool) or not isinstance(self.timeout_seconds, (int, float)):
            raise ValueError(f"timeout_seconds must be a positive number, got {self.timeout_seconds!r}")
        timeout = float(self.timeout_seconds)
        if not math.isfinite(timeout) or timeout <= 0.0 or timeout > 300.0:
            raise ValueError(f"timeout_seconds must be in (0, 300], got {self.timeout_seconds!r}")
        object.__setattr__(self, "timeout_seconds", timeout)

        if isinstance(self.command, (str, bytes)):
            raise ValueError("command must be an argv sequence of strings, never a shell string")
        cmd_tuple = tuple(self.command) if self.command else ()
        if any(not isinstance(part, str) or not part for part in cmd_tuple):
            raise ValueError("command entries must be non-empty strings")
        object.__setattr__(self, "command", cmd_tuple)

        if not isinstance(self.cwd, str):
            raise ValueError(f"cwd must be a string, got {type(self.cwd).__name__}")
        if not isinstance(self.result_path, str):
            raise ValueError(f"result_path must be a string, got {type(self.result_path).__name__}")
        if not isinstance(self.result_field, str):
            raise ValueError(f"result_field must be a string, got {type(self.result_field).__name__}")

        if kind is DependencyKind.FOLLOWUP_COMPLETED:
            if isinstance(self.depends_on_id, bool) or self.depends_on_id is None:
                raise ValueError("FOLLOWUP_COMPLETED requires a valid depends_on_id")
            if isinstance(self.depends_on_id, str) and not self.depends_on_id.strip():
                raise ValueError("FOLLOWUP_COMPLETED depends_on_id cannot be empty")
            if not isinstance(self.depends_on_id, (str, int)):
                raise ValueError(
                    f"depends_on_id must be a str or int, got {type(self.depends_on_id).__name__}"
                )
        elif kind is DependencyKind.EXIT_STATUS:
            if not cmd_tuple:
                raise ValueError("EXIT_STATUS requires a non-empty command argv tuple")
        elif kind is DependencyKind.STRUCTURED_RESULT:
            if not self.result_path.strip():
                raise ValueError("STRUCTURED_RESULT requires a non-empty result_path")
            if not self.result_field.strip():
                raise ValueError("STRUCTURED_RESULT requires a non-empty result_field")

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "depends_on_id": self.depends_on_id,
            "command": list(self.command),
            "expected_exit_code": self.expected_exit_code,
            "cwd": self.cwd,
            "timeout_seconds": self.timeout_seconds,
            "result_path": self.result_path,
            "result_field": self.result_field,
            "expected_value": self.expected_value,
            "on_failure": self.on_failure,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | StepCondition) -> StepCondition:
        if isinstance(data, StepCondition):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("StepCondition must be a JSON object")
        raw_cmd = data.get("command", ())
        if isinstance(raw_cmd, (str, bytes)):
            raise ValueError("command must be an argv list, never a shell string")
        if raw_cmd is None:
            cmd: tuple[str, ...] = ()
        elif isinstance(raw_cmd, (list, tuple)):
            cmd = tuple(raw_cmd)
        else:
            raise ValueError(f"command must be a list or tuple, got {type(raw_cmd).__name__}")
        return cls(
            kind=data["kind"],
            depends_on_id=data.get("depends_on_id"),
            command=cmd,
            expected_exit_code=data.get("expected_exit_code", 0),
            cwd=data.get("cwd", ""),
            timeout_seconds=data.get("timeout_seconds", 10.0),
            result_path=data.get("result_path", ""),
            result_field=data.get("result_field", ""),
            expected_value=data.get("expected_value"),
            on_failure=data.get("on_failure", "block"),
        )


@dataclass(frozen=True)
class DependencyCheckResult:
    """Result of evaluating one or more :class:`StepCondition` predicates."""

    satisfied: bool
    terminal_failure: bool = False
    detail: str = ""


def serialize_conditions(conditions: Sequence[StepCondition] | None) -> str:
    """Encode conditions to compact JSON (empty string when none)."""
    if not conditions:
        return ""
    normalized = [
        c if isinstance(c, StepCondition) else StepCondition.from_dict(c)
        for c in conditions
    ]
    return json.dumps([c.to_dict() for c in normalized], separators=(",", ":"))


def deserialize_conditions(raw: str | None) -> tuple[StepCondition, ...]:
    """Decode persisted ``conditions_json`` into validated :class:`StepCondition` items."""
    text = str(raw or "").strip()
    if not text:
        return ()
    parsed = json.loads(text)
    if not isinstance(parsed, list):
        raise ValueError("conditions_json must decode to a JSON array")
    return tuple(StepCondition.from_dict(entry) for entry in parsed)


def condition_label(condition: StepCondition) -> str:
    """Return a concise non-executing display label for scheduler projections."""
    if condition.kind is DependencyKind.FOLLOWUP_COMPLETED:
        return f"Waiting on follow-up #{condition.depends_on_id}"
    if condition.kind is DependencyKind.NATIVE_TASK_COMPLETED:
        return "Waiting on native task completion"
    if condition.kind is DependencyKind.EXIT_STATUS:
        return "Condition: exit_status"
    return f"Condition: structured_result ({condition.result_field})"


def _values_equal(actual: Any, expected: Any) -> bool:
    if isinstance(actual, bool) != isinstance(expected, bool):
        return False
    return actual == expected


def _lookup_dotted_field(payload: Any, field_path: str) -> tuple[bool, Any]:
    current = payload
    for part in field_path.split("."):
        if not part:
            return False, None
        if isinstance(current, Mapping) and part in current:
            current = current[part]
        else:
            return False, None
    return True, current


def evaluate_condition(
    cond: StepCondition,
    *,
    followup_lookup: Callable[[Any], Any] | None = None,
    target: Target | None = None,
) -> DependencyCheckResult:
    """Evaluate a single :class:`StepCondition` with fail-closed semantics."""
    fail_terminal = cond.on_failure == "fail"

    if cond.kind is DependencyKind.FOLLOWUP_COMPLETED:
        if followup_lookup is None:
            return DependencyCheckResult(
                False,
                False,
                f"Cannot verify follow-up #{cond.depends_on_id}: lookup unavailable",
            )
        dep = followup_lookup(cond.depends_on_id)
        if dep is None:
            return DependencyCheckResult(
                False,
                fail_terminal,
                f"Predecessor follow-up #{cond.depends_on_id} was not found",
            )
        status = getattr(dep, "status", "")
        if status == "sent":
            return DependencyCheckResult(True, False, f"Follow-up #{cond.depends_on_id} completed")
        if status in ("failed", "uncertain"):
            return DependencyCheckResult(
                False,
                fail_terminal,
                f"Predecessor follow-up #{cond.depends_on_id} ended with status '{status}'",
            )
        return DependencyCheckResult(
            False,
            False,
            f"Waiting on follow-up #{cond.depends_on_id} (status: {status})",
        )

    if cond.kind is DependencyKind.NATIVE_TASK_COMPLETED:
        if target is None:
            return DependencyCheckResult(
                False,
                False,
                "Cannot verify native task completion: target unavailable",
            )
        state = parse_task_status(target.task_status)
        if state is TaskStatus.ERROR:
            return DependencyCheckResult(
                False,
                fail_terminal,
                f"Target task ended with error ({target.task_status})",
            )
        if state in _COMPLETED_NATIVE_STATUSES:
            return DependencyCheckResult(True, False, f"Target task is {target.task_status}")
        return DependencyCheckResult(
            False,
            False,
            f"Waiting on native task completion (current: {target.task_status})",
        )

    if cond.kind is DependencyKind.EXIT_STATUS:
        try:
            proc = subprocess.run(
                list(cond.command),
                cwd=cond.cwd or None,
                timeout=cond.timeout_seconds,
                shell=False,
                capture_output=True,
                text=True,
            )
        except subprocess.TimeoutExpired:
            return DependencyCheckResult(
                False,
                False,
                f"Condition command timed out after {cond.timeout_seconds:.1f}s",
            )
        except (OSError, ValueError) as exc:
            return DependencyCheckResult(
                False,
                fail_terminal,
                f"Condition command failed to execute: {exc}",
            )
        if proc.returncode == cond.expected_exit_code:
            return DependencyCheckResult(
                True,
                False,
                f"Condition command exited with status {proc.returncode}",
            )
        return DependencyCheckResult(
            False,
            fail_terminal,
            f"Condition command exited with status {proc.returncode} (expected {cond.expected_exit_code})",
        )

    # STRUCTURED_RESULT
    path = Path(cond.result_path)
    if not path.is_file():
        return DependencyCheckResult(
            False,
            False,
            f"Result file not found: {cond.result_path}",
        )
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return DependencyCheckResult(
            False,
            fail_terminal,
            f"Could not parse structured result {cond.result_path}: {exc}",
        )
    found, actual = _lookup_dotted_field(payload, cond.result_field)
    if not found:
        return DependencyCheckResult(
            False,
            fail_terminal,
            f"Field {cond.result_field!r} missing in {cond.result_path}",
        )
    if _values_equal(actual, cond.expected_value):
        return DependencyCheckResult(
            True,
            False,
            f"Field {cond.result_field!r} matched {cond.expected_value!r}",
        )
    return DependencyCheckResult(
        False,
        fail_terminal,
        f"Field {cond.result_field!r} was {actual!r} (expected {cond.expected_value!r})",
    )


def evaluate_conditions(
    conditions: Sequence[StepCondition],
    *,
    followup_lookup: Callable[[Any], Any] | None = None,
    target: Target | None = None,
) -> DependencyCheckResult:
    """Evaluate all ``conditions`` with AND semantics; terminal failure takes precedence."""
    if not conditions:
        return DependencyCheckResult(True)
    first_waiting: DependencyCheckResult | None = None
    for cond in conditions:
        result = evaluate_condition(cond, followup_lookup=followup_lookup, target=target)
        if not result.satisfied:
            if result.terminal_failure:
                return result
            if first_waiting is None:
                first_waiting = result
    if first_waiting is not None:
        return first_waiting
    return DependencyCheckResult(True, False, "All dependency conditions satisfied")


def detect_dependency_cycle(
    item_id: str | int,
    depends_on_ids: Sequence[str | int],
    edges: Mapping[str | int, Sequence[str | int]],
) -> bool:
    """Return True if adding ``item_id -> depends_on_ids`` introduces a dependency cycle."""
    origin = str(item_id)
    normalized_deps = [str(dep) for dep in depends_on_ids]
    if origin in normalized_deps:
        return True
    graph: dict[str, list[str]] = {}
    for src, targets in edges.items():
        graph[str(src)] = [str(dst) for dst in targets]
    stack = list(normalized_deps)
    visited: set[str] = set()
    while stack:
        node = stack.pop()
        if node == origin:
            return True
        if node in visited:
            continue
        visited.add(node)
        stack.extend(graph.get(node, ()))
    return False
