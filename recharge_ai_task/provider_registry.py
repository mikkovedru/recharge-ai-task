"""Central provider adapter protocol, capabilities, registry, and permission contract."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Callable, Protocol, runtime_checkable

from .config import PROVIDER_LABELS
from .domain.errors import DefinitiveRejection, UnsupportedCapability

DEFAULT_FORBIDDEN_PERMISSION_FLAGS: tuple[str, ...] = (
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--yolo",
    "--dangerously-bypass-approvals-and-sandbox",
    "bypassPermissions",
)

_PROMPT_VALUE_FLAGS = frozenset({"-p", "--prompt", "-i", "--print"})
_PROMPT_PREFIX_FLAGS = ("--print=", "-i=", "--prompt=", "-p=")
_PERMISSION_MODE_FLAGS = frozenset({"--permission-mode", "--approval-mode"})


@dataclass(frozen=True)
class ProviderCapabilities:
    """Declarative feature flags reflecting real provider support in Recharge."""

    shared_quota: bool
    native_goals: bool
    native_queue: bool
    native_queue_cancellation: bool
    headless_delivery: bool
    desktop_delivery: bool
    terminal_wrapper: bool
    multiple_profiles: bool
    quota_ping: bool
    new_chat_model_selection: bool
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class PermissionControlContract:
    """Safety contract preventing permission escalation in provider invocations."""

    reject_interactive_permission_prompts: bool = True
    forbidden_cli_flags: tuple[str, ...] = DEFAULT_FORBIDDEN_PERMISSION_FLAGS

    def assert_safe_command(self, argv: Sequence[str]) -> None:
        """Reject forbidden permission-bypass CLI flags while ignoring prompt payloads."""
        if isinstance(argv, (str, bytes)):
            raise DefinitiveRejection("Provider command arguments must be a sequence of tokens")
        forbidden = {flag.lower() for flag in self.forbidden_cli_flags}
        skip_next = False
        tokens = argv[1:] if len(argv) > 1 else ()
        for index, token in enumerate(tokens):
            if not isinstance(token, str):
                continue
            if skip_next:
                skip_next = False
                continue
            if token == "--":
                break
            if token in _PROMPT_VALUE_FLAGS:
                skip_next = True
                continue
            if token.startswith(_PROMPT_PREFIX_FLAGS):
                continue
            lowered = token.lower()
            if lowered in forbidden:
                raise DefinitiveRejection(
                    f"Refusing to run provider command with forbidden permission flag: {token}"
                )
            if "=" in lowered:
                name, value = lowered.split("=", 1)
                if (
                    name in forbidden
                    or value in forbidden
                    or (name in _PERMISSION_MODE_FLAGS and value in {"bypasspermissions", "yolo"})
                ):
                    raise DefinitiveRejection(
                        f"Refusing to run provider command with forbidden permission flag: {token}"
                    )
            elif lowered in _PERMISSION_MODE_FLAGS and index + 1 < len(tokens):
                next_val = str(tokens[index + 1]).lower()
                if next_val in forbidden or next_val in {"bypasspermissions", "yolo"}:
                    raise DefinitiveRejection(
                        f"Refusing to run provider command with forbidden permission flag: {token} {tokens[index + 1]}"
                    )


DEFAULT_PERMISSION_CONTRACT = PermissionControlContract()


@runtime_checkable
class ProviderAdapter(Protocol):
    """Uniform metadata and safety interface for a supported AI provider."""

    name: str
    display_name: str
    capabilities: ProviderCapabilities
    permission_contract: PermissionControlContract

    def discover_executable(self, configured_path: str = "") -> str | None: ...

    def supports_goal(self, target_kind: str) -> bool: ...

    def supports_followup_queue(self, target_kind: str) -> bool: ...

    def build_delivery_mode(self, target_kind: str) -> str: ...


@dataclass(frozen=True)
class _StaticProviderAdapter:
    name: str
    display_name: str
    capabilities: ProviderCapabilities
    _discover: Callable[[str | None], str | None]
    _goal_kinds: frozenset[str] = frozenset()
    _queue_kinds: frozenset[str] = frozenset()
    permission_contract: PermissionControlContract = DEFAULT_PERMISSION_CONTRACT

    def discover_executable(self, configured_path: str = "") -> str | None:
        try:
            return self._discover(configured_path or None)
        except FileNotFoundError:
            return None

    def supports_goal(self, target_kind: str) -> bool:
        return self.capabilities.native_goals and target_kind in self._goal_kinds

    def supports_followup_queue(self, target_kind: str) -> bool:
        return target_kind in self._queue_kinds

    def build_delivery_mode(self, target_kind: str) -> str:
        if target_kind == "window":
            return "window" if self.capabilities.desktop_delivery else "unsupported"
        if target_kind == "thread":
            return "desktop_ipc" if self.name == "codex" else "unsupported"
        if target_kind == "session":
            if self.capabilities.headless_delivery:
                return "headless"
            if self.capabilities.desktop_delivery:
                return "desktop_ipc"
            return "unsupported"
        if target_kind == "new_chat":
            return "queued_new_chat"
        return "unsupported"


def _discover_codex(path: str | None) -> str | None:
    from .quota import discover_codex
    return discover_codex(path)


def _discover_claude(path: str | None) -> str | None:
    from .claude import discover_claude
    return discover_claude(path)


def _discover_muse(path: str | None) -> str | None:
    from .muse import discover_muse
    return discover_muse(path)


def _discover_gemini(path: str | None) -> str | None:
    from .google_ai import discover_google_cli
    return discover_google_cli("gemini", path)


def _discover_antigravity(path: str | None) -> str | None:
    from .google_ai import discover_google_cli
    return discover_google_cli("antigravity", path)


def _discover_opencode(path: str | None) -> str | None:
    from .opencode import discover_opencode
    return discover_opencode(path)


_ADAPTERS: dict[str, ProviderAdapter] = {
    "codex": _StaticProviderAdapter(
        name="codex",
        display_name=PROVIDER_LABELS["codex"],
        capabilities=ProviderCapabilities(
            shared_quota=True,
            native_goals=True,
            native_queue=True,
            native_queue_cancellation=False,
            headless_delivery=False,
            desktop_delivery=True,
            terminal_wrapper=True,
            multiple_profiles=True,
            quota_ping=True,
            new_chat_model_selection=True,
            notes=(
                "Uses Codex desktop IPC for thread delivery and native Goals; no headless session resume.",
                "Supports native thread/queue/add while a turn is active, without native queue cancellation.",
                "Supports multiple independent CODEX_HOME profiles.",
            ),
        ),
        _discover=_discover_codex,
        _goal_kinds=frozenset({"thread", "new_chat"}),
        _queue_kinds=frozenset({"thread", "new_chat"}),
    ),
    "claude": _StaticProviderAdapter(
        name="claude",
        display_name=PROVIDER_LABELS["claude"],
        capabilities=ProviderCapabilities(
            shared_quota=True,
            native_goals=False,
            native_queue=False,
            native_queue_cancellation=False,
            headless_delivery=True,
            desktop_delivery=True,
            terminal_wrapper=True,
            multiple_profiles=False,
            quota_ping=True,
            new_chat_model_selection=True,
            notes=(
                "No native Goals or native follow-up queue; Recharge watches idle sessions for queued messages.",
                "Model selection uses aliases or manually entered model IDs; no CLI model-listing command.",
            ),
        ),
        _discover=_discover_claude,
        _queue_kinds=frozenset({"session"}),
    ),
    "muse": _StaticProviderAdapter(
        name="muse",
        display_name=PROVIDER_LABELS["muse"],
        capabilities=ProviderCapabilities(
            shared_quota=True,
            native_goals=False,
            native_queue=False,
            native_queue_cancellation=False,
            headless_delivery=True,
            desktop_delivery=False,
            terminal_wrapper=True,
            multiple_profiles=False,
            quota_ping=True,
            new_chat_model_selection=True,
            notes=(
                "No native Goals, desktop window delivery, or native follow-up queue.",
                "Model listing requires Muse sign-in; manual model IDs still work.",
            ),
        ),
        _discover=_discover_muse,
        _queue_kinds=frozenset({"session"}),
    ),
    "gemini": _StaticProviderAdapter(
        name="gemini",
        display_name=PROVIDER_LABELS["gemini"],
        capabilities=ProviderCapabilities(
            shared_quota=False,
            native_goals=False,
            native_queue=False,
            native_queue_cancellation=False,
            headless_delivery=True,
            desktop_delivery=False,
            terminal_wrapper=True,
            multiple_profiles=False,
            quota_ping=False,
            new_chat_model_selection=True,
            notes=(
                "No shared quota API; monitoring resumes only quota/rate-limit-stopped sessions after grace.",
                "No native Goals, desktop window delivery, or CLI effort/thinking flag.",
            ),
        ),
        _discover=_discover_gemini,
        _queue_kinds=frozenset({"session"}),
    ),
    "antigravity": _StaticProviderAdapter(
        name="antigravity",
        display_name=PROVIDER_LABELS["antigravity"],
        capabilities=ProviderCapabilities(
            shared_quota=True,
            native_goals=True,
            native_queue=False,
            native_queue_cancellation=False,
            headless_delivery=True,
            desktop_delivery=True,
            terminal_wrapper=True,
            multiple_profiles=False,
            quota_ping=True,
            new_chat_model_selection=True,
            notes=(
                "Supports /goal state detection and continuation for CLI and Desktop sessions, without native follow-up queue RPC.",
                "Interactive ACP permission prompts are always declined without escalating privileges.",
            ),
        ),
        _discover=_discover_antigravity,
        _goal_kinds=frozenset({"session", "new_chat"}),
        _queue_kinds=frozenset({"session", "new_chat"}),
    ),
    "opencode": _StaticProviderAdapter(
        name="opencode",
        display_name=PROVIDER_LABELS["opencode"],
        capabilities=ProviderCapabilities(
            shared_quota=False,
            native_goals=False,
            native_queue=False,
            native_queue_cancellation=False,
            headless_delivery=True,
            desktop_delivery=False,
            terminal_wrapper=True,
            multiple_profiles=False,
            quota_ping=False,
            new_chat_model_selection=True,
            notes=(
                "No shared quota API; monitoring resumes only quota/rate-limit-stopped sessions after grace.",
                "No native Goals, desktop window delivery, or native follow-up queue.",
            ),
        ),
        _discover=_discover_opencode,
        _queue_kinds=frozenset({"session"}),
    ),
}

PROVIDER_REGISTRY: Mapping[str, ProviderAdapter] = MappingProxyType(_ADAPTERS)


def get_provider_adapter(provider: str) -> ProviderAdapter:
    """Return the registered adapter for ``provider`` or raise ``UnsupportedCapability``."""
    adapter = PROVIDER_REGISTRY.get(provider)
    if adapter is None:
        raise UnsupportedCapability(f"Unknown AI provider: {provider}")
    return adapter


def provider_capabilities(provider: str) -> ProviderCapabilities:
    """Return capability metadata for ``provider``."""
    return get_provider_adapter(provider).capabilities


def providers_with_capability(capability: str) -> tuple[str, ...]:
    """Return registered provider names whose named boolean capability flag is True."""
    if capability not in ProviderCapabilities.__dataclass_fields__:
        raise ValueError(f"Unknown provider capability: {capability}")
    return tuple(
        name
        for name, adapter in PROVIDER_REGISTRY.items()
        if bool(getattr(adapter.capabilities, capability))
    )


def assert_safe_provider_command(provider: str, argv: Sequence[str]) -> None:
    """Validate ``argv`` against the provider's permission-control safety contract."""
    get_provider_adapter(provider).permission_contract.assert_safe_command(argv)
