"""Unit tests for ProviderAdapter protocol, capabilities, registry, and permission contracts."""
from __future__ import annotations

import pytest

from recharge_ai_task import followup_queue, session_delivery
from recharge_ai_task.config import PROVIDERS
from recharge_ai_task.domain import DefinitiveRejection, UnsupportedCapability
from recharge_ai_task.provider_registry import (
    PROVIDER_REGISTRY,
    ProviderAdapter,
    ProviderCapabilities,
    assert_safe_provider_command,
    get_provider_adapter,
    provider_capabilities,
    providers_with_capability,
)
from recharge_ai_task.targets import Target


def test_registry_matches_config_providers_and_protocol():
    assert tuple(PROVIDER_REGISTRY.keys()) == PROVIDERS
    for name, adapter in PROVIDER_REGISTRY.items():
        assert isinstance(adapter, ProviderAdapter)
        assert adapter.name == name
        assert adapter.display_name
        assert adapter.permission_contract.reject_interactive_permission_prompts is True
        assert adapter.capabilities.notes


def test_provider_capability_matrix():
    expected = {
        "codex": dict(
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
        ),
        "claude": dict(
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
        ),
        "muse": dict(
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
        ),
        "gemini": dict(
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
        ),
        "antigravity": dict(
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
        ),
        "opencode": dict(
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
        ),
    }
    for name, flags in expected.items():
        caps = provider_capabilities(name)
        assert isinstance(caps, ProviderCapabilities)
        for field_name, flag_value in flags.items():
            assert getattr(caps, field_name) is flag_value, (name, field_name)

    assert providers_with_capability("native_goals") == ("codex", "antigravity")
    assert providers_with_capability("native_queue") == ("codex",)
    assert providers_with_capability("native_queue_cancellation") == ()
    assert providers_with_capability("multiple_profiles") == ("codex",)
    assert providers_with_capability("shared_quota") == ("codex", "claude", "muse", "antigravity")
    assert providers_with_capability("desktop_delivery") == ("codex", "claude", "antigravity")

    with pytest.raises(ValueError):
        providers_with_capability("nonexistent_flag")


def test_unknown_provider_raises_unsupported_capability():
    with pytest.raises(UnsupportedCapability):
        get_provider_adapter("unknown")
    with pytest.raises(UnsupportedCapability):
        provider_capabilities("unknown")


@pytest.mark.parametrize(
    "argv",
    [
        ["claude", "--dangerously-skip-permissions", "-p", "hi"],
        ["claude", "--allow-dangerously-skip-permissions"],
        ["gemini", "--yolo", "-p", "hi"],
        ["codex", "--dangerously-bypass-approvals-and-sandbox"],
        ["claude", "--permission-mode=bypassPermissions"],
        ["claude", "--permission-mode", "bypassPermissions"],
        ["gemini", "--approval-mode=yolo"],
        ["gemini", "--approval-mode", "yolo"],
    ],
)
def test_assert_safe_provider_command_blocks_forbidden_flags(argv):
    with pytest.raises(DefinitiveRejection):
        assert_safe_provider_command(argv[0], argv)


@pytest.mark.parametrize(
    ("provider", "argv"),
    [
        ("claude", ["claude", "--resume", "abc", "--output-format", "stream-json"]),
        ("claude", ["claude", "--resume", "abc", "-p", "explain --dangerously-skip-permissions"]),
        ("opencode", ["opencode", "run", "--session", "s1", "--", "avoid", "--yolo"]),
        ("antigravity", ["agy", "--print=do not use bypassPermissions"]),
        ("gemini", ["gemini", "--model", "pro", "--output-format", "stream-json", "-p", "hello"]),
    ],
)
def test_assert_safe_provider_command_allows_safe_commands_and_payloads(provider, argv):
    assert_safe_provider_command(provider, argv)


def test_antigravity_acp_permission_prompt_is_declined():
    reply = session_delivery._acp_permission_response(
        9,
        {"options": [{"kind": "allow_always", "optionId": "a"}, {"kind": "reject_once", "optionId": "r"}]},
    )
    assert reply == {"jsonrpc": "2.0", "id": 9, "result": {"outcome": {"outcome": "selected", "optionId": "r"}}}
    fallback = session_delivery._acp_permission_response(10, {"options": []})
    assert fallback == {"jsonrpc": "2.0", "id": 10, "result": {"outcome": {"outcome": "cancelled"}}}


def test_signal_actions_and_queue_capability_match_registry():
    assert Target("thread", "1", "C", provider="codex", send_goal=True).signal_actions() == (True, True)
    assert Target("window", "1", "C", provider="codex", send_goal=True).signal_actions() == (True, False)
    assert Target("session", "1", "A", provider="antigravity", send_goal=True).signal_actions() == (True, True)
    assert Target("new_chat", "1", "A", provider="antigravity", send_goal=True).signal_actions() == (True, True)
    assert Target("window", "1", "A", provider="antigravity", send_goal=True).signal_actions() == (True, False)
    assert Target("session", "1", "Cl", provider="claude", send_goal=True).signal_actions() == (True, False)
    assert Target("session", "1", "M", provider="unknown", send_goal=True).signal_actions() == (True, False)

    for provider in PROVIDERS:
        kind = "thread" if provider == "codex" else "session"
        target = Target(kind, "1", provider, provider=provider)
        qcap = followup_queue.provider_queue_capability(target)
        caps = provider_capabilities(provider)
        assert qcap.supported is True
        assert qcap.native_messages is caps.native_queue
        assert qcap.native_goals is False
        assert qcap.supports_goal is caps.native_goals

        new_chat = Target("new_chat", "1", provider, provider=provider)
        assert followup_queue.provider_queue_capability(new_chat).supported is get_provider_adapter(provider).supports_followup_queue("new_chat")
        assert get_provider_adapter(provider).build_delivery_mode(kind) in {"desktop_ipc", "headless"}
