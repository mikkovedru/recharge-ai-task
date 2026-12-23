"""Structural and smoke tests for scripts/benchmark_perf.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

from scripts import benchmark_perf


def test_run_benchmarks_fast_mode_all_well_formed():
    results = benchmark_perf.run_benchmarks(iterations=2, fast=True)
    names = [r.name for r in results]
    assert names == list(benchmark_perf.BENCHMARKS)

    by_name = {r.name: r for r in results}
    for result in results:
        assert result.iterations == 2
        assert result.p50_ms >= 0.0
        assert result.p99_ms >= result.p50_ms
        assert result.max_ms >= result.min_ms >= 0.0
        assert isinstance(result.ok, bool)
        assert isinstance(result.error, str)
        assert isinstance(result.extra, dict)

    assert "full_discovery_ms" in by_name["opencode_single_session_validation"].extra
    assert by_name["sqlite_repeated_init_and_read"].extra["usage_api"] == "UsageLedger.usage"
    assert by_name["target_normalization_200"].extra["targets"] == benchmark_perf.FAST_SCALE.norm_targets
    ipc_result = by_name["tray_status_ipc_large_prompts"]
    assert ipc_result.ok is True
    assert ipc_result.extra["total_prompt_chars"] == benchmark_perf.FAST_SCALE.ipc_targets * benchmark_perf.FAST_SCALE.ipc_prompt_chars
    assert ipc_result.extra["payload_bytes"] < ipc_result.extra["max_message_bytes"]
    assert "warm_p50_ms" in by_name["session_inventory_cache_1000"].extra
    assert "cold_peak_kib" in by_name["session_inventory_cache_1000"].extra
    assert by_name["followup_queue_100"].extra["items"] == benchmark_perf.FAST_SCALE.followup_items


def test_cli_json_and_only_flags():
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    script = str(repo_root / "scripts" / "benchmark_perf.py")
    proc = subprocess.run(
        [
            sys.executable,
            script,
            "--only",
            "tray_status_ipc_large_prompts",
            "--iterations",
            "2",
            "--json",
        ],
        cwd=repo_root,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["iterations"] == 2
    assert payload["check_failures"] == []
    assert len(payload["benchmarks"]) == 1
    entry = payload["benchmarks"][0]
    assert entry["name"] == "tray_status_ipc_large_prompts"
    assert isinstance(entry["p50_ms"], (int, float))
    assert isinstance(entry["p99_ms"], (int, float))
    assert isinstance(entry["ok"], bool)
    assert entry["extra"]["payload_bytes"] > 0


def test_cli_unknown_benchmark_exits_nonzero():
    repo_root = Path(__file__).resolve().parents[1]
    script = str(repo_root / "scripts" / "benchmark_perf.py")
    proc = subprocess.run(
        [sys.executable, script, "--only", "does_not_exist"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 2
    assert "does_not_exist" in proc.stderr


def test_check_budgets_flags_failed_ok_and_latency():
    failed_ok = benchmark_perf.BenchmarkResult(
        name="tray_status_ipc_large_prompts",
        iterations=1,
        p50_ms=1.0,
        p99_ms=1.0,
        min_ms=1.0,
        max_ms=1.0,
        ok=False,
        error="Invalid tray control response",
    )
    failures = benchmark_perf.check_budgets([failed_ok])
    assert any("ok=false" in f for f in failures)
