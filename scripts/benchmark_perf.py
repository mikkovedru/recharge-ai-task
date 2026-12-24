#!/usr/bin/env python3
"""Reproducible performance regression benchmark harness for Recharge AI-task.

All fixtures are deterministic and synthetic inside temporary directories with
no network calls, no real provider accounts, and no host side effects.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import tracemalloc
from typing import Any, Callable
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from recharge_ai_task import delivery_policy, followup_queue, session_catalog, tray_control
from recharge_ai_task.config import AppConfig
from recharge_ai_task.pings import PingConfig, PingStore
from recharge_ai_task.targets import Target

_FIXED_EPOCH = 1_760_000_000.0
_FIXED_MS = int(_FIXED_EPOCH * 1000)


@dataclass(frozen=True)
class Scale:
    opencode_sessions: int = 50
    opencode_messages: int = 10_000
    opencode_validate_count: int = 10
    sqlite_cycles: int = 200
    sqlite_targets: int = 20
    sqlite_attempts_per_target: int = 5
    sqlite_followups_per_target: int = 2
    sqlite_pings: int = 10
    norm_targets: int = 200
    ipc_targets: int = 20
    ipc_prompt_chars: int = 4_000
    inventory_sessions: int = 1_000
    inventory_projects: int = 10
    followup_targets: int = 20
    followup_items: int = 100


DEFAULT_SCALE = Scale()
FAST_SCALE = Scale(
    opencode_sessions=10,
    opencode_messages=200,
    opencode_validate_count=3,
    sqlite_cycles=10,
    sqlite_targets=4,
    sqlite_attempts_per_target=2,
    sqlite_followups_per_target=1,
    sqlite_pings=3,
    norm_targets=12,
    ipc_targets=20,
    ipc_prompt_chars=4_000,
    inventory_sessions=30,
    inventory_projects=3,
    followup_targets=4,
    followup_items=12,
)

# Generous sanity ceilings for --check (catch severe regressions without CI flakiness).
SANITY_BUDGETS: dict[str, dict[str, Any]] = {
    "opencode_single_session_validation": {"max_p50_ms": 5_000.0},
    "sqlite_repeated_init_and_read": {"max_p50_ms": 10_000.0},
    "target_normalization_200": {"max_p50_ms": 10_000.0},
    "tray_status_ipc_large_prompts": {"max_p50_ms": 2_000.0, "require_ok": True},
    "session_inventory_cache_1000": {"max_p50_ms": 10_000.0},
    "followup_queue_100": {"max_p50_ms": 10_000.0},
}


@dataclass
class BenchmarkResult:
    name: str
    iterations: int
    p50_ms: float
    p99_ms: float
    min_ms: float
    max_ms: float
    ok: bool = True
    error: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "iterations": self.iterations,
            "p50_ms": round(self.p50_ms, 3),
            "p99_ms": round(self.p99_ms, 3),
            "min_ms": round(self.min_ms, 3),
            "max_ms": round(self.max_ms, 3),
            "ok": self.ok,
            "error": self.error,
            "extra": self.extra,
        }


def _percentile(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    if len(ordered) == 1:
        return ordered[0]
    pos = (len(ordered) - 1) * (pct / 100.0)
    low = int(pos)
    high = min(low + 1, len(ordered) - 1)
    frac = pos - low
    return ordered[low] * (1.0 - frac) + ordered[high] * frac


def _make_result(
    name: str,
    samples_ms: list[float],
    *,
    ok: bool = True,
    error: str = "",
    extra: dict[str, Any] | None = None,
) -> BenchmarkResult:
    return BenchmarkResult(
        name=name,
        iterations=len(samples_ms),
        p50_ms=_percentile(samples_ms, 50.0),
        p99_ms=_percentile(samples_ms, 99.0),
        min_ms=min(samples_ms) if samples_ms else 0.0,
        max_ms=max(samples_ms) if samples_ms else 0.0,
        ok=ok,
        error=error,
        extra=extra or {},
    )


def _det_uuid(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"recharge-ai-task-bench:{label}"))


@contextmanager
def _isolated_env(env_updates: dict[str, str]):
    previous = {key: os.environ.get(key) for key in env_updates}
    for key, value in env_updates.items():
        os.environ[key] = value
    try:
        yield
    finally:
        for key, old in previous.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old


@contextmanager
def _saved_session_cache():
    snapshot = dict(session_catalog._cache)
    try:
        yield
    finally:
        session_catalog._cache.clear()
        session_catalog._cache.update(snapshot)


def _write_claude_transcript(path: Path, session_id: str, cwd: str, index: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    ts = f"2026-01-{(index % 28) + 1:02d}T12:{index % 60:02d}:00.000Z"
    records = [
        {
            "type": "user",
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": ts,
            "message": {"role": "user", "content": f"Synthetic prompt for session {index:04d}"},
        },
        {
            "type": "assistant",
            "sessionId": session_id,
            "cwd": cwd,
            "timestamp": ts,
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Acknowledged."}]},
        },
        {
            "type": "ai-title",
            "sessionId": session_id,
            "aiTitle": f"Benchmark session {index:04d}",
        },
        {
            "type": "last-prompt",
            "sessionId": session_id,
            "lastPrompt": f"Last prompt {index:04d}",
        },
    ]
    path.write_text("".join(json.dumps(rec) + "\n" for rec in records), encoding="utf-8")


def _make_codex_target(home: Path, index: int, **extra: Any) -> Target:
    tid = f"thread-{index:04d}"
    return Target(
        kind="thread",
        id=tid,
        title=f"Codex chat {index:04d}",
        instance=str(home),
        endpoint=str(home / "ipc" / "ipc.sock"),
        cwd=f"/tmp/bench-repo-{index % 10}",
        provider="codex",
        project_name=f"bench-repo-{index % 10}",
        task_status="Idle",
        goal_status="No goal",
        **extra,
    )


def _create_opencode_db(home: Path, sessions: int, total_messages: int) -> list[str]:
    home.mkdir(parents=True, exist_ok=True)
    db_path = home / "opencode.db"
    session_ids: list[str] = []
    with sqlite3.connect(db_path) as db:
        db.execute(
            "CREATE TABLE project (id TEXT PRIMARY KEY, worktree TEXT, name TEXT, time_archived INTEGER)"
        )
        db.execute(
            """CREATE TABLE session_v2 (
                id TEXT PRIMARY KEY, project_id TEXT, parent_id TEXT,
                slug TEXT, directory TEXT, title TEXT, time_created INTEGER,
                time_updated INTEGER, time_idle INTEGER, idle_outcome TEXT,
                time_archived INTEGER
            )"""
        )
        db.execute(
            """CREATE TABLE session_message (
                id TEXT PRIMARY KEY, session_id TEXT, type TEXT,
                time_created INTEGER, data TEXT
            )"""
        )
        project_rows = [
            (f"proj-{p}", f"/tmp/opencode-proj-{p}", f"OpenCode Proj {p}", None)
            for p in range(5)
        ]
        db.executemany("INSERT INTO project VALUES (?,?,?,?)", project_rows)

        session_rows = []
        for i in range(sessions):
            sid = f"ses_{i:04d}"
            session_ids.append(sid)
            proj_idx = i % 5
            created = _FIXED_MS - (sessions - i) * 60_000
            updated = created + 30_000
            # Leave half untitled so first-user message resolution is exercised.
            title = None if i % 2 == 0 else f"OpenCode session {i:04d}"
            session_rows.append((
                sid, f"proj-{proj_idx}", None, f"slug-{i:04d}",
                f"/tmp/opencode-proj-{proj_idx}", title,
                created, updated, updated, "succeeded", None,
            ))
        db.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?,?,?,?)", session_rows)

        msg_rows = []
        for m in range(total_messages):
            sid = session_ids[m % sessions]
            created = _FIXED_MS - (total_messages - m) * 10
            payload = json.dumps({"text": f"User message {m:06d} for {sid}: check status and continue."})
            msg_rows.append((f"msg_{m:06d}", sid, "user", created, payload))
        db.executemany("INSERT INTO session_message VALUES (?,?,?,?,?)", msg_rows)
        db.commit()
    return session_ids


def bench_opencode_single_session_validation(iterations: int, scale: Scale) -> BenchmarkResult:
    with tempfile.TemporaryDirectory(prefix="rat-opencode-") as tmp:
        home = Path(tmp) / "opencode"
        session_ids = _create_opencode_db(home, scale.opencode_sessions, scale.opencode_messages)
        count = min(scale.opencode_validate_count, len(session_ids))
        step = max(1, len(session_ids) // count)
        targets_to_validate = [session_ids[(i * step) % len(session_ids)] for i in range(count)]

        def run_validate_loop() -> int:
            found = 0
            for sid in targets_to_validate:
                matches = session_catalog._read_opencode_sessions(home, session_id=sid)
                found += len(matches)
            return found

        # Warmup
        warmup_found = run_validate_loop()
        if warmup_found != count:
            raise RuntimeError(f"Expected {count} validated OpenCode sessions, got {warmup_found}")

        samples_ms: list[float] = []
        for _ in range(iterations):
            t0 = time.perf_counter()
            run_validate_loop()
            samples_ms.append((time.perf_counter() - t0) * 1000.0)

        full_samples_ms: list[float] = []
        full_count = 0
        for _ in range(max(1, min(iterations, 3))):
            t0 = time.perf_counter()
            full_count = len(session_catalog._read_opencode_sessions(home))
            full_samples_ms.append((time.perf_counter() - t0) * 1000.0)
        if full_count != scale.opencode_sessions:
            raise RuntimeError(f"Expected {scale.opencode_sessions} full sessions, got {full_count}")

        full_discovery_ms = _percentile(full_samples_ms, 50.0)
        p50 = _percentile(samples_ms, 50.0)
        return _make_result(
            "opencode_single_session_validation",
            samples_ms,
            extra={
                "sessions": scale.opencode_sessions,
                "user_messages": scale.opencode_messages,
                "validated_count": count,
                "per_session_ms": round(p50 / count, 3),
                "full_discovery_ms": round(full_discovery_ms, 3),
            },
        )


def bench_sqlite_repeated_init_and_read(iterations: int, scale: Scale) -> BenchmarkResult:
    with tempfile.TemporaryDirectory(prefix="rat-sqlite-") as tmp:
        cfg_dir = Path(tmp) / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        codex_home = Path(tmp) / "codex"
        delivery_db = cfg_dir / "recharge.sqlite"
        pings_db = cfg_dir / "recharge.sqlite"

        with _isolated_env({"RECHARGE_AI_TASK_CONFIG_DIR": str(cfg_dir)}):
            targets = [_make_codex_target(codex_home, i) for i in range(scale.sqlite_targets)]
            target_keys = [t.key for t in targets]

            ledger = delivery_policy.UsageLedger(delivery_db)
            for t in targets:
                for _ in range(scale.sqlite_attempts_per_target):
                    attempt = ledger.reserve(t.key, "prompt", None)
                    ledger.finish(attempt, "sent", "ok")

            for t in targets:
                for j in range(scale.sqlite_followups_per_target):
                    followup_queue.add_followup(t, kind="message", text=f"Follow-up {j} for {t.id}")

            ping_store = PingStore(pings_db)
            for p in range(scale.sqlite_pings):
                ping_store.save(
                    PingConfig(
                        id=f"ping-{p:02d}",
                        provider="codex",
                        label=f"Ping {p:02d}",
                        mode="auto_weekly" if p % 2 == 0 else "auto_5h",
                    )
                )

            def run_cycles() -> tuple[float, float, float]:
                ledger_t = 0.0
                followup_t = 0.0
                ping_t = 0.0
                for c in range(scale.sqlite_cycles):
                    key = target_keys[c % len(target_keys)]
                    t0 = time.perf_counter()
                    delivery_policy.UsageLedger(delivery_db).usage(key, "prompt")
                    t1 = time.perf_counter()
                    followup_queue.list_followups(key)
                    t2 = time.perf_counter()
                    PingStore(pings_db).list_pings()
                    t3 = time.perf_counter()
                    ledger_t += (t1 - t0) * 1000.0
                    followup_t += (t2 - t1) * 1000.0
                    ping_t += (t3 - t2) * 1000.0
                return ledger_t, followup_t, ping_t

            # Warmup
            run_cycles()

            samples_ms: list[float] = []
            ledger_samples: list[float] = []
            followup_samples: list[float] = []
            ping_samples: list[float] = []
            for _ in range(iterations):
                t0 = time.perf_counter()
                l_ms, f_ms, p_ms = run_cycles()
                samples_ms.append((time.perf_counter() - t0) * 1000.0)
                ledger_samples.append(l_ms)
                followup_samples.append(f_ms)
                ping_samples.append(p_ms)

            p50 = _percentile(samples_ms, 50.0)
            return _make_result(
                "sqlite_repeated_init_and_read",
                samples_ms,
                extra={
                    "cycles": scale.sqlite_cycles,
                    "per_cycle_ms": round(p50 / scale.sqlite_cycles, 3),
                    "ledger_ms": round(_percentile(ledger_samples, 50.0), 3),
                    "followups_ms": round(_percentile(followup_samples, 50.0), 3),
                    "pings_ms": round(_percentile(ping_samples, 50.0), 3),
                    "usage_api": "UsageLedger.usage",
                },
            )


def bench_target_normalization_200(iterations: int, scale: Scale) -> BenchmarkResult:
    with tempfile.TemporaryDirectory(prefix="rat-norm-") as tmp:
        cfg_dir = Path(tmp) / "config"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        codex_home = Path(tmp) / "codex"
        delivery_db = cfg_dir / "recharge.sqlite"

        with _isolated_env({"RECHARGE_AI_TASK_CONFIG_DIR": str(cfg_dir)}):
            ledger = delivery_policy.UsageLedger(delivery_db)
            targets: list[Target] = []
            for i in range(scale.norm_targets):
                token = f"once-tok-{i:04d}"
                target = _make_codex_target(
                    codex_home,
                    i,
                    send_prompt=True,
                    send_goal=False,
                    custom_prompt=f"Custom one-use prompt for target {i:04d}",
                    custom_prompt_once=token,
                )
                targets.append(target)
                if i % 2 == 0:
                    attempt, _ = ledger.reserve_prompt(target, None, target.custom_prompt or "", "Continue")
                    ledger.finish(attempt, "sent", "consumed")
                followup_queue.add_followup(target, kind="message", text=f"Queued follow-up {i:04d}")

            config = AppConfig(
                desktop_targets=[t.to_dict() for t in targets],
                recipient_keys=[t.key for t in targets],
            )
            config.save()

            def run_once() -> tuple[float, float, float, float, int, int]:
                t0 = time.perf_counter()
                monitored = config.monitored_targets()
                t1 = time.perf_counter()
                pending_count = sum(1 for t in monitored if followup_queue.has_pending_followups(t.key))
                t2 = time.perf_counter()
                delivery_policy.invalid_messages(monitored, config.continue_prompt, config)
                t3 = time.perf_counter()
                usage = delivery_policy.UsageLedger().snapshot()
                for t in monitored:
                    delivery_policy.planned_actions(
                        t,
                        config,
                        usage,
                        delivery_policy.effective_message(t, config.continue_prompt),
                    )
                t4 = time.perf_counter()
                cleared = sum(1 for t in monitored if t.custom_prompt is None)
                return (
                    (t1 - t0) * 1000.0,
                    (t2 - t1) * 1000.0,
                    (t3 - t2) * 1000.0,
                    (t4 - t3) * 1000.0,
                    cleared,
                    pending_count,
                )

            # Warmup & structural validation
            _, _, _, _, cleared_count, pending_count = run_once()
            expected_cleared = (scale.norm_targets + 1) // 2
            if cleared_count != expected_cleared or pending_count != scale.norm_targets:
                raise RuntimeError(
                    f"Unexpected normalization state: cleared={cleared_count} (expected {expected_cleared}), "
                    f"pending={pending_count} (expected {scale.norm_targets})"
                )

            samples_ms: list[float] = []
            mon_samples: list[float] = []
            pend_samples: list[float] = []
            inv_samples: list[float] = []
            plan_samples: list[float] = []
            for _ in range(iterations):
                m_ms, h_ms, i_ms, p_ms, _, _ = run_once()
                samples_ms.append(m_ms + h_ms + i_ms + p_ms)
                mon_samples.append(m_ms)
                pend_samples.append(h_ms)
                inv_samples.append(i_ms)
                plan_samples.append(p_ms)

            return _make_result(
                "target_normalization_200",
                samples_ms,
                extra={
                    "targets": scale.norm_targets,
                    "cleared_once_count": cleared_count,
                    "pending_count": pending_count,
                    "monitored_targets_ms": round(_percentile(mon_samples, 50.0), 3),
                    "has_pending_ms": round(_percentile(pend_samples, 50.0), 3),
                    "invalid_messages_ms": round(_percentile(inv_samples, 50.0), 3),
                    "planned_actions_ms": round(_percentile(plan_samples, 50.0), 3),
                },
            )


def bench_tray_status_ipc_large_prompts(iterations: int, scale: Scale) -> BenchmarkResult:
    # Use a short /tmp prefix so the AF_UNIX socket path stays well under sun_path limits.
    with tempfile.TemporaryDirectory(prefix="rat-ipc-") as tmp:
        cfg_dir = Path(tmp)
        codex_home = cfg_dir / "c"
        with _isolated_env({"RECHARGE_AI_TASK_CONFIG_DIR": str(cfg_dir)}):
            targets = []
            for i in range(scale.ipc_targets):
                prefix = f"prompt-{i:02d}-"
                prompt = prefix + ("x" * max(0, scale.ipc_prompt_chars - len(prefix)))
                targets.append(
                    _make_codex_target(
                        codex_home,
                        i,
                        send_prompt=True,
                        send_goal=False,
                        custom_prompt=prompt,
                        custom_prompt_once=f"tok-{i:02d}",
                    )
                )
            config = AppConfig(
                desktop_targets=[t.to_dict() for t in targets],
                recipient_keys=[t.key for t in targets],
            )
            config.save()
            cached_watch_settings = tray_control.watch_settings(config)
            status_payload = {
                "pid": os.getpid(),
                "desktop_watch": True,
                "native_goal_recovery": True,
                "gui_control": True,
                "per_target_signals": True,
                "recipient_policies": True,
                "one_use_messages": True,
                "live_messages": True,
                "manual_quota_check": True,
                "auto_watch_restart": True,
                "delivery_history": True,
                "watch_progress_version": 3,
                "shared_quota": True,
                "claude_support": True,
                "muse_support": True,
                "antigravity_support": True,
                "opencode_support": True,
                "opencode_terminal_support": True,
                "gemini_support": True,
                "google_terminal_support": True,
                "unified_providers": True,
                "quota_blocked_start": True,
                "followup_queue": True,
                "restarting": False,
                "watch_requested": True,
                "watch_pause_reason": "",
                "stopping": False,
                "cli_running": False,
                "launched_at_startup": False,
                "autostart": False,
                "watch_error": "",
                "watch_progress": None,
                "watch_settings": cached_watch_settings,
                "pings": [],
            }
            payload_bytes = len(json.dumps({"status": status_payload}).encode("utf-8") + b"\n")

            def handler(command: str, **_extra: Any) -> dict[str, Any]:
                if command != "status":
                    raise ValueError(f"Unknown tray command: {command}")
                return status_payload

            server = tray_control.ControlServer(handler)
            server.start()
            try:
                def round_trip() -> tuple[bool, str]:
                    try:
                        resp = tray_control.request("status", timeout=5)
                        return isinstance(resp, dict), ""
                    except (RuntimeError, OSError, ValueError) as exc:
                        return False, str(exc)

                # Warmup
                round_trip()

                samples_ms: list[float] = []
                all_ok = True
                last_error = ""
                for _ in range(iterations):
                    t0 = time.perf_counter()
                    ok, err = round_trip()
                    samples_ms.append((time.perf_counter() - t0) * 1000.0)
                    if not ok:
                        all_ok = False
                        last_error = err

                return _make_result(
                    "tray_status_ipc_large_prompts",
                    samples_ms,
                    ok=all_ok,
                    error=last_error,
                    extra={
                        "targets": scale.ipc_targets,
                        "prompt_chars_each": scale.ipc_prompt_chars,
                        "total_prompt_chars": scale.ipc_targets * scale.ipc_prompt_chars,
                        "payload_bytes": payload_bytes,
                        "max_message_bytes": tray_control.MAX_MESSAGE,
                    },
                )
            finally:
                server.close()


def bench_session_inventory_cache_1000(iterations: int, scale: Scale) -> BenchmarkResult:
    with tempfile.TemporaryDirectory(prefix="rat-inv-") as tmp:
        claude_dir = Path(tmp) / "claude"
        for i in range(scale.inventory_sessions):
            proj_idx = i % scale.inventory_projects
            sid = _det_uuid(f"claude-{i:04d}")
            path = claude_dir / "projects" / f"-tmp-proj-{proj_idx:02d}" / f"{sid}.jsonl"
            _write_claude_transcript(path, sid, f"/tmp/proj-{proj_idx:02d}", i)

        with _isolated_env({"CLAUDE_CONFIG_DIR": str(claude_dir)}), _saved_session_cache():
            # Measure cold and warm memory separately so tracemalloc does not skew timings.
            session_catalog._cache.clear()
            tracemalloc.start()
            cold_inv = session_catalog.discover_sessions("claude")
            _, cold_peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            if len(cold_inv.targets) != scale.inventory_sessions or cold_inv.warnings:
                raise RuntimeError(
                    f"Expected {scale.inventory_sessions} Claude sessions without warnings, "
                    f"got {len(cold_inv.targets)} warnings={cold_inv.warnings}"
                )

            tracemalloc.start()
            warm_inv = session_catalog.discover_sessions("claude")
            _, warm_peak_bytes = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            if len(warm_inv.targets) != scale.inventory_sessions:
                raise RuntimeError("Warm inventory count mismatch")

            # Warmup for latency
            session_catalog._cache.clear()
            session_catalog.discover_sessions("claude")
            session_catalog.discover_sessions("claude")

            cold_samples_ms: list[float] = []
            for _ in range(iterations):
                session_catalog._cache.clear()
                t0 = time.perf_counter()
                session_catalog.discover_sessions("claude")
                cold_samples_ms.append((time.perf_counter() - t0) * 1000.0)

            warm_samples_ms: list[float] = []
            for _ in range(iterations):
                t0 = time.perf_counter()
                session_catalog.discover_sessions("claude")
                warm_samples_ms.append((time.perf_counter() - t0) * 1000.0)

            return _make_result(
                "session_inventory_cache_1000",
                cold_samples_ms,
                extra={
                    "sessions": scale.inventory_sessions,
                    "discovered_count": len(cold_inv.targets),
                    "cache_size": len(session_catalog._cache),
                    "cold_p50_ms": round(_percentile(cold_samples_ms, 50.0), 3),
                    "warm_p50_ms": round(_percentile(warm_samples_ms, 50.0), 3),
                    "warm_p99_ms": round(_percentile(warm_samples_ms, 99.0), 3),
                    "cold_peak_kib": round(cold_peak_bytes / 1024.0, 1),
                    "warm_peak_kib": round(warm_peak_bytes / 1024.0, 1),
                },
            )


def bench_followup_queue_100(iterations: int, scale: Scale) -> BenchmarkResult:
    with tempfile.TemporaryDirectory(prefix="rat-fq-") as tmp:
        root = Path(tmp)
        claude_dir = root / "claude"
        targets: list[Target] = []
        for i in range(scale.followup_targets):
            sid = _det_uuid(f"fq-claude-{i:04d}")
            cwd = f"/tmp/fq-proj-{i % 5:02d}"
            path = claude_dir / "projects" / f"-tmp-fq-proj-{i % 5:02d}" / f"{sid}.jsonl"
            _write_claude_transcript(path, sid, cwd, i)
            targets.append(
                Target(
                    kind="session",
                    id=sid,
                    title=f"Follow-up chat {i:02d}",
                    instance=str(claude_dir.resolve()),
                    endpoint=str(path.resolve()),
                    cwd=cwd,
                    provider="claude",
                    project_name=f"fq-proj-{i % 5:02d}",
                    task_status="Saved",
                    goal_status="Unavailable",
                )
            )

        def run_once(run_idx: int) -> tuple[float, float, float, int]:
            cfg_dir = root / f"cfg-{run_idx}"
            cfg_dir.mkdir(parents=True, exist_ok=True)
            with _isolated_env({
                "RECHARGE_AI_TASK_CONFIG_DIR": str(cfg_dir),
                "CLAUDE_CONFIG_DIR": str(claude_dir),
            }):
                # Refresh mtime so settle_seconds=3600 prevents any delivery attempt.
                now = time.time()
                for t in targets:
                    os.utime(t.endpoint, (now, now))

                t0 = time.perf_counter()
                for m in range(scale.followup_items):
                    target = targets[m % len(targets)]
                    followup_queue.add_followup(target, kind="message", text=f"Follow-up item {m:03d}")
                t1 = time.perf_counter()

                all_items = followup_queue.list_followups()
                counts = followup_queue.pending_counts()
                pending_keys = followup_queue.pending_target_keys()
                per_target_total = sum(len(followup_queue.list_followups(t.key)) for t in targets)
                t2 = time.perf_counter()

                # High settle window verifies process/reconcile checks with zero CLI side effects.
                outcomes = followup_queue.process_followups(targets, settle_seconds=3600.0)
                t3 = time.perf_counter()

                if len(all_items) != scale.followup_items or per_target_total != scale.followup_items:
                    raise RuntimeError(f"Expected {scale.followup_items} follow-ups, got {len(all_items)}")
                if sum(counts.values()) != scale.followup_items or len(pending_keys) != min(
                    scale.followup_targets, scale.followup_items
                ):
                    raise RuntimeError("Follow-up pending count mismatch")
                if outcomes:
                    raise RuntimeError(f"Unexpected follow-up dispatch during benchmark: {outcomes}")
                return (t1 - t0) * 1000.0, (t2 - t1) * 1000.0, (t3 - t2) * 1000.0, len(all_items)

        with _saved_session_cache():
            # Warmup
            run_once(0)

            samples_ms: list[float] = []
            enq_samples: list[float] = []
            list_samples: list[float] = []
            proc_samples: list[float] = []
            item_count = 0
            for idx in range(1, iterations + 1):
                e_ms, l_ms, p_ms, item_count = run_once(idx)
                samples_ms.append(e_ms + l_ms + p_ms)
                enq_samples.append(e_ms)
                list_samples.append(l_ms)
                proc_samples.append(p_ms)

            return _make_result(
                "followup_queue_100",
                samples_ms,
                extra={
                    "targets": scale.followup_targets,
                    "items": item_count,
                    "enqueue_ms": round(_percentile(enq_samples, 50.0), 3),
                    "list_ms": round(_percentile(list_samples, 50.0), 3),
                    "process_ms": round(_percentile(proc_samples, 50.0), 3),
                },
            )


BENCHMARKS: dict[str, Callable[[int, Scale], BenchmarkResult]] = {
    "opencode_single_session_validation": bench_opencode_single_session_validation,
    "sqlite_repeated_init_and_read": bench_sqlite_repeated_init_and_read,
    "target_normalization_200": bench_target_normalization_200,
    "tray_status_ipc_large_prompts": bench_tray_status_ipc_large_prompts,
    "session_inventory_cache_1000": bench_session_inventory_cache_1000,
    "followup_queue_100": bench_followup_queue_100,
}


def run_benchmarks(
    *,
    only: list[str] | None = None,
    iterations: int = 5,
    fast: bool = False,
) -> list[BenchmarkResult]:
    if iterations < 1:
        raise ValueError("iterations must be >= 1")
    scale = FAST_SCALE if fast else DEFAULT_SCALE
    names = list(BENCHMARKS) if only is None else only
    unknown = [name for name in names if name not in BENCHMARKS]
    if unknown:
        raise ValueError(f"Unknown benchmark(s): {', '.join(unknown)}")
    return [BENCHMARKS[name](iterations, scale) for name in names]


def check_budgets(results: list[BenchmarkResult]) -> list[str]:
    failures: list[str] = []
    for result in results:
        budget = SANITY_BUDGETS.get(result.name, {})
        if budget.get("require_ok") and not result.ok:
            detail = f" ({result.error})" if result.error else ""
            failures.append(f"{result.name}: ok=false{detail}")
        max_p50 = budget.get("max_p50_ms")
        if max_p50 is not None and result.p50_ms > max_p50:
            failures.append(f"{result.name}: p50 {result.p50_ms:.3f} ms exceeds budget {max_p50:.3f} ms")
    return failures


def _format_extra(result: BenchmarkResult) -> str:
    parts = [f"ok={'true' if result.ok else 'false'}"]
    if result.error:
        parts.append(f"error={result.error}")
    extra = result.extra
    for key in (
        "full_discovery_ms",
        "per_session_ms",
        "per_cycle_ms",
        "ledger_ms",
        "followups_ms",
        "pings_ms",
        "monitored_targets_ms",
        "has_pending_ms",
        "invalid_messages_ms",
        "planned_actions_ms",
        "payload_bytes",
        "max_message_bytes",
        "warm_p50_ms",
        "cold_peak_kib",
        "warm_peak_kib",
        "enqueue_ms",
        "list_ms",
        "process_ms",
    ):
        if key in extra:
            parts.append(f"{key}={extra[key]}")
    return ", ".join(parts)


def format_markdown_table(results: list[BenchmarkResult]) -> str:
    lines = [
        "| Benchmark | p50 (ms) | p99 (ms) | Metrics |",
        "| --- | ---: | ---: | --- |",
    ]
    for result in results:
        lines.append(
            f"| `{result.name}` | {result.p50_ms:.3f} | {result.p99_ms:.3f} | {_format_extra(result)} |"
        )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Recharge AI-task performance benchmarks.")
    parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON output.")
    parser.add_argument("--only", default="", help="Comma-separated subset of benchmark names.")
    parser.add_argument("--iterations", type=int, default=5, help="Timed iterations per benchmark after warmup.")
    parser.add_argument("--check", action="store_true", help="Exit non-zero if any sanity budget fails.")
    args = parser.parse_args(argv)

    only = [part.strip() for part in args.only.split(",") if part.strip()] if args.only else None
    try:
        results = run_benchmarks(only=only, iterations=args.iterations)
    except ValueError as exc:
        sys.stderr.write(f"error: {exc}\n")
        return 2

    failures = check_budgets(results) if args.check else []
    if args.json:
        payload = {
            "iterations": args.iterations,
            "benchmarks": [r.to_dict() for r in results],
            "check_failures": failures,
        }
        print(json.dumps(payload, indent=2))
    else:
        print(format_markdown_table(results))
        if failures:
            print("\nBudget failures:")
            for failure in failures:
                print(f"- {failure}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
