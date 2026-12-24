"""Power management: battery policy, clock drift, network reconnect, suspend inhibit, shutdown."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import datetime as dt
import logging
import math
import shutil
import signal
import subprocess
import sys
import threading
import time
from types import TracebackType
from typing import Any

import psutil

_log = logging.getLogger("recharge-ai-task.power")


def utc_iso(ts: float | None = None) -> str:
    """Format a Unix epoch timestamp (or current time) as an explicit UTC ISO-8601 string."""
    value = time.time() if ts is None else float(ts)
    return dt.datetime.fromtimestamp(value, tz=dt.timezone.utc).isoformat()


@dataclass(frozen=True)
class PowerPolicy:
    """Configurable power and connectivity guards for automatic deliveries."""

    pause_on_battery: bool = False
    min_battery_percent: int | None = None
    inhibit_suspend_during_delivery: bool = False
    clock_jump_threshold_seconds: float = 30.0
    require_network: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.pause_on_battery, bool):
            raise ValueError(f"pause_on_battery must be a bool, got {self.pause_on_battery!r}")
        if self.min_battery_percent is not None:
            if (
                isinstance(self.min_battery_percent, bool)
                or not isinstance(self.min_battery_percent, int)
                or not (0 <= self.min_battery_percent <= 100)
            ):
                raise ValueError(
                    f"min_battery_percent must be an integer in 0..100 or None, got {self.min_battery_percent!r}"
                )
        if not isinstance(self.inhibit_suspend_during_delivery, bool):
            raise ValueError(
                "inhibit_suspend_during_delivery must be a bool, "
                f"got {self.inhibit_suspend_during_delivery!r}"
            )
        if (
            isinstance(self.clock_jump_threshold_seconds, bool)
            or not isinstance(self.clock_jump_threshold_seconds, (int, float))
        ):
            raise ValueError(
                "clock_jump_threshold_seconds must be a positive number, "
                f"got {self.clock_jump_threshold_seconds!r}"
            )
        threshold = float(self.clock_jump_threshold_seconds)
        if not math.isfinite(threshold) or threshold <= 0.0:
            raise ValueError(
                f"clock_jump_threshold_seconds must be finite and > 0, got {self.clock_jump_threshold_seconds!r}"
            )
        object.__setattr__(self, "clock_jump_threshold_seconds", threshold)
        if not isinstance(self.require_network, bool):
            raise ValueError(f"require_network must be a bool, got {self.require_network!r}")

    @property
    def is_default(self) -> bool:
        return (
            not self.pause_on_battery
            and self.min_battery_percent is None
            and not self.inhibit_suspend_during_delivery
            and not self.require_network
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "pause_on_battery": self.pause_on_battery,
            "min_battery_percent": self.min_battery_percent,
            "inhibit_suspend_during_delivery": self.inhibit_suspend_during_delivery,
            "clock_jump_threshold_seconds": self.clock_jump_threshold_seconds,
            "require_network": self.require_network,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any] | PowerPolicy | None) -> PowerPolicy:
        if data is None:
            return cls()
        if isinstance(data, PowerPolicy):
            return data
        if not isinstance(data, Mapping):
            raise ValueError("power_policy must be a JSON object")
        return cls(
            pause_on_battery=data.get("pause_on_battery", False),  # type: ignore[arg-type]
            min_battery_percent=data.get("min_battery_percent"),  # type: ignore[arg-type]
            inhibit_suspend_during_delivery=data.get("inhibit_suspend_during_delivery", False),  # type: ignore[arg-type]
            clock_jump_threshold_seconds=data.get("clock_jump_threshold_seconds", 30.0),  # type: ignore[arg-type]
            require_network=data.get("require_network", False),  # type: ignore[arg-type]
        )


@dataclass(frozen=True)
class PowerStatus:
    """Observed host battery and connectivity state (``None`` means unknown)."""

    on_battery: bool | None = None
    battery_percent: float | None = None
    network_online: bool | None = None


def read_battery_status() -> tuple[bool | None, float | None]:
    """Read battery plugged/charge state via ``psutil``, degrading to ``(None, None)``."""
    try:
        battery = psutil.sensors_battery()
    except (AttributeError, NotImplementedError, OSError, psutil.Error):
        return None, None
    if battery is None:
        return None, None
    on_battery = (not bool(battery.power_plugged)) if battery.power_plugged is not None else None
    percent = float(battery.percent) if battery.percent is not None else None
    return on_battery, percent


def default_network_probe() -> bool | None:
    """Return True if any non-loopback interface reports ``isup``, or ``None`` if unknown."""
    try:
        stats = psutil.net_if_stats()
    except (AttributeError, NotImplementedError, OSError, psutil.Error):
        return None
    if not stats:
        return None
    saw_non_loopback = False
    for name, info in stats.items():
        lowered = str(name).lower()
        if lowered in {"lo", "lo0"} or lowered.startswith("loopback"):
            continue
        saw_non_loopback = True
        if bool(getattr(info, "isup", False)):
            return True
    return False if saw_non_loopback else None


def read_power_status(
    *,
    network_probe: Callable[[], bool | None] | None = None,
    check_network: bool = False,
) -> PowerStatus:
    on_battery, battery_percent = read_battery_status()
    online: bool | None = None
    if check_network or network_probe is not None:
        probe = network_probe if network_probe is not None else default_network_probe
        try:
            online = probe()
        except Exception as exc:
            _log.debug("Network probe failed: %s", exc)
            online = None
    return PowerStatus(
        on_battery=on_battery,
        battery_percent=battery_percent,
        network_online=online,
    )


def evaluate_power_policy(policy: PowerPolicy, status: PowerStatus) -> tuple[bool, str]:
    """Evaluate ``policy`` against ``status``; unknown sensors fail open cleanly."""
    if policy.pause_on_battery and status.on_battery is True:
        return False, "Automatic delivery paused while running on battery."
    if (
        policy.min_battery_percent is not None
        and status.on_battery is True
        and status.battery_percent is not None
        and status.battery_percent <= policy.min_battery_percent
    ):
        return (
            False,
            f"Battery level ({status.battery_percent:.0f}%) is at or below "
            f"minimum threshold ({policy.min_battery_percent}%).",
        )
    if policy.require_network and status.network_online is False:
        return False, "Network appears offline; withholding automatic delivery."
    return True, ""


@dataclass(frozen=True)
class ClockJumpEvent:
    """Detected suspend/resume gap or wall-clock shift between ticks."""

    kind: str  # "suspend_resume" | "wall_clock_shift"
    wall_delta: float
    monotonic_delta: float
    detected_at_utc: str


class ClockDriftMonitor:
    """Pair monotonic durations with UTC wall clock to detect suspend/resume and NTP shifts."""

    def __init__(
        self,
        *,
        threshold_seconds: float = 30.0,
        wall_clock: Callable[[], float] = time.time,
        monotonic_clock: Callable[[], float] = time.monotonic,
    ) -> None:
        threshold = float(threshold_seconds)
        if not math.isfinite(threshold) or threshold <= 0.0:
            raise ValueError(f"threshold_seconds must be finite and > 0, got {threshold_seconds!r}")
        self.threshold_seconds = threshold
        self._wall_clock = wall_clock
        self._mono_clock = monotonic_clock
        self._prev_wall = float(self._wall_clock())
        self._prev_mono = float(self._mono_clock())

    def check(self, *, expected_interval: float | None = None) -> ClockJumpEvent | None:
        """Compare elapsed wall and monotonic clocks since the previous sample."""
        wall_now = float(self._wall_clock())
        mono_now = float(self._mono_clock())
        wall_delta = wall_now - self._prev_wall
        mono_delta = mono_now - self._prev_mono
        self._prev_wall = wall_now
        self._prev_mono = mono_now

        drift = abs(wall_delta - mono_delta)
        if expected_interval is not None:
            expected = max(0.0, float(expected_interval))
            if mono_delta >= expected + self.threshold_seconds or (
                wall_delta >= expected + self.threshold_seconds
                and wall_delta - mono_delta >= self.threshold_seconds
            ):
                return ClockJumpEvent(
                    kind="suspend_resume",
                    wall_delta=wall_delta,
                    monotonic_delta=mono_delta,
                    detected_at_utc=utc_iso(wall_now),
                )
        if drift >= self.threshold_seconds:
            return ClockJumpEvent(
                kind="wall_clock_shift",
                wall_delta=wall_delta,
                monotonic_delta=mono_delta,
                detected_at_utc=utc_iso(wall_now),
            )
        return None

    def remaining_seconds(self, target_utc_epoch: float) -> float:
        """Return remaining wait seconds until a UTC epoch deadline."""
        return max(0.0, float(target_utc_epoch) - float(self._wall_clock()))

    @staticmethod
    def utc_iso(ts: float | None = None) -> str:
        return utc_iso(ts)


class NetworkMonitor:
    """Detect offline-to-online network transitions using a lightweight local probe."""

    def __init__(self, *, probe: Callable[[], bool | None] | None = None) -> None:
        self._probe = probe if probe is not None else default_network_probe
        self._last_online: bool | None = None

    def check_online(self) -> bool | None:
        try:
            online = self._probe()
        except Exception as exc:
            _log.debug("Network probe failed: %s", exc)
            online = None
        self._last_online = online
        return online

    def check_reconnected(self) -> bool:
        previous = self._last_online
        current = self.check_online()
        return previous is False and current is True


class SuspendInhibitor:
    """Opt-in Linux ``systemd-inhibit`` guard that degrades gracefully when unavailable."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        reason: str = "Delivering Recharge AI-task action",
    ) -> None:
        self.enabled = bool(enabled)
        self.reason = str(reason or "Delivering Recharge AI-task action")
        self._proc: subprocess.Popen[bytes] | None = None

    @property
    def active(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def __enter__(self) -> SuspendInhibitor:
        if not self.enabled or sys.platform != "linux":
            return self
        exe = shutil.which("systemd-inhibit")
        if not exe:
            _log.debug("systemd-inhibit not found; continuing without suspend inhibitor")
            return self
        argv = [
            exe,
            "--what=sleep",
            "--mode=block",
            "--who=recharge-ai-task",
            f"--why={self.reason}",
            sys.executable,
            "-c",
            "import sys; sys.stdin.read()",
        ]
        try:
            self._proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            _log.debug("Could not start systemd-inhibit: %s", exc)
            self._proc = None
        return self

    def __exit__(
        self,
        _exc_type: type[BaseException] | None,
        _exc: BaseException | None,
        _tb: TracebackType | None,
    ) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass
            except OSError:
                pass


def install_shutdown_handlers(on_shutdown: Callable[[], None]) -> bool:
    """Install ``SIGTERM``/``SIGINT`` handlers on the main thread for graceful checkpointing."""
    if threading.current_thread() is not threading.main_thread():
        return False
    fired = False
    lock = threading.Lock()
    previous_handlers: dict[int, Any] = {}

    def _handle(signum: int, frame: Any) -> None:
        nonlocal fired
        with lock:
            should_run = not fired
            fired = True
        if should_run:
            try:
                on_shutdown()
            except Exception:
                _log.exception("Graceful shutdown handler failed")
        prev = previous_handlers.get(signum)
        if callable(prev):
            prev(signum, frame)

    installed = False
    for name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            previous_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle)
            installed = True
        except (OSError, ValueError):
            continue
    return installed
