"""Continue exact saved CLI chats and verify native prompt acceptance."""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

import psutil

from .acp_delivery import (
    ACP_ACCEPT_UPDATES as _ACP_ACCEPT_UPDATES,
    acp_permission_response as _acp_permission_response,
    antigravity_acp_command,
    antigravity_delivery_confirmed as _antigravity_delivery_confirmed,
    antigravity_delivery_snapshot as _antigravity_delivery_snapshot,
    continue_antigravity_acp,
    sqlite_user_input_count as _sqlite_user_input_count,
    terminate_process as _terminate_process,
)
from .config import AppConfig, config_dir
from .domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProviderUnavailable,
    SessionBusy,
)
from .domain.timeouts import HEADLESS_SESSION_TIMEOUTS
from .provider_registry import assert_safe_provider_command
from .session_catalog import validate_session

_log = logging.getLogger("recharge-ai-task.session_delivery")

_lock = threading.RLock()
_jobs = {}

CLAUDE_NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "agents",
    "attach",
    "auth",
    "auto-mode",
    "daemon",
    "doctor",
    "gateway",
    "import",
    "install",
    "kill",
    "logs",
    "mcp",
    "plugin",
    "plugins",
    "purge",
    "respawn",
    "rm",
    "schema",
    "setup-token",
    "stop",
    "ultrareview",
    "update",
    "upgrade",
    "usage",
})

MUSE_NONINTERACTIVE_SUBCOMMANDS = frozenset({
    "acp",
    "auth",
    "config",
    "export",
    "init",
    "login",
    "logout",
    "mcp",
    "model-profile",
    "mxp",
    "plugins",
    "sandbox",
    "schema",
    "serve",
    "session-message",
    "sessions",
    "skills",
    "trace",
    "usage",
    "voice",
})


def _claude_session_for_pid(home, pid):
    if not home or type(pid) is not int or pid <= 0:
        return ""
    sessions_dir = Path(home) / "sessions"
    entry = sessions_dir / f"{pid}.json"
    try:
        if not entry.is_file() or entry.is_symlink() or not entry.resolve().is_relative_to(Path(home).resolve()):
            return ""
        data = json.loads(entry.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return ""
    if isinstance(data, dict) and data.get("pid") == pid and isinstance(data.get("sessionId"), str):
        return data["sessionId"]
    return ""


def _extract_flag_values(args, flags):
    values = []
    prefixes = tuple(flag + "=" for flag in flags if flag.startswith("-"))
    for i, arg in enumerate(args):
        if arg in flags and i + 1 < len(args):
            values.append(args[i + 1])
        elif prefixes and arg.startswith(prefixes):
            values.append(arg.split("=", 1)[1])
    return values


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
        elif target.provider == "opencode":
            if name not in {"opencode", "opencode.exe"}:
                continue
        elif target.provider == "gemini":
            if name not in {"gemini", "gemini.exe", "gemini.cmd", "node"}:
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
            if target.provider == "claude":
                if any(arg in ("--version", "--help", "-h", *CLAUDE_NONINTERACTIVE_SUBCOMMANDS) for arg in args[1:2]):
                    continue
                if any(arg in ("--version", "--help") for arg in args[1:]):
                    continue
                ids = _extract_flag_values(args, ("--resume", "-r", "--session-id", "resume"))
                pid_session = _claude_session_for_pid(target.instance, getattr(process, "pid", None))
                if pid_session:
                    ids.append(pid_session)
                if target.id in ids:
                    return True
                if not ids and target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                    return True  # An interactive owner with an unknown chat is unsafe to duplicate.
                continue
            if target.provider == "gemini":
                if name == "node" and not any("gemini" in arg.lower() for arg in args[:2]):
                    continue
                if any(arg in ("--version", "--help", "-h") for arg in args[1:]):
                    continue
                ids = []
                bare_resume = False
                for index, arg in enumerate(args):
                    if arg in ("--resume", "-r"):
                        following = args[index + 1] if index + 1 < len(args) else ""
                        if following and not following.startswith("-"):
                            ids.append(following)
                        else:
                            bare_resume = True  # `--resume` alone means latest in this directory.
                    elif arg.startswith(("--resume=", "-r=")):
                        ids.append(arg.split("=", 1)[1])
                if target.id in ids:
                    return True
                if bare_resume or not ids:
                    if target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                        return True  # An interactive owner with an unknown chat is unsafe to duplicate.
                continue
            if target.provider == "opencode":
                from .opencode import NONINTERACTIVE_SUBCOMMANDS
                ignored_commands = NONINTERACTIVE_SUBCOMMANDS - {"run", "attach"}
                if any(arg in ("--version", "--help", "-h", *ignored_commands) for arg in args[1:2]):
                    continue
                if any(arg in ("--version", "--help") for arg in args[1:]):
                    continue
                # Only an explicit session flag proves ownership of this chat;
                # `--continue` carries no session identity.
                ids = _extract_flag_values(args, ("--session", "-s"))
                if target.id in ids:
                    return True
                if "--session" in args or "-s" in args or any(a.startswith("--session=") for a in args):
                    continue  # A different explicit chat; this one is free.
                if target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                    return True  # An interactive owner with an unknown chat is unsafe to duplicate.
                continue
            if any(arg in ("--version", "--help", "-h", *MUSE_NONINTERACTIVE_SUBCOMMANDS) for arg in args[1:2]):
                continue
            if any(arg in ("--version", "--help", "usage", "schema", "auth") for arg in args[1:]):
                continue
            if len(args) > 2 and args[1] == "attach":
                refs = [arg for arg in args[2:] if not arg.startswith("-")]
                if target.id in refs:
                    return True
                if refs:
                    try:
                        uuid.UUID(refs[0])
                    except ValueError:
                        if target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                            return True
                    else:
                        continue
            ids = _extract_flag_values(args, ("--resume", "-r", "--session-id", "resume"))
            if target.id in ids:
                return True
            if not ids and target.cwd and Path(process.cwd()).resolve() == Path(target.cwd).resolve():
                return True  # An interactive owner with an unknown chat is unsafe to duplicate.
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, OSError):
            raise RuntimeError("Cannot verify an existing provider process; open its terminal before continuing")
    return False


def _opencode_env(target):
    """Point OpenCode at the data home that owns this chat (its parent is XDG_DATA_HOME).

    OpenCode locates the project from ``PWD`` when attaching to its
    background service, so a changed process cwd alone is not enough:
    ``PWD`` must name the chat's directory or the run lands in the wrong
    project (verified live against OpenCode v2.0.27).
    """
    env = dict(os.environ)
    instance = Path(target.instance).expanduser() if target.instance else None
    if instance is not None and instance.name == "opencode":
        env["XDG_DATA_HOME"] = str(instance.parent)
    elif instance is not None:
        env["OPENCODE_DATA_HOME"] = str(instance)
    if target.cwd and Path(target.cwd).is_dir():
        env["PWD"] = str(Path(target.cwd).resolve())
    return env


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
    elif target.provider == "opencode":
        from .opencode import discover_opencode
        executable = discover_opencode(config.opencode_path)
        args = ([executable, "--session", target.id] if message is None else
                [executable, "api", "post", f"/api/session/{target.id}/prompt",
                 "--data", json.dumps({"text": message}, ensure_ascii=False)])
        env = _opencode_env(target)
    elif target.provider == "gemini":
        from .google_ai import discover_google_cli
        executable = discover_google_cli("gemini", config.gemini_path)
        args = ([executable, "--resume", target.id] if message is None else
                [executable, "--resume", target.id, "--output-format", "stream-json",
                 "-p", message])
        env = {**os.environ, "GEMINI_CLI_HOME": str(Path(target.instance).expanduser().parent)}
    else:
        raise ValueError("Unsupported CLI session provider")
    # Saved general CLI arguments can name a different session or change its
    # permissions. Exact-chat delivery uses only the native resume arguments.
    return args, env


def open_session(target):
    fresh = validate_session(target)
    if is_antigravity_desktop_session(fresh):
        from .antigravity_navigation import reveal_exact_desktop_chat, verified_navigation_window
        from .targets import discover_windows
        window = verified_navigation_window()
        if window is not None:
            reveal_exact_desktop_chat(window, fresh)
            return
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
    return (record.get("session_id") == target.id and (
            (record.get("type") == "result" and record.get("is_error") is False)
            or record.get("type") == "assistant"))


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


def _claude_result_error(record):
    if record.get("type") == "result" and record.get("is_error") is True:
        detail = str(record.get("result") or record.get("error") or "").strip()
        return detail or "Claude returned an error before prompt acceptance"
    return ""


def _muse_result_error(record):
    payload_type = str(record.get("payload_type") or "")
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    event = payload.get("event") if isinstance(payload.get("event"), dict) else {}
    if payload_type in ("run.lifecycle.failed", "turn.error", "error") or record.get("type") == "error":
        detail = (
            payload.get("error")
            or payload.get("message")
            or event.get("error")
            or event.get("message")
            or record.get("error")
            or record.get("message")
            or ""
        )
        if isinstance(detail, dict):
            detail = detail.get("message") or detail.get("detail") or ""
        text = str(detail).strip()
        return text or "Muse returned an error before prompt acceptance"
    return ""


def _claude_message_matches(content, message):
    if isinstance(content, str):
        return content == message
    if isinstance(content, list):
        parts = [p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") == "text"]
        if parts:
            return "".join(parts) == message or "\n".join(parts) == message
    return False


def _antigravity_result_error(record):
    if record.get("event") == "result":
        result = record.get("result") or {}
        if isinstance(result, dict) and result.get("status") == "ERROR":
            detail = str(result.get("error") or "").strip()
            return detail or "Antigravity returned an error before prompt acceptance"
    return ""


def _continue_antigravity_acp(fresh, message, *, timeout=HEADLESS_SESSION_TIMEOUTS.admission):
    """Continue a saved Antigravity Desktop chat headlessly via `agy acp`."""
    return continue_antigravity_acp(
        fresh,
        message,
        timeout=timeout,
        lock=_lock,
        jobs=_jobs,
        active_session_fn=active_session,
        claim_session_fn=_claim_session,
        command_fn=antigravity_acp_command,
        user_input_count_fn=_sqlite_user_input_count,
        permission_response_fn=_acp_permission_response,
    )


def _insert_antigravity_cdp(win, fresh, message, shortcut, *, enter_presses=1, key_delay=0.12):
    """Verify the desktop composer, enter browser key events, and submit once."""
    from .antigravity_cdp import AntigravityCDPComposer
    from .target_delivery import _press_window_submit

    if enter_presses != 1:
        raise ProviderUnavailable("The verified Antigravity composer requires exactly one submit")
    normalized_message = message.replace("\r\n", "\n").replace("\r", "\n")

    def check_focus():
        active = subprocess.check_output(["xdotool", "getactivewindow"], text=True,
                                         timeout=HEADLESS_SESSION_TIMEOUTS.connection).strip()
        if active != win.id:
            raise SessionBusy("Focus moved away from the selected Antigravity window")

    composer = AntigravityCDPComposer(win, fresh)
    try:
        check_focus()
        composer.prepare()
        try:
            check_focus()
            composer.native_input(normalized_message)
            composer.verify_inserted()
            check_focus()
            _press_window_submit(win, shortcut, enter_presses, key_delay, check_focus=check_focus)
        except ProviderUnavailable:
            raise
        except Exception as exc:
            raise DeliveryUncertain("Antigravity input was entered but submission could not be verified; inspect the chat before retrying") from exc
    finally:
        composer.close()


def _send_and_verify_antigravity_window(win, fresh, message, *, enter_presses=1, key_delay=0.12, verify_timeout=HEADLESS_SESSION_TIMEOUTS.verification):
    from .antigravity import antigravity_send_shortcut
    from .session_catalog import _read_antigravity_sessions
    from .target_delivery import _press_window_submit, _send_window

    prefix = re.sub(r"(?:\.{3}|…)\s*$", "", win.title.strip()).strip()
    sessions = _read_antigravity_sessions(fresh.instance, desktop=True)
    matching = [item for item in sessions if item.status == "Open in Antigravity Desktop"
                and prefix and item.title.startswith(prefix)]
    if (not prefix or prefix.lower() == "antigravity" or len(matching) != 1
            or matching[0].id != fresh.id):
        raise ProviderUnavailable("Cannot verify the exact active Antigravity chat for this window")
    before = _antigravity_delivery_snapshot(fresh.endpoint, fresh.instance, fresh.id)
    configured = antigravity_send_shortcut()
    from .wayland_input import NativeComposerUnavailable
    used_cdp = False
    try:
        if getattr(_send_window, "__module__", "") == "recharge_ai_task.target_delivery":
            _send_window(win, message, enter_presses, key_delay, submit_shortcut=configured or "enter")
        else:
            _send_window(win, message, enter_presses, key_delay)
    except NativeComposerUnavailable:
        if not sys.platform.startswith("linux") or win.instance.startswith("atspi:"):
            raise
        _insert_antigravity_cdp(win, fresh, message, configured or "enter",
                                enter_presses=enter_presses, key_delay=key_delay)
        used_cdp = True

    started = time.monotonic()
    deadline = started + max(0.2, verify_timeout)
    tried_mod_fallback = False
    while True:
        after = _antigravity_delivery_snapshot(fresh.endpoint, fresh.instance, fresh.id)
        if _antigravity_delivery_confirmed(before, after):
            return f"Antigravity Desktop window accepted the message for active chat {fresh.id}"
        now = time.monotonic()
        if now >= deadline:
            break
        if (not used_cdp and configured in ("", "modEnter") and not tried_mod_fallback and not win.instance.startswith("atspi:")
                and now - started >= min(1.5, verify_timeout / 2)):
            tried_mod_fallback = True
            try:
                if sys.platform == "win32":
                    import ctypes
                    hwnd = int(win.id)
                    if ctypes.windll.user32.GetForegroundWindow() == hwnd:
                        _press_window_submit(win, "modEnter", 1, key_delay)
                else:
                    active = subprocess.check_output(["xdotool", "getactivewindow"], text=True, timeout=HEADLESS_SESSION_TIMEOUTS.connection).strip()
                    if active == win.id:
                        _press_window_submit(win, "modEnter", 1, key_delay)
            except (OSError, ValueError, RuntimeError) as exc:
                _log.debug("Ignoring optional Antigravity ACP mode switch failure: %s", exc)
        time.sleep(min(0.15, max(0.01, deadline - time.monotonic())))

    raise DeliveryUncertain(
        f"Antigravity Desktop did not confirm that the message was sent to chat {fresh.id}; "
        "the text may remain unsent in the input box. Check the chat and send shortcut settings before retrying."
    )


def deliver_antigravity_window(win, message, *, enter_presses=1, key_delay=0.12, verify_timeout=HEADLESS_SESSION_TIMEOUTS.verification):
    from .antigravity import antigravity_app_home, match_window_session
    from .session_catalog import _read_antigravity_sessions

    matched = None
    try:
        desktop_sessions = _read_antigravity_sessions(antigravity_app_home(), desktop=True)
        matched = match_window_session(win.title, desktop_sessions)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        _log.debug("Could not match Antigravity desktop window to a saved session: %s", exc)
        matched = None
    if matched is not None and matched.endpoint and Path(matched.endpoint).is_file():
        return _send_and_verify_antigravity_window(
            win, matched, message,
            enter_presses=enter_presses, key_delay=key_delay, verify_timeout=verify_timeout,
        )
    raise ProviderUnavailable("Cannot verify the exact active Antigravity chat for this window")


def _deliver_antigravity_desktop(fresh, message, *, manual=False, enter_presses=1, key_delay=0.12, timeout=HEADLESS_SESSION_TIMEOUTS.admission):
    from dataclasses import replace
    from .antigravity import match_window_session
    from .antigravity_navigation import reveal_exact_desktop_chat, verified_navigation_window
    from .target_delivery import DeliverySkipped
    from .targets import discover_windows

    def check_automatic_guards(target):
        if not manual and target.task_status in {"Running", "Stopping"}:
            raise DeliverySkipped("skip automatic message: task is already running", target=target)
        if not manual and target.goal_status in {"Complete", "Paused"}:
            raise DeliverySkipped(
                f"skip automatic message: goal is {target.goal_status.lower()}",
                terminal_state="complete" if target.goal_status == "Complete" else "",
                target=target,
            )

    check_automatic_guards(fresh)
    window = verified_navigation_window()
    if window is not None:
        window, refreshed = reveal_exact_desktop_chat(window, fresh)
        refreshed = replace(refreshed.with_policy(fresh.policy), tracking_key=fresh.tracking_key)
        check_automatic_guards(refreshed)
        return _send_and_verify_antigravity_window(
            window, refreshed, message, enter_presses=enter_presses, key_delay=key_delay,
        )
    if fresh.status == "Open in Antigravity Desktop":
        windows = discover_windows("antigravity")
        matched_windows = [win for win in windows if match_window_session(win.title, [fresh]) is fresh]
        if len(matched_windows) == 1:
            win = matched_windows[0]
            can_window_input = (
                sys.platform == "win32"
                or win.instance.startswith("atspi:")
                or bool(shutil.which("xdotool"))
            )
            if can_window_input:
                return _send_and_verify_antigravity_window(
                    win, fresh, message,
                    enter_presses=enter_presses, key_delay=key_delay,
                )
    return _continue_antigravity_acp(fresh, message, timeout=timeout)


def _opencode_error_from_log(filename):
    found = ""
    try:
        with open(filename, "r", encoding="utf-8", errors="replace") as stream:
            for line in stream:
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if isinstance(record, dict) and record.get("type") == "error":
                    error = record.get("error") or {}
                    detail = ""
                    if isinstance(error, dict):
                        detail = str(error.get("message") or error.get("type") or "").strip()
                    found = detail or found
    except OSError:
        pass
    return found


def _opencode_api_result(stdout):
    """Extract the admitted message ID from an `opencode api` prompt response."""
    try:
        value = json.loads(stdout)
    except (ValueError, TypeError):
        return ""
    data = value.get("data") if isinstance(value, dict) else None
    if isinstance(data, dict) and isinstance(data.get("id"), str):
        return data["id"]
    return ""


def _opencode_api_unsupported(text):
    lowered = text.lower()
    return ("unknown command" in lowered or "unknown operation" in lowered
            or "no such operation" in lowered or "operation not found" in lowered)


def _opencode_wait_recorded(fresh, before, *, seconds=HEADLESS_SESSION_TIMEOUTS.initialization):
    """Poll until OpenCode persists one more user turn than the snapshot."""
    deadline = time.monotonic() + seconds
    while True:
        from .opencode import user_message_count
        if before < 0 or user_message_count(fresh.instance, fresh.id) > before:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.1)


def _continue_opencode_run(fresh, message, *, timeout, claim):
    """Fallback for OpenCode builds without the V2 session API.

    `opencode run` quotes a single multi-word argument when persisting it,
    so the fallback passes separate words after an option separator and
    rejects whitespace that joining cannot preserve. The snapshot is taken before
    the process starts; taking it afterwards races the recording and
    loses confirmation.
    """
    from .opencode import discover_opencode, user_message_count
    from .config import AppConfig
    executable = discover_opencode(AppConfig.load().opencode_path)
    try:
        prompt_args = _opencode_prompt_args(message)
    except ValueError:
        os.close(claim)
        raise
    args = [executable, "run", "--session", fresh.id, "--format", "json", *prompt_args]
    assert_safe_provider_command("opencode", args)
    env = _opencode_env(fresh)
    directory = config_dir() / "session-runs"
    directory.mkdir(mode=0o700, exist_ok=True)
    try:
        descriptor, filename = tempfile.mkstemp(prefix=time.strftime("%Y-%m-%d_") + "opencode-", suffix=".log", dir=directory)
    except Exception:
        os.close(claim)
        raise
    before = user_message_count(fresh.instance, fresh.id)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            process = subprocess.Popen(args, cwd=fresh.cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
                start_new_session=sys.platform != "win32",
                **({"pass_fds": (claim,)} if sys.platform != "win32" else {}))
    except Exception:
        os.close(claim)
        raise
    with _lock:
        _jobs[fresh.key] = process

    def finish():
        process.wait()
        os.close(claim)
        with _lock:
            if _jobs.get(fresh.key) is process:
                _jobs.pop(fresh.key, None)
    threading.Thread(target=finish, daemon=True).start()

    deadline = time.monotonic() + timeout
    while True:
        rc = process.poll()
        if rc is not None:
            recorded = before >= 0 and user_message_count(fresh.instance, fresh.id) > before
            error = _opencode_error_from_log(filename)
            if rc == 0 and (recorded or before < 0):
                return f"OpenCode accepted the message in saved chat {fresh.id}"
            if rc == 0 and not recorded:
                raise DeliveryUncertain(
                    f"OpenCode finished without recording the message in chat {fresh.id}; "
                    f"check the chat ({filename}) before retrying.")
            if recorded:
                raise RuntimeError(
                    f"OpenCode recorded the message in chat {fresh.id}, but the model provider "
                    f"failed{': ' + error if error else ''}. The message is visible in the chat; "
                    f"see {filename}")
            raise RuntimeError(
                f"OpenCode rejected the continuation{': ' + error if error else ''}. See {filename}")
        if time.monotonic() >= deadline:
            _terminate_process(process)
            if before >= 0 and user_message_count(fresh.instance, fresh.id) > before:
                raise DeliveryUncertain(
                    f"OpenCode recorded the message in chat {fresh.id} but the run did not finish "
                    f"in time; check the chat before retrying. See {filename}")
            raise RuntimeError(f"OpenCode timed out before recording the message. See {filename}")
        time.sleep(0.1)


def _opencode_prompt_args(message):
    if message != " ".join(message.split()):
        raise ValueError("This OpenCode build cannot preserve message whitespace through its CLI fallback; upgrade to a build with the session API")
    return ["--", *message.split()]


def _continue_opencode(fresh, message, *, timeout=HEADLESS_SESSION_TIMEOUTS.completion, manual=False):
    """Continue a saved OpenCode chat through the V2 session API.

    `POST /api/session/{id}/prompt` admits the exact text (no quoting) and
    returns the admitted message ID; acceptance additionally requires the
    user turn in opencode.db. The snapshot is taken before any process
    starts. Older builds without the API fall back to `opencode run`.
    """
    from .opencode import user_message_count
    if not fresh.cwd or not Path(fresh.cwd).is_dir():
        raise DefinitiveRejection("This chat's project directory is unavailable")
    if not manual and fresh.task_status == "Running":
        from .target_delivery import DeliverySkipped
        raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
    with _lock:
        if active_session(fresh):
            raise SessionBusy("This OpenCode chat is already open or running; use its existing terminal")
        args, env = session_command(fresh, message=message)
        assert_safe_provider_command(fresh.provider, args)
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        claim = _claim_session(fresh, directory)
    before = user_message_count(fresh.instance, fresh.id)
    try:
        try:
            result = subprocess.run(args, cwd=fresh.cwd, env=env, stdin=subprocess.DEVNULL,
                                    capture_output=True, text=True, encoding="utf-8",
                                    errors="replace", timeout=min(timeout, 90))
        except subprocess.TimeoutExpired:
            if before >= 0 and user_message_count(fresh.instance, fresh.id) > before:
                raise DeliveryUncertain(
                    f"OpenCode may have admitted the message in chat {fresh.id} but the "
                    "confirmation timed out; check the chat before retrying.")
            raise ProviderUnavailable("OpenCode API confirmation timed out before the message was recorded.")
        message_id = _opencode_api_result(result.stdout)
        if result.returncode == 0 and message_id:
            if before < 0 or _opencode_wait_recorded(fresh, before):
                return f"OpenCode accepted the message in saved chat {fresh.id} ({message_id})"
            raise DeliveryUncertain(
                f"OpenCode admitted message {message_id} for chat {fresh.id} but the "
                "persisted turn could not be verified; check the chat before retrying.")
        after = user_message_count(fresh.instance, fresh.id)
        if before >= 0 and after > before:
            raise DeliveryUncertain(
                f"OpenCode recorded the message in chat {fresh.id} but admission was not "
                "confirmed; check the chat before retrying.")
        detail = " ".join(((result.stderr or "") + " " + (result.stdout or "")).split())[:300]
        if _opencode_api_unsupported(detail):
            fallback_claim, claim = claim, None
            return _continue_opencode_run(fresh, message, timeout=timeout, claim=fallback_claim)
        raise DefinitiveRejection(
            f"OpenCode API rejected the message{': ' + detail if detail else ''}")
    finally:
        if claim is not None:
            os.close(claim)


def _continue_gemini(fresh, message, *, timeout=HEADLESS_SESSION_TIMEOUTS.completion, manual=False):
    """Continue a saved Gemini chat headlessly with `gemini --resume <id> -p`.

    Acceptance is the streamed user-message event plus the persisted user
    record in the session file; the turn then keeps running in the
    background under the claim lock, so confirmation is prompt instead of
    waiting for the whole model turn to finish.
    """
    from .google_ai import gemini_user_count
    if not fresh.cwd or not Path(fresh.cwd).is_dir():
        raise DefinitiveRejection("This chat's project directory is unavailable")
    if not manual and fresh.task_status == "Running":
        from .target_delivery import DeliverySkipped
        raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
    with _lock:
        if active_session(fresh):
            raise SessionBusy("This Gemini chat is already open or running; use its existing terminal")
        args, env = session_command(fresh, message=message)
        assert_safe_provider_command(fresh.provider, args)
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        claim = _claim_session(fresh, directory)
        try:
            descriptor, filename = tempfile.mkstemp(prefix=time.strftime("%Y-%m-%d_") + "gemini-", suffix=".log", dir=directory)
        except Exception:
            os.close(claim)
            raise
        before_count = gemini_user_count(fresh.endpoint)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                process = subprocess.Popen(args, cwd=fresh.cwd, env=env, stdin=subprocess.DEVNULL,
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

    def recorded():
        return before_count >= 0 and gemini_user_count(fresh.endpoint) > before_count

    def scan_log():
        user_seen = False
        error = ""
        result_ok = False
        try:
            with open(filename, "r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if record.get("type") == "message" and record.get("role") == "user" \
                            and record.get("content") == message:
                        user_seen = True
                    elif record.get("type") == "error" and record.get("severity") == "error":
                        error = str(record.get("message") or "").strip() or error
                    elif record.get("type") == "result":
                        result_ok = record.get("status") == "success"
        except OSError:
            pass
        return user_seen, error, result_ok

    deadline = time.monotonic() + timeout
    while True:
        user_seen, error, result_ok = scan_log()
        if user_seen and recorded():
            return f"Gemini accepted the message in saved chat {fresh.id}"
        rc = process.poll()
        if error and not user_seen:
            raise DefinitiveRejection(f"Gemini rejected the continuation: {error}. See {filename}")
        if rc is not None:
            if recorded() and result_ok:
                return f"Gemini accepted the message in saved chat {fresh.id}"
            if recorded():
                raise DefinitiveRejection(
                    f"Gemini recorded the message in chat {fresh.id}, but the run failed"
                    f"{': ' + error if error else ''}. The message is visible in the chat; "
                    f"see {filename}")
            raise ProviderUnavailable(f"Gemini exited before prompt acceptance{': ' + error if error else ''}. See {filename}")
        if time.monotonic() >= deadline:
            _terminate_process(process)
            if recorded():
                raise DeliveryUncertain(
                    f"Gemini recorded the message in chat {fresh.id} but acceptance was not "
                    f"confirmed in time; check the chat before retrying. See {filename}")
            raise ProviderUnavailable(f"Gemini timed out before recording the message. See {filename}")
        time.sleep(0.1)


def continue_session(target, message, *, timeout=None, manual=False, enter_presses=1, key_delay=0.12):
    """Start the provider's native exact-session resume without changing permissions.

    Process creation alone is not success: require a native prompt record or a
    matching successful result. An uncertain launch is never retried automatically.
    """
    if timeout is None:
        timeout = (
            HEADLESS_SESSION_TIMEOUTS.completion
            if target.provider in ("opencode", "gemini")
            else HEADLESS_SESSION_TIMEOUTS.admission
            if target.provider in ("antigravity", "claude", "muse")
            else HEADLESS_SESSION_TIMEOUTS.initialization
        )
    from dataclasses import replace

    fresh = replace(validate_session(target).with_preferences(target), tracking_key=target.tracking_key)
    if fresh.provider == "opencode":
        return _continue_opencode(fresh, message, timeout=timeout, manual=manual)
    if fresh.provider == "gemini":
        return _continue_gemini(fresh, message, timeout=timeout, manual=manual)
    if is_antigravity_desktop_session(fresh):
        return _deliver_antigravity_desktop(fresh, message, manual=manual,
                                            enter_presses=enter_presses, key_delay=key_delay, timeout=timeout)
    if fresh.provider == "antigravity":
        if not manual and fresh.task_status in {"Running", "Stopping"}:
            from .target_delivery import DeliverySkipped
            raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
        if not manual and fresh.goal_status in {"Complete", "Paused"}:
            from .target_delivery import DeliverySkipped
            raise DeliverySkipped(
                f"skip automatic message: goal is {fresh.goal_status.lower()}",
                terminal_state="complete" if fresh.goal_status == "Complete" else "",
                target=fresh,
            )
        if fresh.cwd and not Path(fresh.cwd).is_dir():
            raise DefinitiveRejection("This chat's project directory is unavailable")
        work_dir = fresh.cwd if fresh.cwd else str(Path.home())
    else:
        if not Path(fresh.cwd).is_dir():
            raise DefinitiveRejection("This chat's project directory is unavailable")
        work_dir = fresh.cwd
    with _lock:
        if active_session(fresh):
            if fresh.provider == "antigravity":
                raise SessionBusy("Another headless continuation is already running for this Antigravity chat")
            raise SessionBusy("This provider already has a live session in this project; use its existing terminal")
        args, env = session_command(fresh, message=message)
        assert_safe_provider_command(fresh.provider, args)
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
    except (OSError, ValueError, LookupError, TypeError, subprocess.SubprocessError) as exc:
        _log.warning("Could not read continuation acceptance log %s: %s", filename, exc)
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
                    elif target.provider == "claude":
                        err = _claude_result_error(record)
                        if err:
                            last_error = err
                    elif target.provider == "muse":
                        err = _muse_result_error(record)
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
                            and _claude_message_matches((record.get("message") or {}).get("content"), message)):
                        return f"Claude accepted the message in saved chat {target.id}"
        if process.poll() is not None:
            if not exited:
                exited = True
                continue  # Read final flushed output once after process exit.
            if last_error:
                raise RuntimeError(f"{target.provider.title()} rejected the continuation: {last_error}. See {filename}")
            raise RuntimeError(f"The native continuation exited before prompt acceptance. See {filename}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeliveryUncertain(f"Native continuation started but acceptance is unconfirmed. Check {filename} before retrying.")
        time.sleep(min(0.02, remaining))
