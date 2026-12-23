"""Minimal-cost headless quota ping delivery and background scheduler."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Callable

from .activity import record as record_activity
from .config import AppConfig, config_dir
from .fs_security import ensure_private_dir
from .pings import (
    QUOTA_TRACKED_PROVIDERS,
    PingConfig,
    PingStore,
    _clamp_delay,
    _filter_windows_by_group,
    evaluate_ping,
    next_active_start,
    select_quota_window,
)
from .quota import Quota, active_quota_windows, discover_codex, fetch_quota, normalize_profile_path
from .targets import codex_home

_log = logging.getLogger("recharge-ai-task.pings")

_UNKNOWN_FLAG_TOKENS = (
    "unknown option",
    "unknown flag",
    "unknown argument",
    "unrecognized option",
    "unrecognized flag",
    "unrecognized argument",
    "unexpected argument",
    "unexpected option",
    "unexpected flag",
    "no such option",
    "flag provided but not defined",
)


@dataclass(frozen=True)
class PingResult:
    ok: bool
    status: str
    detail: str
    timer_started: bool = False
    quota_resets_at: int | None = None
    command: tuple[str, ...] = ()


def ping_sandbox_dir() -> Path:
    """Return an isolated working directory so pings do not clutter project folders."""
    return ensure_private_dir(config_dir() / "ping-sandbox")


def _compact(text: str, limit: int = 400) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def _is_unknown_flag_error(text: str) -> bool:
    lowered = text.lower()
    return any(token in lowered for token in _UNKNOWN_FLAG_TOKENS)


def _error_from_value(value: object) -> str:
    if isinstance(value, dict):
        for key in ("message", "detail", "error", "code"):
            nested = value.get(key)
            if nested:
                return _error_from_value(nested) if isinstance(nested, dict) else _compact(str(nested))
        return _compact(json.dumps(value))
    return _compact(str(value))


def _extract_payload_error(obj: object) -> str | None:
    if not isinstance(obj, dict):
        return None
    if obj.get("is_error") is True:
        for key in ("result", "error", "message", "detail"):
            if obj.get(key):
                return _error_from_value(obj[key])
        return "Provider reported an error"
    event_type = str(obj.get("type") or "").lower()
    if event_type == "error":
        for key in ("error", "message", "result", "detail"):
            if obj.get(key):
                return _error_from_value(obj[key])
        return "Provider returned an error event"
    if obj.get("error"):
        return _error_from_value(obj["error"])
    if str(obj.get("status") or "").lower() == "error":
        for key in ("message", "detail", "result"):
            if obj.get(key):
                return _error_from_value(obj[key])
        return "Provider reported error status"
    return None


def _inspect_output_error(stdout: str, stderr: str = "") -> str | None:
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped.startswith("{"):
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            err = _extract_payload_error(obj)
            if err:
                return err
        return None
    if isinstance(parsed, list):
        for item in parsed:
            err = _extract_payload_error(item)
            if err:
                return err
        return None
    return _extract_payload_error(parsed)


def _discover_executable(provider: str, config: AppConfig) -> str:
    try:
        if provider == "codex":
            return discover_codex(config.codex_path)
        if provider == "claude":
            from .claude import discover_claude
            return discover_claude(config.claude_path)
        if provider == "muse":
            from .muse import discover_muse
            return discover_muse(config.muse_path)
        if provider in ("antigravity", "gemini"):
            from .google_ai import discover_google_cli
            return discover_google_cli(provider, getattr(config, f"{provider}_path"))
        if provider == "opencode":
            from .opencode import discover_opencode
            return discover_opencode(config.opencode_path)
    except Exception as exc:
        raise RuntimeError(f"{provider} executable not found") from exc
    raise RuntimeError(f"Unsupported provider: {provider}")


def build_ping_command(
    ping: PingConfig,
    config: AppConfig | None = None,
) -> tuple[list[str], list[str] | None, dict[str, str]]:
    """Build minimal headless CLI primary/fallback commands and env for one ping."""
    cfg = config if config is not None else AppConfig.load()
    exe = _discover_executable(ping.provider, cfg)
    env = dict(os.environ)
    model_args = (["-m", ping.model] if ping.provider == "codex" else ["--model", ping.model]) if ping.model else []

    if ping.provider == "codex":
        effort = ping.effort or "low"
        tail = [*model_args, "-c", f'model_reasoning_effort="{effort}"', ping.message]
        primary = [exe, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only", *tail]
        fallback = [exe, "exec", "--skip-git-repo-check", "--sandbox", "read-only", *tail]
        if ping.profile:
            env["CODEX_HOME"] = ping.profile
        return primary, fallback, env

    if ping.provider == "claude":
        effort = ping.effort or "low"
        primary = [
            exe, "--print", "--output-format", "json", "--no-session-persistence",
            "--max-turns", "1", "--tools", "", *model_args, "--effort", effort, ping.message,
        ]
        fallback = [exe, "--print", "--output-format", "json", "--max-turns", "1", *model_args, ping.message]
        if ping.profile:
            env["CLAUDE_CONFIG_DIR"] = ping.profile
        return primary, fallback, env

    if ping.provider == "muse":
        effort = ping.effort or "none"
        primary = [
            exe, "exec", "--json", "--preset", "empty", "--no-session-log",
            "--max-model-steps", "1", "--max-tool-output-bytes", "0",
            "--disable-web-tools", "--disable-reminders", "--disable-request-user-input",
            "--no-foreign-personal-context", "--approval-mode", "never",
            "--approval-judge", "off", "--no-parallel-tool-calls",
            "--reasoning-effort", effort, *model_args, ping.message,
        ]
        fallback = [exe, "exec", "--json", *model_args, ping.message]
        env["MUSE_NO_AUTO_UPDATE"] = "1"
        return primary, fallback, env

    if ping.provider == "antigravity":
        effort = ping.effort or "low"
        primary = [
            exe, "--output-format", "stream-json", "--disable-slash-commands",
            "--effort", effort, *model_args, f"--print={ping.message}",
        ]
        fallback = [exe, "--output-format", "stream-json", *model_args, f"--print={ping.message}"]
        return primary, fallback, env

    if ping.provider == "gemini":
        primary = [exe, "--output-format", "stream-json", *model_args, "-p", ping.message]
        return primary, None, env

    if ping.provider == "opencode":
        primary = [exe, "run", "--format", "json", *model_args, ping.message]
        return primary, None, env

    raise RuntimeError(f"Unsupported provider: {ping.provider}")


def fetch_provider_quota(
    provider: str,
    config: AppConfig | None = None,
    *,
    profile: str | None = None,
) -> Quota | None:
    """Fetch live quota for tracked providers; return None on unsupported or error."""
    if provider not in QUOTA_TRACKED_PROVIDERS:
        return None
    cfg = config if config is not None else AppConfig.load()
    try:
        if provider == "codex":
            if profile is not None and str(profile).strip():
                return fetch_quota(cfg.codex_path, codex_home=profile)
            return fetch_quota(cfg.codex_path)
        if provider == "claude":
            from .claude import fetch_claude_quota
            return fetch_claude_quota()
        if provider == "muse":
            from .muse import fetch_muse_quota
            return fetch_muse_quota(cfg.muse_path)
        if provider == "antigravity":
            from .antigravity import fetch_antigravity_quota
            return fetch_antigravity_quota(cfg.antigravity_path)
    except Exception as exc:
        _log.warning("Could not fetch %s quota for ping check: %s", provider, exc)
    return None


def _default_runner(cmd: list[str], *, env: dict[str, str], cwd: Path, timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        cwd=cwd,
        env=env,
        shell=False,
    )


def _log_ping_activity(ping: PingConfig, source: str, ok: bool, detail: str) -> None:
    target = SimpleNamespace(title=ping.display_name(), project_name="", provider=ping.provider)
    record_activity(target, source, "ping", "ok" if ok else "error", detail, ping.message)


def _matched_started_window(quota: Quota | None, ping: PingConfig):
    if quota is None:
        return None
    if ping.mode in ("auto_weekly", "auto_5h"):
        window = select_quota_window(quota, ping.mode, ping.quota_group)
        return window if window is not None and window.resets_at > 0 else None
    windows = _filter_windows_by_group(active_quota_windows(quota), ping.quota_group)
    started = [w for w in windows if w.resets_at > 0]
    if not started:
        return None
    return min(started, key=lambda w: w.resets_at)


def send_ping(
    ping: PingConfig,
    config: AppConfig | None = None,
    *,
    timeout: float = 60,
    verify_quota: bool = True,
    source: str = "automatic",
    runner: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    quota_fetcher: Callable[[str, AppConfig | None], Quota | None] | None = None,
    record_log: bool = True,
) -> PingResult:
    """Execute one minimal headless ping and optionally verify the quota timer started."""
    cfg = config if config is not None else AppConfig.load()
    try:
        primary_cmd, fallback_cmd, env = build_ping_command(ping, cfg)
    except Exception as exc:
        detail = _compact(str(exc)) or f"{ping.provider} executable not found"
        if record_log:
            _log_ping_activity(ping, source, False, detail)
        return PingResult(ok=False, status="error", detail=detail)

    cwd = ping_sandbox_dir()
    exec_runner = runner or _default_runner
    used_cmd = primary_cmd

    def _run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
        return exec_runner(cmd, env=env, cwd=cwd, timeout=timeout)

    try:
        proc = _run(primary_cmd)
    except subprocess.TimeoutExpired:
        detail = f"Ping timed out after {int(timeout)}s"
        if record_log:
            _log_ping_activity(ping, source, False, detail)
        return PingResult(ok=False, status="error", detail=detail, command=tuple(primary_cmd))
    except Exception as exc:
        detail = _compact(str(exc)) or "Ping execution failed"
        if record_log:
            _log_ping_activity(ping, source, False, detail)
        return PingResult(ok=False, status="error", detail=detail, command=tuple(primary_cmd))

    combined = f"{proc.stderr or ''}\n{proc.stdout or ''}"
    if proc.returncode != 0 and fallback_cmd is not None and _is_unknown_flag_error(combined):
        used_cmd = fallback_cmd
        try:
            proc = _run(fallback_cmd)
        except subprocess.TimeoutExpired:
            detail = f"Ping timed out after {int(timeout)}s"
            if record_log:
                _log_ping_activity(ping, source, False, detail)
            return PingResult(ok=False, status="error", detail=detail, command=tuple(fallback_cmd))
        except Exception as exc:
            detail = _compact(str(exc)) or "Ping fallback execution failed"
            if record_log:
                _log_ping_activity(ping, source, False, detail)
            return PingResult(ok=False, status="error", detail=detail, command=tuple(fallback_cmd))

    stdout = proc.stdout or ""
    stderr = proc.stderr or ""
    if proc.returncode != 0:
        err = _inspect_output_error(stdout, stderr)
        if not err:
            tail_lines = [line.strip() for line in (stderr or stdout).splitlines() if line.strip()]
            err = _compact(tail_lines[-1]) if tail_lines else f"Exited with code {proc.returncode}"
        if record_log:
            _log_ping_activity(ping, source, False, err)
        return PingResult(ok=False, status="error", detail=err, command=tuple(used_cmd))

    payload_err = _inspect_output_error(stdout, stderr)
    if payload_err:
        if record_log:
            _log_ping_activity(ping, source, False, payload_err)
        return PingResult(ok=False, status="error", detail=payload_err, command=tuple(used_cmd))

    if verify_quota and ping.provider in QUOTA_TRACKED_PROVIDERS:
        fetch_fn = quota_fetcher or fetch_provider_quota
        try:
            if fetch_fn is fetch_provider_quota and ping.provider == "codex" and ping.profile and str(ping.profile).strip():
                quota = fetch_fn(ping.provider, cfg, profile=ping.profile)
            else:
                quota = fetch_fn(ping.provider, cfg)
        except Exception as exc:
            _log.warning("Could not verify %s quota after ping: %s", ping.provider, exc)
            quota = None
        window = _matched_started_window(quota, ping)
        if window is not None:
            reset_label = time.strftime("%Y-%m-%d %H:%M", time.localtime(window.resets_at))
            detail = f"Ping sent; quota timer active (resets {reset_label})"
            result = PingResult(
                ok=True,
                status="started",
                detail=detail,
                timer_started=True,
                quota_resets_at=int(window.resets_at),
                command=tuple(used_cmd),
            )
            if record_log:
                _log_ping_activity(ping, source, True, detail)
            return result
        detail = "Ping sent (timer not confirmed yet)"
        result = PingResult(ok=True, status="ok", detail=detail, timer_started=False, command=tuple(used_cmd))
        if record_log:
            _log_ping_activity(ping, source, True, detail)
        return result

    detail = "Ping sent"
    result = PingResult(ok=True, status="ok", detail=detail, timer_started=False, command=tuple(used_cmd))
    if record_log:
        _log_ping_activity(ping, source, True, detail)
    return result


class PingScheduler:
    """Background scheduler for independent quota pings with per-provider locking."""

    def __init__(
        self,
        store: PingStore | None = None,
        *,
        config_loader: Callable[[], AppConfig] = AppConfig.load,
        sender: Callable[..., PingResult] = send_ping,
        quota_fetcher: Callable[[str, AppConfig | None], Quota | None] = fetch_provider_quota,
        quota_cache_provider: Callable[[str], tuple[Quota | None, float]] | None = None,
        now_fn: Callable[[], float] = time.time,
        tick_seconds: float = 30.0,
        quota_cache_ttl: float = 45.0,
    ) -> None:
        self.store = store if store is not None else PingStore()
        self.config_loader = config_loader
        self.sender = sender
        self.quota_fetcher = quota_fetcher
        self.quota_cache_provider = quota_cache_provider
        self.now_fn = now_fn
        self.tick_seconds = float(tick_seconds)
        self.quota_cache_ttl = float(quota_cache_ttl)
        self._state_lock = threading.RLock()
        self._provider_locks: dict[str, threading.Lock] = {}
        self._active_ids: set[str] = set()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None

    def _provider_lock(self, provider: str) -> threading.Lock:
        with self._state_lock:
            lock = self._provider_locks.get(provider)
            if lock is None:
                lock = threading.Lock()
                self._provider_locks[provider] = lock
            return lock

    def _safe_load_config(self) -> AppConfig:
        try:
            return self.config_loader()
        except Exception as exc:
            _log.warning("Could not load config for ping scheduler: %s", exc)
            return AppConfig()

    def _get_quota(
        self,
        provider: str,
        config: AppConfig,
        now_ts: float,
        sweep_cache: dict[str, Quota | None],
        *,
        profile: str | None = None,
        force_fresh: bool = False,
    ) -> tuple[Quota | None, bool]:
        if provider not in QUOTA_TRACKED_PROVIDERS:
            return None, False
        codex_profile = (
            normalize_profile_path(profile)
            if provider == "codex" and profile and str(profile).strip()
            else ""
        )
        cache_key = f"{provider}:{codex_profile}" if codex_profile else provider
        if not force_fresh:
            if cache_key in sweep_cache:
                return sweep_cache[cache_key], True
            if self.quota_cache_provider is not None and (
                not codex_profile or codex_profile == normalize_profile_path(codex_home())
            ):
                try:
                    cached, fetched_at = self.quota_cache_provider(provider)
                except Exception:
                    cached, fetched_at = None, 0.0
                if cached is not None and (now_ts - float(fetched_at)) <= self.quota_cache_ttl:
                    sweep_cache[cache_key] = cached
                    return cached, True
        try:
            if self.quota_fetcher is fetch_provider_quota and codex_profile:
                fresh = self.quota_fetcher(provider, config, profile=profile)
            else:
                fresh = self.quota_fetcher(provider, config)
        except Exception as exc:
            _log.warning("Could not fetch %s quota in scheduler: %s", provider, exc)
            fresh = None
        sweep_cache[cache_key] = fresh
        return fresh, False

    def _compute_post_ping_next_run(
        self,
        ping: PingConfig,
        result: PingResult,
        done_ts: float,
        cached_quota: Quota | None,
        disable: bool,
    ) -> float | None:
        if disable:
            return None
        if result.ok:
            if ping.mode in ("auto_weekly", "auto_5h") and result.quota_resets_at:
                target = float(result.quota_resets_at + _clamp_delay(ping.delay_seconds))
                if ping.mode == "auto_5h" and ping.active_hours_enabled:
                    target = next_active_start(target, ping.active_start, ping.active_end)
                return target
            updated = replace(ping, last_ping_at=done_ts, last_status=result.status, consecutive_errors=0)
            return evaluate_ping(updated, done_ts, cached_quota).next_run_at
        failed = replace(
            ping,
            last_ping_at=done_ts,
            last_status="error",
            consecutive_errors=ping.consecutive_errors + 1,
        )
        return evaluate_ping(failed, done_ts).next_run_at

    def _execute_ping_locked(
        self,
        ping: PingConfig,
        config: AppConfig,
        *,
        source: str,
        sweep_cache: dict[str, Quota | None],
    ) -> PingResult:
        with self._state_lock:
            self._active_ids.add(ping.id)
        try:
            started_ts = self.now_fn()
            self.store.mark_running(ping.id, now=started_ts)
            try:
                result = self.sender(ping, config, source=source, quota_fetcher=self.quota_fetcher)
            except Exception as exc:
                result = PingResult(ok=False, status="error", detail=_compact(str(exc)) or "Ping failed")
            done_ts = self.now_fn()
            codex_profile = (
                normalize_profile_path(ping.profile)
                if ping.provider == "codex" and ping.profile and str(ping.profile).strip()
                else ""
            )
            sweep_cache.pop(f"{ping.provider}:{codex_profile}" if codex_profile else ping.provider, None)
            latest = self.store.get(ping.id)
            if latest is None:
                return result
            disable = bool(result.ok and latest.mode == "specific_time" and latest.schedule_kind == "once")
            next_run_at = self._compute_post_ping_next_run(latest, result, done_ts, None, disable)
            self.store.record_result(
                ping.id,
                status=result.status,
                detail=result.detail,
                pinged_at=done_ts,
                next_run_at=next_run_at,
                increment_count=result.ok,
                reset_errors=result.ok,
                increment_errors=(not result.ok and result.status == "error"),
                disable=disable,
            )
            return result
        finally:
            with self._state_lock:
                self._active_ids.discard(ping.id)

    def run_once(self) -> list[tuple[str, PingResult]]:
        """Evaluate all enabled pings once and execute any that are due."""
        config = self._safe_load_config()
        pings = self.store.list_pings(enabled_only=True)
        sweep_cache: dict[str, Quota | None] = {}
        results: list[tuple[str, PingResult]] = []

        for ping in pings:
            lock = self._provider_lock(ping.provider)
            with lock:
                current = self.store.get(ping.id)
                if current is None or not current.enabled:
                    continue
                now_ts = self.now_fn()
                quota, from_cache = self._get_quota(
                    current.provider, config, now_ts, sweep_cache, profile=current.profile,
                )
                decision = evaluate_ping(current, now_ts, quota)
                if (
                    decision.due
                    and decision.window_state == "expired"
                    and from_cache
                    and current.provider in QUOTA_TRACKED_PROVIDERS
                ):
                    fresh_quota, _ = self._get_quota(
                        current.provider, config, now_ts, sweep_cache,
                        profile=current.profile, force_fresh=True,
                    )
                    decision = evaluate_ping(current, now_ts, fresh_quota)
                if not decision.due:
                    if (
                        current.mode == "specific_time"
                        and decision.window_state == "active"
                        and decision.reason == "Quota timer already active"
                    ):
                        disable_once = current.schedule_kind == "once"
                        self.store.record_result(
                            current.id,
                            status="skipped",
                            detail=decision.reason,
                            pinged_at=now_ts,
                            next_run_at=None if disable_once else decision.next_run_at,
                            disable=disable_once,
                        )
                        results.append((
                            current.id,
                            PingResult(ok=True, status="skipped", detail=decision.reason),
                        ))
                    else:
                        self.store.update_next_run(current.id, decision.next_run_at)
                    continue
                result = self._execute_ping_locked(current, config, source="automatic", sweep_cache=sweep_cache)
                results.append((current.id, result))
        return results

    def trigger_now(self, ping_id: str, source: str = "manual") -> PingResult:
        """Immediately execute one ping by ID, serialized with automatic runs for its provider."""
        ping = self.store.get(ping_id)
        if ping is None:
            return PingResult(ok=False, status="error", detail="Ping not found")
        config = self._safe_load_config()
        with self._provider_lock(ping.provider):
            current = self.store.get(ping_id)
            if current is None:
                return PingResult(ok=False, status="error", detail="Ping not found")
            result = self._execute_ping_locked(current, config, source=source, sweep_cache={})
        self.wake()
        return result

    def status(self) -> dict:
        pings = self.store.list_pings()
        enabled = [ping for ping in pings if ping.enabled]
        next_runs = [ping.next_run_at for ping in enabled if ping.next_run_at is not None]
        with self._state_lock:
            running = self._thread is not None and self._thread.is_alive()
            active_ids = sorted(self._active_ids)
        return {
            "running": running,
            "enabled_count": len(enabled),
            "total_count": len(pings),
            "next_run_at": min(next_runs) if next_runs else None,
            "active_ids": active_ids,
        }

    def _next_sleep_seconds(self) -> float:
        earliest = self.status()["next_run_at"]
        if earliest is None:
            return max(0.05, self.tick_seconds)
        return min(self.tick_seconds, max(1.0, earliest - self.now_fn()))

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self.run_once()
            except Exception:
                _log.exception("Ping scheduler sweep failed")
            if self._stop.is_set():
                break
            self._wake.wait(self._next_sleep_seconds())

    def start(self) -> None:
        with self._state_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._wake.clear()
            self._thread = threading.Thread(target=self._loop, name="ping-scheduler", daemon=True)
            self._thread.start()

    def wake(self) -> None:
        self._wake.set()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        self._wake.set()
        with self._state_lock:
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=timeout)
        with self._state_lock:
            if self._thread is thread and (thread is None or not thread.is_alive()):
                self._thread = None
