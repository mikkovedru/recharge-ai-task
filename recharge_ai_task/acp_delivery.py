"""Antigravity ACP JSON-RPC framing, handshake, permission rejection, and delivery."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import quote

from .config import AppConfig, config_dir
from .domain.errors import (
    DefinitiveRejection,
    DeliveryUncertain,
    ProviderUnavailable,
    SessionBusy,
)
from .domain.timeouts import DEFAULT_TIMEOUTS, HEADLESS_SESSION_TIMEOUTS
from .provider_registry import assert_safe_provider_command, get_provider_adapter

_log = logging.getLogger("recharge-ai-task.acp_delivery")

ACP_ACCEPT_UPDATES = frozenset({
    "agent_thought_chunk",
    "agent_message_chunk",
    "tool_call",
    "tool_call_update",
    "user_message_chunk",
    "plan",
})

_ACP_FAILURE_STOP_REASONS = frozenset({"cancelled", "canceled", "refusal", "error"})


def format_jsonrpc_line(payload: dict) -> str:
    """Serialize one JSON-RPC message as a newline-delimited frame."""
    return json.dumps(payload, ensure_ascii=False) + "\n"


def parse_jsonrpc_line(raw: str) -> dict | None:
    """Parse one stdout line as a JSON-RPC object, ignoring non-JSON output."""
    stripped = raw.strip()
    if not stripped.startswith("{"):
        return None
    try:
        msg = json.loads(stripped)
    except ValueError:
        return None
    return msg if isinstance(msg, dict) else None


def jsonrpc_error_detail(msg: dict, default: str = "ACP error") -> str:
    """Extract a human-readable error message from a JSON-RPC error response."""
    err = msg.get("error")
    detail = err.get("message") if isinstance(err, dict) else str(err)
    return str(detail or default).strip()


def antigravity_acp_command(target, *, log_file):
    """Build the ``agy acp --stdio`` argv and environment for a desktop target."""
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


def sqlite_user_input_count(db_path) -> int:
    """Count user-input steps recorded in an Antigravity conversation DB."""
    try:
        with closing(sqlite3.connect(f"file:{quote(str(db_path))}?mode=ro", uri=True, timeout=1)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(steps)")}
            if "step_type" in columns:
                row = db.execute("SELECT COUNT(*) FROM steps WHERE step_type = 14").fetchone()
            else:
                row = db.execute("SELECT COUNT(*) FROM steps").fetchone()
            return int(row[0]) if row else -1
    except (sqlite3.Error, OSError):
        return -1


def antigravity_delivery_snapshot(db_path, app_home, conversation_id) -> dict:
    """Read conversation DB step count and summary metadata before/after delivery."""
    user_steps = sqlite_user_input_count(db_path)
    last_user_input = ""
    run_status = ""
    summary_db = Path(app_home) / "conversation_summaries.db"
    if summary_db.is_file():
        try:
            with closing(sqlite3.connect(f"file:{quote(str(summary_db))}?mode=ro", uri=True, timeout=1)) as db:
                columns = {row[1] for row in db.execute("PRAGMA table_info(conversation_summaries)")}
                wanted = [col for col in ("last_user_input_time", "status") if col in columns]
                if wanted:
                    row = db.execute(
                        f"SELECT {','.join(wanted)} FROM conversation_summaries WHERE conversation_id = ?",
                        (conversation_id,),
                    ).fetchone()
                    if row:
                        values = dict(zip(wanted, row))
                        last_user_input = str(values.get("last_user_input_time") or "")
                        run_status = str(values.get("status") or "")
        except (sqlite3.Error, OSError):
            pass
    return {
        "user_steps": user_steps,
        "last_user_input_time": last_user_input,
        "run_status": run_status,
    }


def antigravity_delivery_confirmed(before: dict, after: dict) -> bool:
    """Return True when any delivery snapshot signal advances past ``before``."""
    if before["user_steps"] >= 0 and after["user_steps"] > before["user_steps"]:
        return True
    if after["last_user_input_time"] and after["last_user_input_time"] != before["last_user_input_time"]:
        return True
    if before["run_status"] != "CASCADE_RUN_STATUS_RUNNING" and after["run_status"] == "CASCADE_RUN_STATUS_RUNNING":
        return True
    return False


def acp_permission_response(req_id, params) -> dict:
    """Decline interactive permission prompts per the adapter permission contract."""
    if not get_provider_adapter("antigravity").permission_contract.reject_interactive_permission_prompts:
        return {"jsonrpc": "2.0", "id": req_id, "result": {"outcome": {"outcome": "cancelled"}}}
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


def terminate_process(process) -> None:
    """Close stdin and terminate (then kill if needed) a child CLI process."""
    try:
        if process.stdin is not None:
            process.stdin.close()
    except OSError:
        pass
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=HEADLESS_SESSION_TIMEOUTS.shutdown)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=DEFAULT_TIMEOUTS.shutdown)
        except (OSError, subprocess.TimeoutExpired):
            pass


class ACPSessionState:
    """Thread-safe RPC coordination and framing state for one ACP session."""

    def __init__(self, write_line=None, close_input=None):
        self.stdin_lock = threading.Lock()
        self.cond = threading.Condition()
        self.responses: dict = {}
        self.prompt_sent = False
        self.accepted = False
        self.prompt_error = ""
        self.reader_done = False
        self.close_sent = False
        self._write_line = write_line
        self._close_input = close_input

    def send_json(self, payload: dict) -> None:
        line = format_jsonrpc_line(payload)
        with self.stdin_lock:
            if self._write_line is None:
                raise RuntimeError("Antigravity ACP stdin closed unexpectedly")
            self._write_line(line)

    def close_stdin(self) -> None:
        if self._close_input is None:
            return
        with self.stdin_lock:
            self._close_input()

    def wait_rpc(self, rid, step_deadline: float, label: str, *, log_path: str) -> dict:
        while True:
            with self.cond:
                if rid in self.responses:
                    return self.responses[rid]
                if self.reader_done:
                    raise RuntimeError(f"Antigravity ACP exited during {label}. See {log_path}")
                remaining = step_deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"Antigravity ACP timed out during {label}. See {log_path}")
                self.cond.wait(min(0.2, remaining))


def _make_stdin_writer(process):
    def write_line(line: str) -> None:
        if process.stdin is None or process.stdin.closed:
            raise RuntimeError("Antigravity ACP stdin closed unexpectedly")
        process.stdin.write(line)
        process.stdin.flush()
    return write_line


def _make_stdin_closer(process):
    def close_input() -> None:
        try:
            if process.stdin is not None:
                process.stdin.close()
        except OSError:
            pass
    return close_input


def spawn_acp_process(
    fresh,
    work_dir: str,
    *,
    lock,
    jobs: dict,
    active_session_fn,
    claim_session_fn,
    command_fn=antigravity_acp_command,
):
    """Acquire claim lock, create session logs, and spawn ``agy acp --stdio``."""
    with lock:
        if active_session_fn(fresh):
            raise SessionBusy("Another headless continuation is already running for this Antigravity chat")
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        claim = claim_session_fn(fresh, directory)
        try:
            descriptor, filename = tempfile.mkstemp(
                prefix=time.strftime("%Y-%m-%d_") + "antigravity-acp-", suffix=".log", dir=directory
            )
        except Exception:
            os.close(claim)
            raise
        cli_log = filename[:-4] + "-cli.log"
        try:
            args, env = command_fn(fresh, log_file=cli_log)
            assert_safe_provider_command("antigravity", args)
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
        jobs[fresh.key] = process
    return process, claim, output, filename


def handle_acp_message(
    msg: dict,
    *,
    session_id: str,
    state: ACPSessionState,
    output,
    permission_response_fn=acp_permission_response,
) -> None:
    """Process one decoded ACP JSON-RPC request, notification, or response."""
    if "method" in msg and "id" in msg:
        method = msg.get("method")
        req_id = msg.get("id")
        if method == "session/request_permission":
            reply = permission_response_fn(req_id, msg.get("params"))
            output.write(json.dumps({"recharge_acp_reply": reply}) + "\n")
            output.flush()
        else:
            reply = {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Unsupported client method {method}"},
            }
        try:
            state.send_json(reply)
        except OSError:
            pass
        return

    if "method" in msg:
        if msg.get("method") == "session/update":
            update = (msg.get("params") or {}).get("update")
            if isinstance(update, dict) and update.get("sessionUpdate") in ACP_ACCEPT_UPDATES:
                with state.cond:
                    if state.prompt_sent:
                        state.accepted = True
                        state.cond.notify_all()
        return

    rid = msg.get("id")
    if rid is None:
        return
    should_close = False
    with state.cond:
        state.responses[rid] = msg
        if rid == 3 and state.prompt_sent:
            if "error" in msg:
                state.prompt_error = jsonrpc_error_detail(msg, "ACP prompt failed")
            else:
                stop_reason = str((msg.get("result") or {}).get("stopReason") or "").strip().lower()
                if stop_reason in _ACP_FAILURE_STOP_REASONS and not state.accepted:
                    state.prompt_error = f"ACP prompt stopped with {stop_reason} before continuation was confirmed"
                else:
                    state.accepted = True
            if not state.close_sent:
                state.close_sent = True
                should_close = True
        state.cond.notify_all()
    if should_close:
        try:
            state.send_json({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "session/close",
                "params": {"sessionId": session_id},
            })
        except (OSError, RuntimeError):
            pass
        state.close_stdin()


def run_acp_reader(
    process,
    *,
    key: str,
    session_id: str,
    state: ACPSessionState,
    output,
    claim: int,
    lock,
    jobs: dict,
    permission_response_fn=acp_permission_response,
) -> None:
    """Drain ACP stdout into ``handle_acp_message`` and clean up process resources."""
    try:
        assert process.stdout is not None
        for raw in process.stdout:
            output.write(raw)
            output.flush()
            msg = parse_jsonrpc_line(raw)
            if msg is not None:
                handle_acp_message(
                    msg,
                    session_id=session_id,
                    state=state,
                    output=output,
                    permission_response_fn=permission_response_fn,
                )
    finally:
        try:
            process.wait(timeout=HEADLESS_SESSION_TIMEOUTS.initialization)
        except subprocess.TimeoutExpired:
            terminate_process(process)
        try:
            output.close()
        except OSError:
            pass
        try:
            os.close(claim)
        except OSError:
            pass
        with lock:
            if jobs.get(key) is process:
                jobs.pop(key, None)
        with state.cond:
            state.reader_done = True
            state.cond.notify_all()


def run_acp_handshake(
    state: ACPSessionState,
    fresh,
    work_dir: str,
    *,
    deadline: float,
    filename: str,
) -> None:
    """Execute ACP ``initialize``, ``session/resume``, and optional ``session/set_mode``."""
    state.send_json({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {"protocolVersion": 1, "clientCapabilities": {}},
    })
    init_resp = state.wait_rpc(1, min(deadline, time.monotonic() + 20), "initialize", log_path=filename)
    if "error" in init_resp:
        detail = jsonrpc_error_detail(init_resp, str(init_resp.get("error")))
        raise RuntimeError(f"Antigravity ACP initialize failed: {detail}. See {filename}")

    state.send_json({
        "jsonrpc": "2.0",
        "id": 2,
        "method": "session/resume",
        "params": {"sessionId": fresh.id, "cwd": work_dir, "mcpServers": []},
    })
    resume_resp = state.wait_rpc(2, min(deadline, time.monotonic() + 25), "session/resume", log_path=filename)
    if "error" in resume_resp:
        detail = jsonrpc_error_detail(resume_resp, str(resume_resp.get("error")))
        raise RuntimeError(f"Antigravity ACP could not open chat {fresh.id}: {detail}. See {filename}")

    from .antigravity import antigravity_permission_mode
    desired_mode = antigravity_permission_mode()
    modes = (resume_resp.get("result") or {}).get("modes") if isinstance(resume_resp.get("result"), dict) else None
    if (
        desired_mode
        and isinstance(modes, dict)
        and modes.get("currentModeId") != desired_mode
        and any(isinstance(m, dict) and m.get("id") == desired_mode for m in (modes.get("availableModes") or ()))
    ):
        try:
            state.send_json({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "session/set_mode",
                "params": {"sessionId": fresh.id, "modeId": desired_mode},
            })
            state.wait_rpc(5, min(deadline, time.monotonic() + 5), "session/set_mode", log_path=filename)
        except (OSError, ValueError, RuntimeError) as exc:
            _log.debug("Ignoring optional Antigravity ACP mode switch failure: %s", exc)


def submit_acp_prompt_and_wait(
    process,
    state: ACPSessionState,
    fresh,
    message: str,
    *,
    deadline: float,
    filename: str,
    before_steps: int,
    user_input_count_fn=sqlite_user_input_count,
) -> str:
    """Send ``session/prompt`` and block until acceptance, rejection, or timeout."""
    with state.cond:
        state.prompt_sent = True
    try:
        state.send_json({
            "jsonrpc": "2.0",
            "id": 3,
            "method": "session/prompt",
            "params": {"sessionId": fresh.id, "prompt": [{"type": "text", "text": message}]},
        })
    except (OSError, ValueError, RuntimeError) as exc:
        terminate_process(process)
        raise ProviderUnavailable(f"Could not submit prompt to Antigravity ACP: {exc}. See {filename}") from exc

    while True:
        with state.cond:
            if state.prompt_error:
                err_msg = state.prompt_error
                if before_steps >= 0 and user_input_count_fn(fresh.endpoint) > before_steps:
                    raise DeliveryUncertain(
                        f"Antigravity ACP recorded user input before returning an error ({err_msg}). Check {filename} before retrying."
                    )
                terminate_process(process)
                raise DefinitiveRejection(f"Antigravity ACP rejected the continuation: {err_msg}. See {filename}")
            if state.accepted:
                return f"Antigravity accepted the message in Desktop chat {fresh.id} via ACP"
            done = state.reader_done
        if before_steps >= 0 and user_input_count_fn(fresh.endpoint) > before_steps:
            return f"Antigravity accepted the message in Desktop chat {fresh.id} via ACP"
        if done:
            raise RuntimeError(f"Antigravity ACP exited before prompt acceptance. See {filename}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DeliveryUncertain(
                f"Antigravity ACP started the continuation but acceptance is unconfirmed. Check {filename} before retrying."
            )
        with state.cond:
            state.cond.wait(min(0.1, remaining))


def continue_antigravity_acp(
    fresh,
    message: str,
    *,
    timeout=HEADLESS_SESSION_TIMEOUTS.admission,
    lock,
    jobs: dict,
    active_session_fn,
    claim_session_fn,
    command_fn=antigravity_acp_command,
    user_input_count_fn=sqlite_user_input_count,
    permission_response_fn=acp_permission_response,
) -> str:
    """Continue a saved Antigravity Desktop chat headlessly via ``agy acp``."""
    if fresh.cwd and not Path(fresh.cwd).is_dir():
        raise RuntimeError("This chat's project directory is unavailable")
    work_dir = fresh.cwd if fresh.cwd else str(Path.home())

    process, claim, output, filename = spawn_acp_process(
        fresh,
        work_dir,
        lock=lock,
        jobs=jobs,
        active_session_fn=active_session_fn,
        claim_session_fn=claim_session_fn,
        command_fn=command_fn,
    )
    state = ACPSessionState(
        write_line=_make_stdin_writer(process),
        close_input=_make_stdin_closer(process),
    )
    threading.Thread(
        target=run_acp_reader,
        kwargs={
            "process": process,
            "key": fresh.key,
            "session_id": fresh.id,
            "state": state,
            "output": output,
            "claim": claim,
            "lock": lock,
            "jobs": jobs,
            "permission_response_fn": permission_response_fn,
        },
        daemon=True,
    ).start()

    deadline = time.monotonic() + timeout
    try:
        run_acp_handshake(state, fresh, work_dir, deadline=deadline, filename=filename)
    except Exception:
        terminate_process(process)
        raise

    before_steps = user_input_count_fn(fresh.endpoint)
    return submit_acp_prompt_and_wait(
        process,
        state,
        fresh,
        message,
        deadline=deadline,
        filename=filename,
        before_steps=before_steps,
        user_input_count_fn=user_input_count_fn,
    )
