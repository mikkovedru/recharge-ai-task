"""Continue exact saved CLI chats and verify native prompt acceptance."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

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


def antigravity_acp_command(target, *, log_file):
    config = AppConfig.load()
    from .antigravity import discover_antigravity
    executable = discover_antigravity(config.antigravity_path)
    instance = Path(target.instance).resolve()
    args = [
        executable,
        "acp",
        f"--gemini-dir={instance.parent}",
        f"--app-data-dir={instance.name}",
        f"--cli_log_file={log_file}",
        "--stdio",
    ]
    return args, dict(os.environ)


def _sqlite_step_count(db_path):
    try:
        with closing(sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=1)) as db:
            row = db.execute("SELECT COUNT(*) FROM steps").fetchone()
            return int(row[0]) if row else -1
    except (sqlite3.Error, OSError):
        return -1


def _acp_permission_response(req_id, params):
    """Decline interactive permission prompts without hanging or escalating privileges."""
    options = (params or {}).get("options") if isinstance(params, dict) else None
    if isinstance(options, list):
        for opt in options:
            if isinstance(opt, dict) and opt.get("kind") == "reject_once" and opt.get("optionId"):
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"outcome": {"outcome": "selected", "optionId": opt["optionId"]}},
                }
    return {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}}


def _terminate_process(process):
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=3)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=2)
        except (OSError, subprocess.TimeoutExpired):
            pass


_ACP_ACCEPT_UPDATES = frozenset({
    "agent_thought_chunk",
    "agent_message_chunk",
    "tool_call",
    "tool_call_update",
    "user_message_chunk",
    "plan",
})


def _continue_antigravity_acp(fresh, message, *, timeout=45):
    """Continue a saved Antigravity Desktop chat headlessly via `agy acp`."""
    if fresh.cwd and not Path(fresh.cwd).is_dir():
        raise RuntimeError("This chat's project directory is unavailable")
    work_dir = fresh.cwd if fresh.cwd else str(Path.home())

    with _lock:
        if active_session(fresh):
            raise RuntimeError("Another headless continuation is already running for this Antigravity chat")
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        claim = _claim_session(fresh, directory)
        try:
            descriptor, filename = tempfile.mkstemp(
                prefix=time.strftime("%Y-%m-%d_") + "antigravity-acp-", suffix=".log", dir=directory
            )
        except Exception:
            os.close(claim)
            raise
        cli_log = filename[:-4] + "-cli.log"
        try:
            args, env = antigravity_acp_command(fresh, log_file=cli_log)
            output = os.fdopen(descriptor, "w", encoding="utf-8")
        except Exception:
            try:
                os.close(descriptor)
            except OSError:
                pass
            Path(filename).unlink(missing_ok=True)
            os.close(claim)
            raise
        try:
            process = subprocess.Popen(
                args,
                cwd=work_dir,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=sys.platform != "win32",
                **({"pass_fds": (claim,)} if sys.platform != "win32" else {}),
            )
        except Exception:
            output.close()
            os.close(claim)
            raise
        _jobs[fresh.key] = process

    stdin_lock = threading.Lock()
    cond = threading.Condition()
    state = {
        "responses": {},
        "prompt_sent": False,
        "accepted": False,
        "prompt_error": "",
        "reader_done": False,
        "close_sent": False,
    }

    def send_json(payload):
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        with stdin_lock:
            if process.stdin is None or process.stdin.closed:
                raise RuntimeError("Antigravity ACP stdin closed unexpectedly")
            process.stdin.write(line)
            process.stdin.flush()

    def reader():
        try:
            assert process.stdout is not None
            for raw in process.stdout:
                output.write(raw)
                output.flush()
                stripped = raw.strip()
                if not stripped.startswith("{"):
                    continue
                try:
                    msg = json.loads(stripped)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if "method" in msg and "id" in msg:
                    method = msg.get("method")
                    req_id = msg.get("id")
                    if method == "session/request_permission":
                        reply = _acp_permission_response(req_id, msg.get("params"))
                        output.write(json.dumps({"recharge_acp_reply": reply}) + "\n")
                        output.flush()
                    else:
                        reply = {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported client method {method}"}}
                    try:
                        send_json(reply)
                    except OSError:
                        pass
                    continue
                if "method" in msg:
                    if msg.get("method") == "session/update":
                        update = (msg.get("params") or {}).get("update")
                        if isinstance(update, dict) and update.get("sessionUpdate") in _ACP_ACCEPT_UPDATES:
                            with cond:
                                if state["prompt_sent"]:
                                    state["accepted"] = True
                                    cond.notify_all()
                    continue
                rid = msg.get("id")
                if rid is not None:
                    should_close = False
                    with cond:
                        state["responses"][rid] = msg
                        if rid == 3 and state["prompt_sent"]:
                            if "error" in msg:
                                err = msg["error"]
                                detail = err.get("message") if isinstance(err, dict) else str(err)
                                state["prompt_error"] = str(detail or "ACP prompt failed").strip()
                            else:
                                state["accepted"] = True
                            if not state["close_sent"]:
                                state["close_sent"] = True
                                should_close = True
                        cond.notify_all()
                    if should_close:
                        try:
                            send_json({"jsonrpc": "2.0", "id": 4, "method": "session/close", "params": {"sessionId": fresh.id}})
                        except (OSError, RuntimeError):
                            pass
                        with stdin_lock:
                            try:
                                if process.stdin is not None:
                                    process.stdin.close()
                            except OSError:
                                pass
        finally:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _terminate_process(process)
            try:
                output.close()
            except OSError:
                pass
            try:
                os.close(claim)
            except OSError:
                pass
            with _lock:
                if _jobs.get(fresh.key) is process:
                    _jobs.pop(fresh.key, None)
            with cond:
                state["reader_done"] = True
                cond.notify_all()

    threading.Thread(target=reader, daemon=True).start()

    def wait_rpc(rid, step_deadline, label):
        while True:
            with cond:
                if rid in state["responses"]:
                    return state["responses"][rid]
                if state["reader_done"]:
                    raise RuntimeError(f"Antigravity ACP exited during {label}. See {filename}")
                remaining = step_deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"Antigravity ACP timed out during {label}. See {filename}")
                cond.wait(min(0.2, remaining))

    deadline = time.monotonic() + timeout
    try:
        send_json({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": 1, "clientCapabilities": {}}})
        init_resp = wait_rpc(1, min(deadline, time.monotonic() + 20), "initialize")
        if "error" in init_resp:
            err = init_resp["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"Antigravity ACP initialize failed: {detail}. See {filename}")

        send_json({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "session/resume",
            "params": {"sessionId": fresh.id, "cwd": work_dir, "mcpServers": []},
        })
        resume_resp = wait_rpc(2, min(deadline, time.monotonic() + 25), "session/resume")
        if "error" in resume_resp:
            err = resume_resp["error"]
            detail = err.get("message") if isinstance(err, dict) else str(err)
            raise RuntimeError(f"Antigravity ACP could not open chat {fresh.id}: {detail}. See {filename}")
    except Exception:
        _terminate_process(process)
        raise

    before_steps = _sqlite_step_count(fresh.endpoint)
    with cond:
        state["prompt_sent"] = True
    try:
        send_json({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": fresh.id, "prompt": [{"type": "text", "text": message}]},
        })
    except Exception as exc:
        _terminate_process(process)
        raise RuntimeError(f"Could not submit prompt to Antigravity ACP: {exc}. See {filename}") from exc

    while True:
        with cond:
            if state["prompt_error"]:
                err_msg = state["prompt_error"]
                if before_steps >= 0 and _sqlite_step_count(fresh.endpoint) > before_steps:
                    raise DeliveryUncertain(
                        f"Antigravity ACP recorded steps before returning an error ({err_msg}). Check {filename} before retrying."
                    )
                _terminate_process(process)
                raise RuntimeError(f"Antigravity ACP rejected the continuation: {err_msg}. See {filename}")
            if state["accepted"]:
                return f"Antigravity accepted the message in Desktop chat {fresh.id} via ACP"
            done = state["reader_done"]
        if before_steps >= 0 and _sqlite_step_count(fresh.endpoint) > before_steps:
            return f"Antigravity accepted the message in Desktop chat {fresh.id} via ACP"
        if done:
            raise RuntimeError(f"Antigravity ACP exited before prompt acceptance. See {filename}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeliveryUncertain(
                f"Antigravity ACP started the continuation but acceptance is unconfirmed. Check {filename} before retrying."
            )
        with cond:
            cond.wait(min(0.1, remaining))


def _deliver_antigravity_desktop(fresh, message, *, manual=False, enter_presses=1, key_delay=0.12, timeout=45):
    from .antigravity import match_window_session
    from .target_delivery import DeliverySkipped, _send_window
    from .targets import discover_windows

    if not manual and fresh.task_status in {"Running", "Stopping"}:
        raise DeliverySkipped("skip automatic message: task is already running", target=fresh)
    if not manual and fresh.goal_status in {"Complete", "Paused"}:
        raise DeliverySkipped(
            f"skip automatic message: goal is {fresh.goal_status.lower()}",
            terminal_state="complete" if fresh.goal_status == "Complete" else "",
            target=fresh,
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
                _send_window(win, message, enter_presses, key_delay)
                return f"Antigravity Desktop window accepted the message for active chat {fresh.id}"
    return _continue_antigravity_acp(fresh, message, timeout=timeout)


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
