"""Create fresh native chats without inheriting saved resume arguments."""
from __future__ import annotations

from dataclasses import dataclass, replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.parse import quote
import uuid

from .config import AppConfig, PROVIDERS, PROVIDER_LABELS
from .domain.timeouts import HEADLESS_SESSION_TIMEOUTS
from .model_options import opencode_cli_model, opencode_model_ref, validate_model_and_effort
from .provider_registry import assert_safe_provider_command
from .targets import Target, codex_home


@dataclass(frozen=True)
class NewChatRequest:
    provider: str
    cwd: str
    message: str = ""
    goal: str = ""
    profile: str = ""
    project_id: str = ""
    legacy_project: bool = False
    project_name: str = ""
    model: str = ""
    effort: str = ""

    @classmethod
    def from_dict(cls, data):
        allowed = cls.__dataclass_fields__
        return cls(**{key: value for key, value in data.items() if key in allowed})

    def validate(self):
        if self.provider not in PROVIDERS:
            raise ValueError("Choose a supported provider")
        if not self.cwd.strip() or not Path(self.cwd).expanduser().is_dir():
            raise ValueError("Choose an existing project folder")
        if not (self.message.strip() or self.goal.strip()):
            raise ValueError("Enter a message or goal")
        if self.message and not self.message.strip() or self.goal and not self.goal.strip():
            raise ValueError("Message and Goal text cannot be blank")
        if "\0" in self.message + self.goal + self.cwd + self.profile + self.project_id + self.model + self.effort:
            raise ValueError("Chat text and paths cannot contain NUL characters")
        if self.goal and self.provider not in ("codex", "antigravity"):
            raise ValueError("This provider has no supported native Goal feature; choose Message")
        if self.project_id and self.provider not in ("codex", "antigravity"):
            raise ValueError("Native project identities are currently supported only for Codex and Antigravity")
        if self.provider == "codex" and self.profile and not Path(self.profile).expanduser().is_dir():
            raise ValueError("Choose an existing Codex profile folder")
        validate_model_and_effort(self.provider, self.model, self.effort)


@dataclass(frozen=True)
class NewChatResult:
    detail: str
    target: Target | None = None


class NewChatError(RuntimeError):
    def __init__(self, detail, *, target=None, attempted=False):
        super().__init__(detail)
        self.target = target
        self.attempted = attempted


def antigravity_prompt(request):
    """Build the native Antigravity prompt, using /goal when a Goal objective is requested."""
    goal = request.goal.strip()
    message = request.message.strip()
    if goal and message:
        return f"/goal {goal}\n\n{message}"
    if goal:
        return f"/goal {goal}"
    return request.message


def terminal_command(request, config):
    """Use explicit fresh-session arguments, keeping native permissions intact."""
    provider, message = request.provider, request.message
    model, effort = validate_model_and_effort(provider, request.model, request.effort)
    if provider == "codex":
        from .quota import discover_codex
        args = [discover_codex(config.codex_path)]
        if model:
            args += ["--model", model]
        if effort:
            args += ["-c", f"model_reasoning_effort={effort}"]
        args += ["--", message]
        return args
    if provider == "claude":
        from .claude import discover_claude
        args = [discover_claude(config.claude_path), "--session-id", str(uuid.uuid4())]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        args += ["--", message]
        return args
    if provider == "muse":
        from .muse import discover_muse
        args = [discover_muse(config.muse_path)]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--reasoning-effort", effort]
        args += ["--", message]
        return args
    if provider == "antigravity":
        from .google_ai import discover_google_cli
        args = [discover_google_cli(provider, getattr(config, provider + "_path"))]
        if request.project_id:
            args += ["--project", request.project_id]
        if model:
            args += ["--model", model]
        if effort:
            args += ["--effort", effort]
        args.append("-i=" + antigravity_prompt(request))
        return args
    if provider == "gemini":
        from .google_ai import discover_google_cli
        args = [discover_google_cli(provider, getattr(config, provider + "_path"))]
        if model:
            args += ["--model", model]
        args.append("-i=" + message)
        return args
    if provider == "opencode":
        from .opencode import discover_opencode
        return [discover_opencode(config.opencode_path), "--prompt", message]
    raise ValueError("Unsupported provider")


def _launch_terminal(args, cwd, env):
    if sys.platform == "win32":
        return subprocess.Popen(args, cwd=cwd, env=env, creationflags=0x00000010)
    for name, flags in (("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
                        ("konsole", ["-e"]), ("xterm", ["-e"])):
        terminal = shutil.which(name)
        if terminal:
            return subprocess.Popen([terminal, *flags, *args], cwd=cwd, env=env,
                                    start_new_session=True)
    raise RuntimeError("Install a terminal emulator to start a new chat")


def _create_codex(request, cwd, *, send_initial=True, allocated=None):
    from .codex_creation import CreationServer
    from .target_delivery import recover_target
    home = str(Path(request.profile).expanduser().resolve() if request.profile else codex_home().resolve())
    target = None
    # A disposable owner must fully exit before desktop resume. Disconnecting
    # from the shared daemon leaves its writer alive and blocks the desktop.
    with CreationServer(home) as server:
        project = None
        if request.project_id:
            from .projects import resolve_project
            project = resolve_project(server, request.project_id, home, legacy=request.legacy_project)
        try:
            model, effort = validate_model_and_effort(request.provider, request.model, request.effort)
            params = {"cwd": cwd}
            if project:
                params["projectId"] = project.id
            if model:
                params["model"] = model
            if effort:
                params["config"] = {"model_reasoning_effort": effort}
            record = server.call("thread/start", params)["thread"]
            identity = record["id"]
            if not isinstance(identity, str) or not identity or record.get("cwd") != cwd:
                raise ValueError("Codex returned an invalid new chat identity or project")
            target = Target("thread", identity, record.get("name") or record.get("title") or "New chat",
                instance=home, endpoint=str(Path(home) / "ipc/ipc.sock"), cwd=cwd,
                project_name=project.name if project else "", deeplink="codex://threads/" + quote(identity, safe=""),
                send_prompt=False, send_goal=False)
            if allocated:
                allocated(target)
            if project and record.get("projectId") != project.id:
                raise ValueError("Codex did not assign the new chat to the selected project")
            if request.goal:
                server.call("thread/goal/set", {"threadId": identity, "objective": request.goal,
                                                       "status": "paused", "origin": "user"})
                goal = server.get(identity)
                if goal is None or goal.get("objective") != request.goal or goal.get("status") != "paused":
                    raise ValueError("Codex did not confirm the requested paused goal")
                # Empty message-only threads are lazy and have no rollout yet.
                # Goal creation must persist one before desktop navigation.
            else:
                title = request.message.strip().splitlines()[0][:80]
                server.call("thread/name/set", {"threadId": identity, "name": title})
                target = replace(target, title=title)
            if not record.get("path") or not Path(record["path"]).is_file():
                raise ValueError("Codex has not persisted the new chat for desktop navigation")
        except Exception as exc:
            raise NewChatError(f"Chat creation may be partial: {exc}. Check Codex before starting another chat.",
                               target=target, attempted=True) from exc
    try:
        if not send_initial:
            return NewChatResult("Chat created; creation writer released before delivery.", target)
        if request.goal:
            result = recover_target(target, request.message, manual=True, require_goal=True,
                                    send_prompt=bool(request.message))
            if not result.success or result.skipped:
                raise RuntimeError(result.detail)
            detail = "Created chat; native Goal activation verified" + (" and message accepted." if request.message else ".")
        else:
            from .target_delivery import _send_thread
            _send_thread(target, request.message)
            detail = "Created chat in the selected project; message accepted by Codex desktop."
        return NewChatResult(detail, target)
    except Exception as exc:
        raise NewChatError(f"Chat {target.id} was created, but startup was not fully confirmed: {exc}. "
                           "Open this chat to inspect it before sending again.", target=target, attempted=True) from exc


def _create_antigravity(request, cwd, *, allocated=None, timeout=HEADLESS_SESSION_TIMEOUTS.admission):
    """Create a fresh Antigravity CLI chat natively via stream-json and verify acceptance."""
    import json
    import tempfile
    import threading
    import time

    from .antigravity import antigravity_cli_home, discover_antigravity, load_antigravity_projects
    from .codex_ipc import DeliveryUncertain
    from .config import config_dir
    from .session_catalog import _read_antigravity_sessions
    from .session_delivery import _accepted, _antigravity_result_error

    model, effort = validate_model_and_effort(request.provider, request.model, request.effort)
    config = AppConfig.load()
    executable = discover_antigravity(config.antigravity_path)
    prompt = antigravity_prompt(request)
    args = [executable]
    project_name = request.project_name
    if request.project_id:
        native = load_antigravity_projects().get(request.project_id)
        if native is not None and not project_name:
            project_name = native.name
        args += ["--project", request.project_id]
    if model:
        args += ["--model", model]
    if effort:
        args += ["--effort", effort]
    args += ["--output-format", "stream-json", "--print=" + prompt]
    assert_safe_provider_command("antigravity", args)

    home = antigravity_cli_home().resolve()
    env = {**os.environ, "ANTIGRAVITY_CLI_HOME": str(home)}
    directory = config_dir() / "session-runs"
    directory.mkdir(mode=0o700, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(prefix=time.strftime("%Y-%m-%d_") + "antigravity-new-", suffix=".log", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            process = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
                start_new_session=sys.platform != "win32",
            )
    except OSError as exc:
        raise NewChatError(f"Could not launch Antigravity CLI: {exc}") from exc

    threading.Thread(target=process.wait, daemon=True).start()

    target = None
    deadline = time.monotonic() + timeout
    offset = 0
    exited = False
    last_error = ""
    title_fallback = (request.message or request.goal).strip().splitlines()[0][:80]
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
                if not isinstance(record, dict):
                    continue
                cid = record.get("conversation_id")
                if target is None and isinstance(cid, str) and cid:
                    try:
                        uuid.UUID(cid)
                    except ValueError:
                        cid = ""
                    if cid:
                        target = Target(
                            "session", cid, title_fallback,
                            instance=str(home),
                            endpoint=str((home / "conversations" / f"{cid}.db").resolve()),
                            cwd=cwd,
                            status="Saved agy CLI conversation",
                            task_status="Running",
                            goal_status="Active" if request.goal else "No goal",
                            last_active_at=time.time(),
                            provider="antigravity",
                            project_name=project_name or Path(cwd).name,
                            send_prompt=False,
                            send_goal=False,
                        )
                        if allocated:
                            allocated(target)
                if target is not None and _accepted(record, target, prompt):
                    try:
                        matches = _read_antigravity_sessions(home, conversation_id=target.id)
                        if len(matches) == 1:
                            target = replace(matches[0], send_prompt=False, send_goal=False)
                    except Exception:
                        pass
                    detail = (
                        "Created Antigravity chat with /goal; prompt accepted."
                        if request.goal else
                        "Created Antigravity chat; message accepted."
                    )
                    return NewChatResult(detail, target)
                err = _antigravity_result_error(record)
                if err:
                    last_error = err
        if process.poll() is not None:
            if not exited:
                exited = True
                continue
            detail = (
                f"Antigravity rejected the new chat: {last_error}. See {filename}"
                if last_error else
                f"Antigravity exited before confirming the new chat. See {filename}"
            )
            raise NewChatError(detail, target=target, attempted=True)
        if time.monotonic() >= deadline:
            raise DeliveryUncertain(
                f"Antigravity chat startup did not confirm acceptance in time. Check {filename} before retrying."
            )
        time.sleep(0.05)


def _opencode_api_call(executable, cwd, env, path, payload, *, timeout=90):
    """Call the V2 session API and return (returncode, data dict, detail text)."""
    import json as _json
    cmd = [executable, "api", "post", path, "--data", _json.dumps(payload, ensure_ascii=False)]
    assert_safe_provider_command("opencode", cmd)
    result = subprocess.run(
        cmd,
        cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, encoding="utf-8", errors="replace", timeout=timeout)
    data = {}
    try:
        value = _json.loads(result.stdout)
        if isinstance(value, dict) and isinstance(value.get("data"), dict):
            data = value["data"]
    except ValueError:
        pass
    detail = " ".join(((result.stderr or "") + " " + (result.stdout or "")).split())[:300]
    return result.returncode, data, detail


def _create_opencode(request, cwd, *, allocated=None, timeout=HEADLESS_SESSION_TIMEOUTS.completion):
    """Create a fresh OpenCode chat, preferring the V2 session API.

    The API admits the exact message text and confirms admission promptly;
    `opencode run` would quote a multi-word message and block until the
    whole model turn finishes. Builds without the API fall back to
    `opencode run --session <chosen-id>` with faithful words after `--`;
    whitespace that the CLI cannot preserve is rejected. The callback retains the identity as soon as it is
    known, so failures never orphan an unknown chat.
    """
    import time

    from .codex_ipc import DeliveryUncertain
    from .config import config_dir
    from .opencode import discover_opencode, opencode_data_home, user_message_count
    from .session_catalog import _read_opencode_sessions
    from .session_delivery import _opencode_api_result, _opencode_api_unsupported, _opencode_env, _opencode_prompt_args

    config = AppConfig.load()
    executable = discover_opencode(config.opencode_path)
    message = request.message.strip()
    title = message.splitlines()[0][:80] if message else "New chat"
    home = opencode_data_home()

    def make_target(session_id):
        return Target(
            "session", session_id, title,
            instance=str(home), endpoint=str(home / "opencode.db"), cwd=cwd,
            status="Saved OpenCode session", task_status="Running",
            goal_status="Unavailable", last_active_at=time.time(),
            provider="opencode",
            project_name=request.project_name or Path(cwd).name,
            send_prompt=False, send_goal=False,
        )

    def discovered(session_id, fallback):
        try:
            matches = _read_opencode_sessions(home, session_id=session_id)
            if matches:
                return replace(matches[0], send_prompt=False, send_goal=False)
        except Exception:
            pass
        return fallback

    model_ref = opencode_model_ref(request.model, request.effort)
    cli_model = opencode_cli_model(request.model, request.effort)
    env = _opencode_env(make_target("ses_pending"))
    session_payload = {"location": {"directory": cwd}, "title": title}
    if model_ref:
        session_payload["model"] = model_ref
    try:
        rc, data, detail = _opencode_api_call(
            executable, cwd, env, "/api/session",
            session_payload)
    except subprocess.TimeoutExpired:
        raise DeliveryUncertain(
            "OpenCode session creation timed out; check the chat list before retrying.")
    session_id = data.get("id") if rc == 0 else ""
    if not isinstance(session_id, str) or not session_id:
        if not _opencode_api_unsupported(detail):
            raise NewChatError(
                f"OpenCode rejected new-chat creation{': ' + detail if detail else ''}")
        prompt_args = _opencode_prompt_args(message)
        session_id = "ses_recharge_" + uuid.uuid4().hex[:24]
        target = make_target(session_id)
        if allocated:
            allocated(target)
        directory = config_dir() / "session-runs"
        directory.mkdir(mode=0o700, exist_ok=True)
        import tempfile
        descriptor, filename = tempfile.mkstemp(
            prefix=time.strftime("%Y-%m-%d_") + "opencode-new-", suffix=".log", dir=directory)
        run_args = [executable, "run", "--session", session_id]
        if cli_model:
            run_args += ["--model", cli_model]
        run_args += ["--format", "json", *prompt_args]
        assert_safe_provider_command("opencode", run_args)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as output:
                process = subprocess.Popen(
                    run_args,
                    cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                    stdout=output, stderr=subprocess.STDOUT,
                    start_new_session=sys.platform != "win32")
        except OSError as exc:
            raise NewChatError(f"Could not launch OpenCode: {exc}") from exc
        deadline = time.monotonic() + timeout
        while True:
            done = process.poll()
            if done is not None:
                from .session_delivery import _opencode_error_from_log
                error = _opencode_error_from_log(filename)
                recorded = user_message_count(home, session_id) > 0
                target = discovered(session_id, target)
                if done == 0 and recorded:
                    return NewChatResult("Created OpenCode chat; message accepted.", target)
                detail_text = (f"OpenCode recorded the message in new chat {session_id}, "
                               f"but the model provider failed{': ' + error if error else ''}. "
                               f"See {filename}; open the chat before sending again."
                               if recorded else
                               f"OpenCode rejected the new chat{': ' + error if error else ''}. See {filename}")
                raise NewChatError(detail_text, target=target, attempted=True)
            if time.monotonic() >= deadline:
                process.terminate()
                raise DeliveryUncertain(
                    f"OpenCode new chat {session_id} startup did not confirm acceptance in time. "
                    f"Check {filename} before retrying.")
            time.sleep(0.1)

    target = make_target(session_id)
    if allocated:
        allocated(target)
    try:
        rc, data, detail = _opencode_api_call(
            executable, cwd, env, f"/api/session/{session_id}/prompt", {"text": message})
    except subprocess.TimeoutExpired:
        raise DeliveryUncertain(
            f"OpenCode new chat {session_id} was created but message admission timed out; "
            "check the chat before retrying.")
    admitted = _opencode_api_result(
        json.dumps({"data": data}) if data else "")
    if rc != 0 or not admitted:
        recorded = user_message_count(home, session_id) > 0
        target = discovered(session_id, target)
        if recorded:
            raise NewChatError(
                f"OpenCode new chat {session_id} was created and recorded the message, but "
                f"admission was not confirmed{': ' + detail if detail else ''}. "
                "Open the chat before sending again.", target=target, attempted=True)
        raise NewChatError(
            f"OpenCode new chat {session_id} was created but rejected the first message"
            f"{': ' + detail if detail else ''}", target=target, attempted=True)
    target = discovered(session_id, target)
    return NewChatResult("Created OpenCode chat; message accepted.", target)


def _create_gemini(request, cwd, *, allocated=None, timeout=HEADLESS_SESSION_TIMEOUTS.completion):
    """Create a fresh Gemini chat headlessly via `gemini -p` stream-json.

    The session ID arrives in the init event; it is retained through the
    allocated callback as soon as it is known. Acceptance is the streamed
    user-message event plus the persisted user record; the turn itself
    keeps running in the background, so creation confirms promptly.
    """
    import tempfile
    import time

    from .codex_ipc import DeliveryUncertain
    from .config import config_dir
    from .google_ai import discover_google_cli, gemini_home, gemini_project_paths, gemini_user_count
    from .session_catalog import _read_gemini_sessions

    model, _ = validate_model_and_effort(request.provider, request.model, request.effort)
    config = AppConfig.load()
    executable = discover_google_cli("gemini", config.gemini_path)
    message = request.message.strip()
    title = message.splitlines()[0][:80] if message else "New chat"
    home = gemini_home()
    env = {**os.environ, "GEMINI_CLI_HOME": str(home.parent)}
    args = [executable]
    if model:
        args += ["--model", model]
    args += ["--output-format", "stream-json", "-p", message]
    assert_safe_provider_command("gemini", args)
    directory = config_dir() / "session-runs"
    directory.mkdir(mode=0o700, exist_ok=True)
    descriptor, filename = tempfile.mkstemp(
        prefix=time.strftime("%Y-%m-%d_") + "gemini-new-", suffix=".log", dir=directory)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            process = subprocess.Popen(
                args, cwd=cwd, env=env, stdin=subprocess.DEVNULL,
                stdout=output, stderr=subprocess.STDOUT,
                start_new_session=sys.platform != "win32")
    except OSError as exc:
        raise NewChatError(f"Could not launch Gemini CLI: {exc}") from exc

    def finish():
        process.wait()
    import threading
    threading.Thread(target=finish, daemon=True).start()

    target = None
    deadline = time.monotonic() + timeout
    last_error = ""
    while True:
        session_id = ""
        user_seen = False
        try:
            with open(filename, "r", encoding="utf-8", errors="replace") as stream:
                for line in stream:
                    try:
                        record = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(record, dict):
                        continue
                    if record.get("type") == "init":
                        candidate = record.get("session_id") or record.get("sessionId")
                        if isinstance(candidate, str) and candidate:
                            session_id = candidate
                    elif record.get("type") == "message" and record.get("role") == "user" \
                            and record.get("content") == message:
                        user_seen = True
                    elif record.get("type") == "error" and record.get("severity") == "error":
                        last_error = str(record.get("message") or "").strip() or last_error
        except OSError:
            pass
        if session_id and target is None:
            target = Target(
                "session", session_id, title,
                instance=str(home), endpoint=str(home / "tmp"), cwd=cwd,
                status="Saved Gemini CLI session", task_status="Running",
                goal_status="Unavailable", last_active_at=time.time(),
                provider="gemini",
                project_name=request.project_name or Path(cwd).name,
                send_prompt=False, send_goal=False,
            )
            if allocated:
                allocated(target)
        discovered = []
        if target is not None:
            try:
                discovered = _read_gemini_sessions(home, session_id=target.id)
            except Exception:
                discovered = []
        recorded = bool(discovered) and gemini_user_count(discovered[0].endpoint) > 0
        if user_seen and recorded:
            return NewChatResult("Created Gemini chat; message accepted.",
                                 replace(discovered[0], send_prompt=False, send_goal=False))
        rc = process.poll()
        if last_error and not user_seen:
            raise NewChatError(
                f"Gemini rejected the new chat: {last_error}. See {filename}",
                target=target, attempted=True)
        if rc is not None:
            if discovered:
                target = replace(discovered[0], send_prompt=False, send_goal=False)
            if rc == 0 and recorded:
                return NewChatResult("Created Gemini chat; message accepted.", target)
            detail = (f"Gemini recorded the message in new chat {target.id if target else ''}, "
                      f"but the run failed{': ' + last_error if last_error else ''}. "
                      f"See {filename}; open the chat before sending again."
                      if recorded and target else
                      f"Gemini exited before confirming the new chat{': ' + last_error if last_error else ''}. See {filename}")
            raise NewChatError(detail, target=target, attempted=True)
        if time.monotonic() >= deadline:
            process.terminate()
            raise DeliveryUncertain(
                f"Gemini new chat startup did not confirm acceptance in time. "
                f"Check {filename} before retrying.")
        time.sleep(0.1)


def start_chat(request, *, send_initial=True, allocated=None):
    request.validate()
    cwd = str(Path(request.cwd).expanduser().resolve())
    if request.provider == "codex":
        return _create_codex(request, cwd, send_initial=send_initial, allocated=allocated)
    if request.provider == "antigravity":
        return _create_antigravity(request, cwd, allocated=allocated)
    if request.provider == "opencode":
        if not send_initial:
            raise ValueError("OpenCode new chats are created together with their first message")
        return _create_opencode(request, cwd, allocated=allocated)
    if request.provider == "gemini":
        if not send_initial:
            raise ValueError("Gemini new chats are created together with their first message")
        return _create_gemini(request, cwd, allocated=allocated)
    args = terminal_command(request, AppConfig.load())
    env = dict(os.environ)
    if request.provider == "codex":
        env["CODEX_HOME"] = str(Path(request.profile).expanduser().resolve() if request.profile else codex_home().resolve())
    elif request.provider == "muse":
        env.setdefault("MUSE_NO_AUTO_UPDATE", "1")
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        cli = Path(sys.executable).with_name("recharge-ai-task-cli.exe")
        if not cli.is_file():
            raise FileNotFoundError(f"Missing companion CLI executable: {cli}")
        command = [str(cli)]
    elif getattr(sys, "frozen", False):
        from .desktop_launch import desktop_command
        command = desktop_command()
    else:
        command = [sys.executable, "-m", "recharge_ai_task"]
        # A development checkout also works when the terminal starts elsewhere.
        env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent) + os.pathsep + env.get("PYTHONPATH", "")
    wrapped = [*command, "run", "--provider", request.provider, "--no-goal",
               "--" + request.provider, args[0], "--", *args[1:]]
    try:
        _launch_terminal(wrapped, cwd, env)
    except OSError as exc:
        raise NewChatError(f"Could not launch the terminal: {exc}") from exc
    return NewChatResult(f"Launched a new {PROVIDER_LABELS[request.provider]} terminal with quota recovery in {cwd}. "
                         "Check that terminal for prompt acceptance, sign-in or project trust requests.")
