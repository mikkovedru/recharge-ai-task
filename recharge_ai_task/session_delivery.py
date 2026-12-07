"""Continue exact saved CLI chats and verify native prompt acceptance."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import psutil

from .codex_ipc import DeliveryUncertain
from .config import AppConfig, config_dir
from .session_catalog import validate_session

_lock = threading.RLock()
_jobs = {}


def is_antigravity_desktop_session(target):
    if target.provider != "antigravity" or not target.instance:
        return False
    from .antigravity import antigravity_app_home, antigravity_cli_home
    resolved = Path(target.instance).resolve()
    return resolved == antigravity_app_home().resolve() and resolved != antigravity_cli_home().resolve()


def active_session(target):
    with _lock:
        process = _jobs.get(target.key)
        if process is not None and process.poll() is None:
            return True
    owner = psutil.Process().username()
    if target.provider == "antigravity":
        from .antigravity import NONINTERACTIVE_SUBCOMMANDS
    for process in psutil.process_iter(["name"]):
        name = (process.info.get("name") or "").lower()
        if target.provider == "antigravity":
            if name not in {"agy", "agy.exe"}:
                continue
        elif not name.startswith("claude" if target.provider == "claude" else "muse"):
            continue
        try:
            if process.username() != owner:
                continue
            args = process.cmdline()
            if target.provider == "antigravity":
                if any(arg in ("--version", "--help", "-h", *NONINTERACTIVE_SUBCOMMANDS) for arg in args[1:2]):
                    continue
                if any(arg in ("--version", "--help") for arg in args[1:]):
                    continue
                ids = []
                is_print = False
                for i, arg in enumerate(args):
                    if arg in ("--conversation", "--resume", "-r") and i + 1 < len(args):
                        ids.append(args[i + 1])
                    elif arg.startswith(("--conversation=", "--resume=", "-r=")):
                        ids.append(arg.split("=", 1)[1])
                    if arg in ("--print", "-p", "--prompt") or arg.startswith(("--print=", "-p=", "--prompt=")):
                        is_print = True
                # Interactive `agy` terminals share SQLite WAL safely with headless
                # `--conversation <id> --print=...` delivery; only block an active
                # headless continuation already running on the exact same chat.
                if target.id in ids and is_print:
                    return True
                continue
            if any(arg in ("--version", "--help", "usage", "schema", "auth") for arg in args[1:]):
                continue
            ids = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg in ("--resume", "-r", "--session-id", "resume")]
            if target.id in ids:
                return True
            if not ids and target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                return True  # An interactive owner with an unknown chat is unsafe to duplicate.
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, OSError):
            raise RuntimeError("Cannot verify an existing provider process; open its terminal before continuing")
    return False


def session_command(target, *, message=None):
    config = AppConfig.load()
    if target.provider == "claude":
        from .claude import discover_claude
        executable = discover_claude(config.claude_path)
        args = [executable, "--resume", target.id]
        if message is not None:
            args += ["--print", "--verbose", "--output-format", "stream-json", message]
        env = {**os.environ, "CLAUDE_CONFIG_DIR": target.instance}
    elif target.provider == "muse":
        from .muse import discover_muse
        executable = discover_muse(config.muse_path)
        args = ([executable, "resume", target.id] if message is None else
                [executable, "exec", "--session-id", target.id, "--json", message])
        env = {**os.environ, "XDG_DATA_HOME": str(Path(target.instance).parent), "MUSE_NO_AUTO_UPDATE": "1"}
    elif target.provider == "antigravity":
        from .antigravity import discover_antigravity
        executable = discover_antigravity(config.antigravity_path)
        args = ([executable, "--conversation", target.id] if message is None else
                [executable, "--conversation", target.id, "--output-format", "stream-json", "--print=" + message])
        env = {**os.environ, "ANTIGRAVITY_CLI_HOME": target.instance}
    else:
        raise ValueError("Unsupported CLI session provider")
    # Saved general CLI arguments can name a different session or change its
    # permissions. Exact-chat delivery uses only the native resume arguments.
    return args, env


def open_session(target):
    fresh = validate_session(target)
    if is_antigravity_desktop_session(fresh):
        from .targets import discover_windows
        windows = discover_windows("antigravity")
        if windows and sys.platform.startswith("linux") and shutil.which("xdotool"):
            subprocess.Popen(["xdotool", "windowactivate", windows[0].id],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return
        raise RuntimeError("Open this chat in Antigravity Desktop; agy CLI cannot open desktop-only chats directly")
    args, env = session_command(fresh)
    work_dir = fresh.cwd if fresh.cwd and Path(fresh.cwd).is_dir() else str(Path.home())
    if sys.platform == "win32":
        subprocess.Popen(args, cwd=work_dir, env=env, creationflags=0x00000010)
    else:
        for name, flags in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                            ("konsole", ["-e"]), ("xterm", ["-e"])):
            terminal = shutil.which(name)
            if terminal:
                subprocess.Popen([terminal, *flags, *args], cwd=work_dir, env=env,
                                 start_new_session=True)
                return
        raise RuntimeError("Install a terminal emulator to open this saved chat")


def _accepted(record, target, message):
    if target.provider == "muse":
        stream = record.get("stream") or {}
        payload = record.get("payload") or {}
        return (stream.get("kind") == "session" and stream.get("id") == target.id
                and record.get("payload_type") in ("turn.input.user", "run.lifecycle.started")
                and payload.get("prompt") == message)
    if target.provider == "antigravity":
        if record.get("event") == "step_update":
            step = record.get("step_update") or {}
            return (isinstance(step, dict) and step.get("conversation_id") == target.id
                    and step.get("step_type") == "user_input" and step.get("state") == "DONE")
        if record.get("event") == "result":
            result = record.get("result") or {}
            return (isinstance(result, dict) and result.get("conversation_id") == target.id
                    and result.get("status") == "SUCCESS")
        return False
    return (record.get("session_id") == target.id and record.get("type") == "result"
            and record.get("is_error") is False)


def _claim_session(target, directory):
    key = hashlib.sha256(target.key.encode()).hexdigest()
    descriptor = os.open(directory / (key + ".lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt
            os.write(descriptor, b" ")
            os.lseek(descriptor, 0, 0)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(descriptor)
        raise RuntimeError("This saved chat is already being continued by another worker") from exc
    return descriptor


def _antigravity_result_error(record):
    if record.get("event") == "result":
        result = record.get("result") or {}
        if isinstance(result, dict) and result.get("status") == "ERROR":
            detail = str(result.get("error") or "").strip()
            return detail or "Antigravity returned an error before prompt acceptance"
    return ""


def _deliver_antigravity_desktop(fresh, message, *, manual=False, enter_presses=1, key_delay=0.12):
    from .antigravity import match_window_session
    from .target_delivery import DeliverySkipped, _send_window
    from .targets import discover_windows

    if not manual and fresh.task_status in {"Running", "Stopping"}:
        raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
    if fresh.status != "Open in Antigravity Desktop":
        raise RuntimeError(
            "This Antigravity Desktop chat is not the active tab in the Antigravity window. "
            "Switch to it in Antigravity Desktop before sending, or use an agy CLI chat for direct background delivery."
        )
    windows = discover_windows("antigravity")
    matched_windows = [win for win in windows if match_window_session(win.title, [fresh]) is fresh]
    if len(matched_windows) != 1:
        raise RuntimeError(
            "Could not verify a unique Antigravity Desktop window displaying this exact chat. "
            "Focus this chat in Antigravity Desktop before sending, or use an agy CLI chat for direct background delivery."
        )
    _send_window(matched_windows[0], message, enter_presses, key_delay)
    return f"Antigravity Desktop window accepted the message for active chat {fresh.id}"


def continue_session(target, message, *, timeout=None, manual=False, enter_presses=1, key_delay=0.12):
    """Start the provider's native exact-session resume without changing permissions.

    Process creation alone is not success: require a native prompt record or a
    matching successful result. An uncertain launch is never retried automatically.
    """
    if timeout is None:
        timeout = 45 if target.provider == "antigravity" else 10
    fresh = validate_session(target)
    if is_antigravity_desktop_session(fresh):
        return _deliver_antigravity_desktop(fresh, message, manual=manual,
                                            enter_presses=enter_presses, key_delay=key_delay)
    if fresh.provider == "antigravity":
        if not manual and fresh.task_status in {"Running", "Stopping"}:
            from .target_delivery import DeliverySkipped
            raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
        if fresh.cwd and not Path(fresh.cwd).is_dir():
            raise RuntimeError("This chat's project directory is unavailable")
        work_dir = fresh.cwd if fresh.cwd else str(Path.home())
    else:
        if not Path(fresh.cwd).is_dir():
            raise RuntimeError("This chat's project directory is unavailable")
        work_dir = fresh.cwd
    with _lock:
        if active_session(fresh):
            if fresh.provider == "antigravity":
                raise RuntimeError("Another headless continuation is already running for this Antigravity chat")
            raise RuntimeError("This provider already has a live session in this project; use its existing terminal")
        args, env = session_command(fresh, message=message)
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        claim = _claim_session(fresh, directory)
        try:
            descriptor, filename = tempfile.mkstemp(prefix=time.strftime("%Y-%m-%d_") + fresh.provider + "-", suffix=".log", dir=directory)
        except Exception:
            os.close(claim)
            raise
        try:
            before = Path(fresh.endpoint).stat().st_size
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                process = subprocess.Popen(args, cwd=work_dir, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT,
                    start_new_session=sys.platform != "win32",
                    **({"pass_fds": (claim,)} if sys.platform != "win32" else {}))
        except Exception:
            os.close(claim)
            raise
        _jobs[fresh.key] = process
    def finish():
        process.wait()
        os.close(claim)
        with _lock:
            if _jobs.get(fresh.key) is process:
                _jobs.pop(fresh.key, None)
    threading.Thread(target=finish, daemon=True).start()
    try:
        return _wait_acceptance(fresh, message, process, filename, before, timeout)
    except (DeliveryUncertain, RuntimeError):
        raise
    except Exception as exc:
        raise DeliveryUncertain(f"Continuation launched but acceptance could not be read. Check {filename} before retrying.") from exc


def _wait_acceptance(target, message, process, filename, before, timeout):
    deadline = time.monotonic() + timeout
    offset = 0
    exited = False
    last_error = ""
    while True:
        with open(filename, "r", encoding="utf-8", errors="replace") as stream:
            stream.seek(offset)
            while True:
                line = stream.readline()
                if not line or not line.endswith("\n"):
                    break
                offset = stream.tell()
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    if _accepted(record, target, message):
                        return f"{target.provider.title()} accepted the message in saved chat {target.id}"
                    if target.provider == "antigravity":
                        err = _antigravity_result_error(record)
                        if err:
                            last_error = err
        if target.provider == "claude" and Path(target.endpoint).stat().st_size > before:
            # Claude's transcript is authoritative for the submitted user turn;
            # system/init on stdout only proves initialization, not acceptance.
            with Path(target.endpoint).open("rb") as stream:
                stream.seek(before)
                for line in stream:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if (isinstance(record, dict) and record.get("type") == "user" and record.get("sessionId") == target.id
                            and (record.get("message") or {}).get("content") == message):
                        return f"Claude accepted the message in saved chat {target.id}"
        if process.poll() is not None:
            if not exited:
                exited = True
                continue  # Read final flushed output once after process exit.
            if last_error:
                raise RuntimeError(f"Antigravity rejected the continuation: {last_error}. See {filename}")
            raise RuntimeError(f"The native continuation exited before prompt acceptance. See {filename}")
        if time.monotonic() >= deadline:
            raise DeliveryUncertain(f"Native continuation started but acceptance is unconfirmed. Check {filename} before retrying.")
        time.sleep(.05)
