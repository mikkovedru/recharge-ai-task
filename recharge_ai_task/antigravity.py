"""Google Antigravity (desktop app and agy CLI) discovery and machine-readable quota."""
from __future__ import annotations

import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import subprocess

from .google_ai import discover_google_cli
from .quota import Quota, RateWindow

NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "acp",
    "agent",
    "agents",
    "changelog",
    "conversations",
    "help",
    "install",
    "mcp",
    "mic-serve",
    "models",
    "plugin",
    "plugins",
    "remote-control",
    "update",
    "usage",
})


def antigravity_cli_home() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_CLI_HOME")
    return Path(explicit).expanduser() if explicit else Path.home() / ".gemini" / "antigravity-cli"


def antigravity_app_home() -> Path:
    explicit = os.environ.get("ANTIGRAVITY_APP_HOME")
    return Path(explicit).expanduser() if explicit else Path.home() / ".gemini" / "antigravity"


def discover_antigravity(explicit: str | None = None) -> str:
    return discover_google_cli("antigravity", explicit)


def looks_like_antigravity_cli(path: str) -> bool:
    """Skip live agy usage calls for synthetic test scripts unless explicitly mocked."""
    candidate = Path(path)
    if not candidate.exists():
        return False
    return candidate.name.lower() in {"agy", "agy.exe", "agy.cmd"}


def _window_minutes(window: str) -> int:
    lowered = window.strip().lower()
    if lowered in {"5h", "five_hour", "five-hour"}:
        return 300
    if lowered in {"weekly", "week", "7d"}:
        return 10080
    match = re.fullmatch(r"(\d+)\s*([dhm])", lowered)
    if match:
        amount = int(match.group(1))
        factor = {"d": 1440, "h": 60, "m": 1}[match.group(2)]
        if amount > 0:
            return amount * factor
    raise RuntimeError(f"Antigravity usage has an unsupported quota window {window!r}; no recovery assumed.")


def _short_group_name(name: str) -> str:
    lowered = name.strip().lower()
    if lowered.startswith("gemini"):
        return "Gemini"
    if "claude" in lowered and "gpt" in lowered:
        return "Claude/GPT"
    return name.strip() or "Antigravity"


def _bucket_label(group_name: str, window_mins: int, bucket_name: str) -> str:
    group = _short_group_name(group_name)
    if window_mins == 300:
        period = "5-hour"
    elif window_mins == 10080:
        period = "Weekly"
    elif bucket_name.strip():
        period = bucket_name.strip()
    else:
        period = f"{window_mins}-minute"
    return f"{group} {period}"


def _parse_reset_time(raw: object, used_percent: float) -> int:
    if raw is None or raw == "":
        if used_percent == 0:
            return 0
        raise RuntimeError("Antigravity usage is missing a reset timestamp; no recovery assumed.")
    if not isinstance(raw, str):
        raise RuntimeError("Antigravity usage has an invalid reset timestamp; no recovery assumed.")
    text = raw.strip()
    # Normalize optional sub-microsecond precision for Python 3.10 compatibility.
    text = re.sub(r"(\.\d{6})\d+", r"\1", text)
    try:
        parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RuntimeError("Antigravity usage has an unreadable reset timestamp; no recovery assumed.") from exc
    if parsed.tzinfo is None:
        raise RuntimeError("Antigravity usage reset timestamp is missing timezone info; no recovery assumed.")
    stamp = int(parsed.timestamp())
    if stamp <= 0:
        if used_percent == 0:
            return 0
        raise RuntimeError("Antigravity usage reported an unstarted reset timestamp with non-zero usage; no recovery assumed.")
    return stamp


def _used_percent_from_fraction(fraction: object) -> float:
    if type(fraction) not in (int, float) or not math.isfinite(fraction):
        raise RuntimeError("Antigravity usage has an invalid remaining fraction; no recovery assumed.")
    value = float(fraction)
    if value < -1e-6 or value > 1.0 + 1e-6:
        raise RuntimeError("Antigravity usage remaining fraction is out of range; no recovery assumed.")
    if value <= 0.0:
        return 100.0
    if value >= 1.0:
        return 0.0
    # Never round a tiny positive remainder up to 100% (false exhaustion).
    return min(99.9, max(0.1, round((1.0 - value) * 100.0, 1)))


def parse_antigravity_usage(value: object) -> Quota:
    """Parse `agy usage --json` output into Recharge's Quota model."""
    if not isinstance(value, dict):
        raise RuntimeError("Antigravity usage returned an invalid JSON payload; no recovery assumed.")
    status = value.get("status")
    if status != "SUCCESS":
        error = value.get("error")
        detail = f": {error}" if isinstance(error, str) and error.strip() else ""
        raise RuntimeError(f"Antigravity usage failed{detail}. Check agy login and agy usage --json.")
    command = value.get("command")
    if not isinstance(command, dict) or command.get("name") != "usage":
        raise RuntimeError("Antigravity usage returned an unexpected command payload; no recovery assumed.")
    data = command.get("data")
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list) or not groups:
        raise RuntimeError("Antigravity usage returned no quota groups; no recovery assumed.")

    windows: list[RateWindow] = []
    active_by_group: dict[str, list[RateWindow]] = {}
    for group in groups:
        if not isinstance(group, dict):
            raise RuntimeError("Antigravity usage contains a malformed quota group; no recovery assumed.")
        group_name = str(group.get("name") or "").strip()
        short_group = _short_group_name(group_name)
        buckets = group.get("buckets")
        if not isinstance(buckets, list):
            raise RuntimeError("Antigravity usage group is missing buckets; no recovery assumed.")
        group_windows: list[RateWindow] = []
        for bucket in buckets:
            if not isinstance(bucket, dict):
                raise RuntimeError("Antigravity usage contains a malformed bucket; no recovery assumed.")
            raw_window = bucket.get("window")
            if not isinstance(raw_window, str) or not raw_window.strip():
                raise RuntimeError("Antigravity usage bucket is missing its window; no recovery assumed.")
            duration_mins = _window_minutes(raw_window)
            label = _bucket_label(group_name, duration_mins, str(bucket.get("name") or ""))
            if bucket.get("disabled") is True:
                # Antigravity marks a shorter bucket (for example 5h) disabled with no
                # reset_time when its enclosing weekly limit is hit or the tier omits it.
                # Retain the bucket as disabled so the dashboard still shows it honestly.
                raw_fraction = bucket.get("remaining_fraction")
                try:
                    used = _used_percent_from_fraction(raw_fraction) if raw_fraction is not None else 100.0
                except RuntimeError:
                    used = 100.0
                raw_reset = bucket.get("reset_time")
                try:
                    resets_at = _parse_reset_time(raw_reset, 0.0) if raw_reset else 0
                except RuntimeError:
                    resets_at = 0
                group_windows.append(RateWindow(used, duration_mins, resets_at, label, group=short_group, disabled=True))
                continue
            used = _used_percent_from_fraction(bucket.get("remaining_fraction"))
            resets_at = _parse_reset_time(bucket.get("reset_time"), used)
            window = RateWindow(used, duration_mins, resets_at, label, group=short_group)
            group_windows.append(window)
            active_by_group.setdefault(short_group, []).append(window)
        # Present shorter windows (5h) before longer windows (weekly) within each group.
        group_windows.sort(key=lambda item: item.window_duration_mins)
        windows.extend(group_windows)

    if not active_by_group:
        raise RuntimeError("Antigravity usage returned no active quota windows; no recovery assumed.")

    all_groups_exhausted = all(any(w.used_percent >= 100 for w in gw) for gw in active_by_group.values())
    return Quota(
        plan_type="Antigravity",
        primary=windows[0],
        secondary=windows[1] if len(windows) > 1 else None,
        rate_limit_reached=all_groups_exhausted,
        additional=tuple(windows[2:]),
    )


def matching_reset_at(quota: Quota, banner_text: str = "") -> int | None:
    """Return an exhausted bucket reset only when it applies to the banner's model group.

    Antigravity reports independent Gemini and Claude/GPT model groups. An
    exhausted weekly limit in one group must not push a wrapped terminal's
    explicit reset time for another group days into the future.
    """
    from .quota import active_quota_windows, exhausted_windows

    exhausted = exhausted_windows(quota)
    if not exhausted:
        return None
    lowered = banner_text.lower()
    if "claude" in lowered or "gpt" in lowered or "opus" in lowered or "sonnet" in lowered:
        matched = [w for w in exhausted if "claude" in (w.group or w.label).lower() or "gpt" in (w.group or w.label).lower()]
        return max((w.resets_at for w in matched if w.resets_at), default=None)
    if "gemini" in lowered:
        matched = [w for w in exhausted if "gemini" in (w.group or w.label).lower()]
        return max((w.resets_at for w in matched if w.resets_at), default=None)
    # Without a model-group hint, do not apply a different group's exhaustion
    # when multiple groups exist and at least one group still has capacity.
    groups = {(w.group or w.label.split()[0]).lower() for w in active_quota_windows(quota) if (w.group or w.label)}
    exhausted_groups = {(w.group or w.label.split()[0]).lower() for w in exhausted if (w.group or w.label)}
    if len(groups) > 1 and exhausted_groups != groups:
        return None
    return max((w.resets_at for w in exhausted if w.resets_at), default=None)


def fetch_antigravity_quota(antigravity_path: str | None = None, timeout: float = 30) -> Quota:
    executable = discover_antigravity(antigravity_path)
    try:
        result = subprocess.run(
            [executable, "usage", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("Antigravity usage timed out; no recovery assumed.") from None
    stdout = result.stdout.strip()
    if result.returncode:
        if stdout:
            try:
                payload = json.loads(stdout)
            except (ValueError, TypeError):
                payload = None
            if isinstance(payload, dict) and isinstance(payload.get("error"), str) and payload["error"].strip():
                raise RuntimeError(f"Antigravity usage failed: {payload['error'].strip()[:240]}")
        raise RuntimeError("Cannot read Antigravity quota. Sign in with agy and check agy usage --json.")
    try:
        value = json.loads(stdout)
    except (ValueError, TypeError):
        raise RuntimeError("Antigravity usage returned invalid JSON; no recovery assumed.") from None
    return parse_antigravity_usage(value)
