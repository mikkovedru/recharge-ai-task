"""Unit tests for centralized TimeoutPolicy, BackoffPolicy, and module defaults."""
from __future__ import annotations

import inspect
import math

import pytest

from recharge_ai_task import codex_ipc, new_chat, quota, session_delivery, tray_control
from recharge_ai_task.domain import (
    CODEX_IPC_TIMEOUTS,
    DEFAULT_BACKOFF,
    DEFAULT_TIMEOUTS,
    HEADLESS_SESSION_TIMEOUTS,
    QUOTA_PROBE_TIMEOUTS,
    BackoffPolicy,
    TimeoutPolicy,
)


def test_timeout_policy_defaults_and_transforms():
    assert DEFAULT_TIMEOUTS == TimeoutPolicy(
        connection=5.0,
        initialization=10.0,
        admission=15.0,
        completion=30.0,
        verification=10.0,
        shutdown=2.0,
    )
    doubled = DEFAULT_TIMEOUTS.scaled(2)
    assert doubled.connection == 10.0
    assert doubled.completion == 60.0
    assert doubled.shutdown == 4.0

    overridden = DEFAULT_TIMEOUTS.with_overrides(admission=25, shutdown=1.5)
    assert overridden.admission == 25.0
    assert overridden.shutdown == 1.5
    assert overridden.connection == DEFAULT_TIMEOUTS.connection


@pytest.mark.parametrize("bad", [0, -1, -0.5, math.nan, math.inf, -math.inf, True, "5"])
def test_timeout_policy_rejects_invalid_values(bad):
    with pytest.raises(ValueError):
        TimeoutPolicy(connection=bad)
    with pytest.raises(ValueError):
        DEFAULT_TIMEOUTS.scaled(bad)


def test_backoff_policy_progression_hints_and_validation():
    assert DEFAULT_BACKOFF == BackoffPolicy(base_seconds=5.0, max_seconds=300.0, multiplier=2.0)
    assert DEFAULT_BACKOFF.delay_for(0) == 5.0
    assert DEFAULT_BACKOFF.delay_for(1) == 10.0
    assert DEFAULT_BACKOFF.delay_for(2) == 20.0
    assert DEFAULT_BACKOFF.delay_for(20) == 300.0
    assert DEFAULT_BACKOFF.delay_for(10000) == 300.0

    assert DEFAULT_BACKOFF.delay_for(0, hint_seconds=42.0) == 42.0
    assert DEFAULT_BACKOFF.delay_for(0, hint_seconds=999.0) == 300.0
    for ignored_hint in (0, -5, math.nan, math.inf, True):
        assert DEFAULT_BACKOFF.delay_for(1, hint_seconds=ignored_hint) == 10.0

    with pytest.raises(ValueError):
        BackoffPolicy(base_seconds=10.0, max_seconds=5.0)
    with pytest.raises(ValueError):
        BackoffPolicy(multiplier=0.5)
    for bad_attempt in (-1, True, 1.5):
        with pytest.raises(ValueError):
            DEFAULT_BACKOFF.delay_for(bad_attempt)


def test_transport_and_delivery_defaults_match_central_policies():
    assert inspect.signature(codex_ipc.DesktopIPC.__init__).parameters["timeout"].default == CODEX_IPC_TIMEOUTS.initialization
    assert inspect.signature(quota._rpc).parameters["timeout"].default == QUOTA_PROBE_TIMEOUTS.initialization
    assert inspect.signature(quota.fetch_quota).parameters["timeout"].default == QUOTA_PROBE_TIMEOUTS.initialization
    assert inspect.signature(session_delivery._continue_antigravity_acp).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.admission
    assert inspect.signature(session_delivery._deliver_antigravity_desktop).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.admission
    assert inspect.signature(session_delivery._send_and_verify_antigravity_window).parameters["verify_timeout"].default == HEADLESS_SESSION_TIMEOUTS.verification
    assert inspect.signature(session_delivery.deliver_antigravity_window).parameters["verify_timeout"].default == HEADLESS_SESSION_TIMEOUTS.verification
    assert inspect.signature(session_delivery._opencode_wait_recorded).parameters["seconds"].default == HEADLESS_SESSION_TIMEOUTS.initialization
    assert inspect.signature(session_delivery._continue_opencode).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.completion
    assert inspect.signature(session_delivery._continue_gemini).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.completion
    assert inspect.signature(new_chat._create_antigravity).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.admission
    assert inspect.signature(new_chat._create_opencode).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.completion
    assert inspect.signature(new_chat._create_gemini).parameters["timeout"].default == HEADLESS_SESSION_TIMEOUTS.completion
    assert inspect.signature(tray_control.request).parameters["timeout"].default == CODEX_IPC_TIMEOUTS.shutdown
