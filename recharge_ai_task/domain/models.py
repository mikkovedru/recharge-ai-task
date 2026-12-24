"""Separated target value objects: identity, observed snapshot, and recovery policy."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import json

from .statuses import TaskStatus, parse_task_status, status_label


@dataclass(frozen=True)
class SessionIdentity:
    """Stable identity for a target chat, session, window, or queued new chat."""

    provider: str = "codex"
    kind: str = ""
    id: str = ""
    instance: str = ""
    tracking_key: str = ""

    @property
    def key(self) -> str:
        if self.tracking_key:
            return self.tracking_key
        identity = [self.kind, self.instance, self.id]
        if self.provider != "codex":
            identity.insert(0, self.provider)
        return json.dumps(identity, separators=(",", ":"))

    def to_dict(self) -> dict[str, str]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> SessionIdentity:
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})


@dataclass(frozen=True)
class SessionSnapshot:
    """Observed runtime and catalog metadata for a target, excluding user preferences."""

    identity: SessionIdentity
    title: str = ""
    pid: int | None = None
    endpoint: str = ""
    deeplink: str = ""
    cwd: str = ""
    status: str = ""
    owner_id: str = ""
    desktop_available: bool | None = None
    routing_error: str = ""
    task_status: str = status_label(TaskStatus.UNAVAILABLE)
    goal_status: str = status_label(TaskStatus.UNAVAILABLE)
    project_name: str = ""
    workspace_name: str = ""
    last_active_at: float | None = None
    new_chat: dict | None = None

    @property
    def parsed_task_status(self) -> TaskStatus:
        return parse_task_status(self.task_status)

    @property
    def parsed_goal_status(self) -> TaskStatus:
        return parse_task_status(self.goal_status)


@dataclass(frozen=True)
class RecoveryPolicy:
    """User-configured delivery actions, prompt overrides, and per-target allowances."""

    # None marks legacy selections; the GUI persists explicit booleans.
    send_prompt: bool | None = None
    send_goal: bool | None = None
    custom_prompt: str | None = None
    custom_prompt_once: str = ""
    # None inherits the global default; -1 explicitly allows unlimited sends.
    prompt_limit: int | None = None
    goal_limit: int | None = None

    def signal_actions(self, identity: SessionIdentity, legacy_goal: bool = False) -> tuple[bool, bool]:
        from ..provider_registry import get_provider_adapter
        from .errors import UnsupportedCapability

        try:
            goal_supported = get_provider_adapter(identity.provider).supports_goal(identity.kind)
        except UnsupportedCapability:
            goal_supported = False
        default_goal = legacy_goal and identity.kind in ("thread", "session")
        return (
            True if self.send_prompt is None else self.send_prompt,
            (default_goal if self.send_goal is None else self.send_goal) if goal_supported else False,
        )

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict) -> RecoveryPolicy:
        return cls(**{key: value[key] for key in cls.__dataclass_fields__ if key in value})

    def is_default(self) -> bool:
        return self == RecoveryPolicy()
