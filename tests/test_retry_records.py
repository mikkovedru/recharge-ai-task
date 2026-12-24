"""Tests for durable retry records and failure classification (Review item 2.11)."""

from __future__ import annotations

from contextlib import closing
from dataclasses import replace
from pathlib import Path

import pytest

from recharge_ai_task import followup_queue, google_ai, opencode, session_catalog, target_delivery, watch
from recharge_ai_task.domain.outcomes import DeliveryOutcome
from recharge_ai_task.domain.timeouts import BackoffPolicy
from recharge_ai_task.storage import (
    FailureCategory,
    RetryStore,
    SCHEMA_VERSION,
    classify_failure,
    make_failure_id,
    open_recharge_db,
)
from recharge_ai_task.targets import Target


def _cfg(tmp_path: Path, monkeypatch) -> Path:
    cfg = tmp_path / "cfg"
    monkeypatch.setenv("RECHARGE_AI_TASK_CONFIG_DIR", str(cfg))
    return cfg


@pytest.mark.parametrize(
    "detail,expected_category,expected_hint",
    [
        ("Quota exceeded; try again in 45 seconds", FailureCategory.QUOTA, 45.0),
        ("HTTP 429 rate limit reached. Retry after 2 minutes.", FailureCategory.RATE_LIMIT, 120.0),
        ("Connection reset by peer during request", FailureCategory.NETWORK, None),
        ("HTTP 401 unauthorized: invalid api key", FailureCategory.AUTH, None),
        ("Service temporarily busy", FailureCategory.TRANSIENT, None),
        ("Opaque failure", FailureCategory.UNKNOWN, None),
    ],
)
def test_classify_failure_and_extract_retry_hint(
    detail: str,
    expected_category: FailureCategory,
    expected_hint: float | None,
) -> None:
    cat, hint = classify_failure(detail)
    assert cat is expected_category
    assert hint == expected_hint


def test_schema_v3_creates_retry_records_table(tmp_path: Path, monkeypatch) -> None:
    _cfg(tmp_path, monkeypatch)
    with closing(open_recharge_db()) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        migrations = {row[0] for row in conn.execute("SELECT name FROM schema_migrations").fetchall()}
        assert "0004_retry_records" in migrations
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        assert "retry_records" in tables


def test_exponential_backoff_survives_restart_and_resets_on_new_failure_id(
    tmp_path: Path, monkeypatch
) -> None:
    _cfg(tmp_path, monkeypatch)
    backoff = BackoffPolicy(base_seconds=5.0, max_seconds=60.0, multiplier=2.0)
    fid1 = make_failure_id("gemini:s:1", last_active_at=100.0, error_signature="gemini:quota")
    fid2 = make_failure_id("gemini:s:1", last_active_at=200.0, error_signature="gemini:quota")
    assert fid1 != fid2

    store = RetryStore()
    assert store.is_eligible("gemini:s:1", failure_id=fid1, now=1000.0)[0] is True

    r1 = store.record_attempt(
        "gemini:s:1",
        provider="gemini",
        profile="/p",
        failure_id=fid1,
        outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
        detail="Connection timed out",
        backoff=backoff,
        now=1000.0,
    )
    assert r1.attempt_count == 1
    assert r1.eligible is True
    assert r1.failure_category is FailureCategory.NETWORK
    assert r1.next_attempt_at == 1005.0

    # Re-instantiate store to simulate worker restart.
    restarted = RetryStore()
    allowed, reason = restarted.is_eligible("gemini:s:1", failure_id=fid1, now=1004.0)
    assert allowed is False and "backoff" in reason
    assert restarted.is_eligible("gemini:s:1", failure_id=fid1, now=1005.0)[0] is True

    r2 = restarted.record_attempt(
        "gemini:s:1",
        provider="gemini",
        profile="/p",
        failure_id=fid1,
        outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
        detail="Connection timed out",
        backoff=backoff,
        now=1005.0,
    )
    assert r2.attempt_count == 2
    assert r2.next_attempt_at == 1015.0  # +10s (5 * 2^1)

    # Provider retry hint overrides default exponential delay.
    r3 = restarted.record_attempt(
        "gemini:s:1",
        provider="gemini",
        profile="/p",
        failure_id=fid1,
        outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
        detail="Rate limit exceeded; retry after 30 seconds",
        backoff=backoff,
        now=1020.0,
    )
    assert r3.attempt_count == 3
    assert r3.provider_retry_hint == 30.0
    assert r3.next_attempt_at == 1050.0

    # A new failure_id resets attempt count and becomes immediately eligible.
    assert restarted.is_eligible("gemini:s:1", failure_id=fid2, now=1021.0)[0] is True
    r_new = restarted.record_attempt(
        "gemini:s:1",
        provider="gemini",
        profile="/p",
        failure_id=fid2,
        outcome=DeliveryOutcome.TEMPORARILY_WITHHELD,
        detail="temporarily busy",
        backoff=backoff,
        now=1021.0,
    )
    assert r_new.attempt_count == 1
    assert r_new.next_attempt_at == 1026.0

    assert len(restarted.list_records(provider="gemini")) == 1
    restarted.clear("gemini:s:1")
    assert restarted.get("gemini:s:1") is None


@pytest.mark.parametrize(
    "outcome,detail",
    [
        (DeliveryOutcome.TEMPORARILY_WITHHELD, "401 unauthorized: please login"),
        (DeliveryOutcome.PERMANENTLY_REJECTED, "Invalid session"),
        (DeliveryOutcome.UNCERTAIN, "Lost acknowledgement"),
        (DeliveryOutcome.ACCEPTED, "Accepted"),
    ],
)
def test_auth_permanent_uncertain_and_accepted_stop_automatic_retries(
    tmp_path: Path,
    monkeypatch,
    outcome: DeliveryOutcome,
    detail: str,
) -> None:
    _cfg(tmp_path, monkeypatch)
    store = RetryStore()
    rec = store.record_attempt(
        "opencode:s:1",
        provider="opencode",
        failure_id="fid-1",
        outcome=outcome,
        detail=detail,
        now=100.0,
    )
    assert rec.eligible is False
    allowed, reason = store.is_eligible("opencode:s:1", failure_id="fid-1", now=99999.0)
    assert allowed is False and "ineligible" in reason


@pytest.mark.parametrize("provider", ["opencode", "gemini"])
def test_noquota_watch_persists_retry_backoff_and_auth_stop_across_restarts(
    tmp_path: Path, monkeypatch, provider: str
) -> None:
    _cfg(tmp_path, monkeypatch)
    target = Target(
        "session",
        "chat-1",
        "Quota Chat",
        provider=provider,
        instance=str(tmp_path),
        cwd=str(tmp_path),
        task_status="Error",
        last_active_at=100.0,
        send_prompt=True,
        send_goal=False,
    )
    fresh = replace(target, send_prompt=None, send_goal=None)
    monkeypatch.setattr(session_catalog, "validate_session", lambda *_: fresh)
    monkeypatch.setattr(session_catalog, "quota_profile_matches", lambda *_: True)
    monkeypatch.setattr(opencode, "session_limit_state", lambda *_: "quota")
    monkeypatch.setattr(google_ai, "gemini_session_limit_state", lambda *_: "quota")
    monkeypatch.setattr(followup_queue, "process_followups", lambda *_, **__: [])

    clock = [500.0]
    monkeypatch.setattr(watch.time, "time", lambda: clock[0])

    outcomes = [
        target_delivery.DeliveryResult(target, detail="connection reset", outcome=DeliveryOutcome.TEMPORARILY_WITHHELD),
        target_delivery.DeliveryResult(target, detail="401 unauthorized: login required", outcome=DeliveryOutcome.TEMPORARILY_WITHHELD),
    ]
    calls: list[float] = []

    def fake_send(targets, _msg, **_kw):
        calls.append(clock[0])
        return [outcomes.pop(0)]

    monkeypatch.setattr(watch, "send_signals", fake_send)

    def run_worker():
        class OneTick:
            done = False
            def is_set(self): return self.done
            def wait(self, _): self.done = True
        cfg = watch.WatchConfig(provider=provider, desktop_targets=(target,), grace_seconds=0)
        assert watch.run_desktop_watch(cfg, OneTick()) == 0

    # First run fails transiently -> records durable 5s backoff.
    run_worker()
    assert calls == [500.0]
    rec1 = RetryStore().get(target.key)
    assert rec1 is not None and rec1.attempt_count == 1 and rec1.eligible is True

    # Restarting before backoff expires does NOT re-send (even with fresh WatchState!).
    clock[0] = 502.0
    run_worker()
    assert calls == [500.0]

    # After backoff expires, retry runs and hits AUTH failure -> ineligible permanently for this incident.
    clock[0] = 506.0
    run_worker()
    assert calls == [500.0, 506.0]
    rec2 = RetryStore().get(target.key)
    assert rec2 is not None and rec2.attempt_count == 2 and rec2.eligible is False
    assert rec2.failure_category is FailureCategory.AUTH

    clock[0] = 9999.0
    run_worker()
    assert calls == [500.0, 506.0]
