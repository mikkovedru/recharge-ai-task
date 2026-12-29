"""Verify one Antigravity composer via an already-enabled local debugger."""
from __future__ import annotations

from contextlib import closing
import ipaddress
import json
import os
from pathlib import Path
import sqlite3
import time
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
import uuid

import psutil
import websocket

from .domain.errors import DeliveryUncertain, ProviderUnavailable

_MAX_REPLY = 1_000_000


def _listener_is_owned(pid, port):
    """Require loopback-only listeners owned by the selected process tree."""
    try:
        owner = psutil.Process(pid)
        if hasattr(os, "getuid") and owner.uids().real != os.getuid():
            return False
        tree = {owner.pid, *(child.pid for child in owner.children(recursive=True))}
        local = [c for c in psutil.net_connections(kind="inet")
                 if c.status == psutil.CONN_LISTEN and c.laddr.port == port]
        if not local or any(c.pid not in tree or not ipaddress.ip_address(c.laddr.ip).is_loopback for c in local):
            return False
        return any(c.status == psutil.CONN_LISTEN and c.laddr.port == port
                   and ipaddress.ip_address(c.laddr.ip).is_loopback for c in owner.net_connections(kind="inet"))
    except (OSError, ValueError, psutil.Error):
        return False


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _read_targets(port, timeout):
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with closing(opener.open(f"http://127.0.0.1:{port}/json/list", timeout=timeout)) as response:
        raw = response.read(_MAX_REPLY + 1)
    if len(raw) > _MAX_REPLY:
        raise ProviderUnavailable("Antigravity debugging target list is too large")
    targets = json.loads(raw)
    if not isinstance(targets, list):
        raise ProviderUnavailable("Antigravity debugging target list is invalid")
    return targets


def _page_socket_url(page, port):
    if not isinstance(page, dict) or page.get("type") != "page":
        return None
    target_id, address = page.get("id"), page.get("webSocketDebuggerUrl")
    if not isinstance(target_id, str) or not target_id.isalnum() or not isinstance(address, str):
        return None
    try:
        parsed = urlparse(address)
        if (parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or parsed.port != port
                or parsed.path != f"/devtools/page/{target_id}" or parsed.query or parsed.fragment
                or parsed.username is not None or parsed.password is not None):
            return None
    except ValueError:
        return None
    return address


def _composer_expression(chat_id, *, focus=False, expected_text=None):
    """The result contains only guard booleans, never page or message text."""
    return """(() => {
      const cid = CID, expected = EXPECTED, requestFocus = FOCUS;
      const visible = e => { const r = e.getBoundingClientRect();
        if (!(r.width > 0 && r.height > 0 && r.right > 0 && r.bottom > 0
              && r.left < innerWidth && r.top < innerHeight)) return false;
        for (let n = e; n; n = n.parentElement) { const s = getComputedStyle(n);
          if (s.visibility === 'hidden' || s.display === 'none' || Number(s.opacity) <= 0) return false; }
        return true; };
      const panes = [...document.querySelectorAll('[data-quotable-pane-cascade-id]')]
        .filter(e => e.getAttribute('data-quotable-pane-cascade-id') === cid && visible(e));
      const composers = [...document.querySelectorAll('[contenteditable="true"][role="combobox"]')]
        .filter(e => visible(e) && !e.closest('[inert],[aria-disabled="true"],[aria-readonly="true"],[aria-hidden="true"]')
          && !e.hasAttribute('disabled') && !e.hasAttribute('readonly')
          && (e.getAttribute('aria-label') || '').trim().toLowerCase() === 'message input'
          && e.closest('[data-cascade-id]')?.getAttribute('data-cascade-id') === cid
          && e.closest('[data-quotable-pane-cascade-id]')?.getAttribute('data-quotable-pane-cascade-id') === cid);
      if (panes.length !== 1 || composers.length !== 1) return {valid:false};
      const e = composers[0];
      const readModel = () => {
        if (!e.__lexicalEditor) return {present:false, readable:true, text:null};
        try {
          const state = e.__lexicalEditor.getEditorState(); let value;
          state.read(() => { const root = state._nodeMap?.get('root');
            if (!root || typeof root.getTextContent !== 'function') throw new Error('missing Lexical root');
            value = root.getTextContent(); });
          if (typeof value !== 'string') throw new Error('invalid Lexical text');
          return {present:true, readable:true, text:value};
        } catch (_) { return {present:true, readable:false, text:null}; }
      };
      let model = readModel();
      let text = e.innerText ?? e.textContent ?? '';
      const emptyShape = () => text === '' ||
        (e.textContent === '' && text === String.fromCharCode(10) && e.children.length === 1 &&
          (e.firstElementChild?.tagName === 'BR' ||
           (e.firstElementChild?.tagName === 'P' && e.firstElementChild.children.length === 1 &&
            e.firstElementChild.firstElementChild?.tagName === 'BR')));
      let structurallyEmpty = emptyShape();
      if (requestFocus && expected === null && structurallyEmpty && document.hasFocus()) e.focus();
      text = e.innerText ?? e.textContent ?? '';
      structurallyEmpty = emptyShape();
      model = readModel();
      const modelUsable = !model.present || model.readable;
      return {valid:document.visibilityState === 'visible' && modelUsable, pageFocused:document.hasFocus(),
        focused:document.activeElement === e,
        empty:structurallyEmpty && (!model.present || model.text === ''),
        matches:expected !== null && (model.present ? (model.readable && model.text === expected) : text === expected),
        modelKnown:model.present && model.readable};
    })()""".replace("FOCUS", "true" if focus else "false").replace("CID", json.dumps(chat_id)).replace("EXPECTED", json.dumps(expected_text))


def _send_button_expression(chat_id, expected_text):
    """Return exact composer and Send-button state without invoking handlers."""
    return """(() => {
      const cid = CID, expected = EXPECTED;
      const visible = e => { const r=e.getBoundingClientRect(), s=getComputedStyle(e);
        return r.width > 0 && r.height > 0 && r.right > 0 && r.bottom > 0
          && r.left < innerWidth && r.top < innerHeight
          && s.visibility !== 'hidden' && s.display !== 'none' && Number(s.opacity) > 0; };
      const panes = [...document.querySelectorAll('[data-quotable-pane-cascade-id]')]
        .filter(e => e.getAttribute('data-quotable-pane-cascade-id') === cid && visible(e));
      const composers = [...document.querySelectorAll('[contenteditable="true"][role="combobox"]')]
        .filter(e => visible(e) && (e.getAttribute('aria-label') || '').trim().toLowerCase() === 'message input'
          && e.closest('[data-cascade-id]')?.getAttribute('data-cascade-id') === cid
          && e.closest('[data-quotable-pane-cascade-id]')?.getAttribute('data-quotable-pane-cascade-id') === cid);
      if (panes.length !== 1 || composers.length !== 1) return {valid:false, sendCount:0, sendEnabled:false};
      const e = composers[0], text = e.innerText ?? e.textContent ?? '';
      const readModel = () => {
        if (!e.__lexicalEditor) return {present:false, readable:true, text:null};
        try {
          const state = e.__lexicalEditor.getEditorState(); let value;
          state.read(() => { const root = state._nodeMap?.get('root');
            if (!root || typeof root.getTextContent !== 'function') throw new Error('missing Lexical root');
            value = root.getTextContent(); });
          if (typeof value !== 'string') throw new Error('invalid Lexical text');
          return {present:true, readable:true, text:value};
        } catch (_) { return {present:true, readable:false, text:null}; }
      };
      const model = readModel();
      const pane = panes[0];
      const buttons = [...pane.querySelectorAll('button.agy-send-button,[aria-label="Send message"]')]
        .filter(b => visible(b) && !b.closest('[inert],[aria-disabled="true"],[aria-hidden="true"]'));
      return {valid:document.visibilityState === 'visible' && (!model.present || model.readable), pageFocused:document.hasFocus(),
        focused:document.activeElement === e,
        matches:model.present ? (model.readable && model.text === expected) : text === expected,
        sendCount:buttons.length, sendEnabled:buttons.length === 1 && buttons[0].disabled === false};
    })()""".replace("CID", json.dumps(chat_id)).replace("EXPECTED", json.dumps(expected_text))


class AntigravityCDPComposer:
    """One verified insertion into one already-open Desktop chat composer."""

    def __init__(self, window, session, *, timeout=3.0):
        self.window, self.session, self.timeout = window, session, timeout
        self._socket = None
        self._port = None
        self._process_start = None
        self._request_id = 0
        self._insertion_attempted = False
        self._inserted_text = None

    def _identity(self):
        from .antigravity import antigravity_app_home, antigravity_desktop_config_dir
        from .domain.statuses import ACTIVE_TASK_STATUSES, TaskStatus, parse_task_status
        from .session_catalog import validate_session
        from .targets import discover_windows

        try:
            uuid.UUID(self.session.id)
            if self.window.provider != "antigravity" or self.session.provider != "antigravity":
                raise ValueError("provider mismatch")
            if self.window.pid is None or self.window.instance.startswith("atspi:"):
                raise ValueError("unsupported window identity")
            if Path(self.session.instance).resolve() != antigravity_app_home().resolve():
                raise ValueError("profile mismatch")
            fresh = validate_session(self.session)
            if fresh.status != "Open in Antigravity Desktop" or fresh.id != self.session.id:
                raise ValueError("chat is not open")
            if Path(fresh.endpoint).resolve() != Path(self.session.endpoint).resolve():
                raise ValueError("chat endpoint changed")
            state = parse_task_status(fresh.task_status)
            if state in ACTIVE_TASK_STATUSES or state in {TaskStatus.UNAVAILABLE, TaskStatus.UNKNOWN}:
                raise ValueError("chat activity is not safely idle")
            windows = [w for w in discover_windows("antigravity") if w.pid == self.window.pid]
            if len(windows) != 1 or windows[0].id != self.window.id or windows[0].title != self.window.title:
                raise ValueError("window identity changed")
            proc = psutil.Process(self.window.pid)
            if Path(proc.exe()).name.lower() not in {"antigravity", "antigravity-app", "antigravity-ide"}:
                raise ValueError("application process changed")
            start = proc.create_time()
            if self._process_start is None:
                self._process_start = start
            elif self._process_start != start:
                raise ValueError("application process was reused")
            port_file = antigravity_desktop_config_dir() / "DevToolsActivePort"
            port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
            if not 1 <= port <= 65535 or (self._port is not None and port != self._port):
                raise ValueError("debugging endpoint changed")
            if not _listener_is_owned(self.window.pid, port):
                raise ValueError("debugging listener ownership is unverified")
            self._port = port
            return fresh
        except (OSError, ValueError, IndexError, sqlite3.Error, psutil.Error) as exc:
            raise ProviderUnavailable(f"Cannot verify Antigravity Desktop composer identity: {exc}") from exc

    def _call(self, method, params=None):
        self._request_id += 1
        request_id = self._request_id
        self._socket.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            response = self._socket.recv()
            if not isinstance(response, str) or len(response) > _MAX_REPLY:
                raise RuntimeError("Invalid debugging response")
            payload = json.loads(response)
            if not isinstance(payload, dict):
                raise RuntimeError("Invalid debugging response")
            if payload.get("id") != request_id:
                continue
            if "error" in payload or not isinstance(payload.get("result"), dict):
                raise RuntimeError("Desktop debugging request failed")
            return payload["result"]
        raise TimeoutError("Desktop debugging request timed out")

    def _evaluate(self, *, focus=False, expected_text=None):
        result = self._call("Runtime.evaluate", {"expression": _composer_expression(
            self.session.id, focus=focus, expected_text=expected_text), "returnByValue": True})
        if "exceptionDetails" in result:
            raise RuntimeError("Desktop composer query failed")
        value = result.get("result", {}).get("value")
        if not isinstance(value, dict):
            raise RuntimeError("Desktop composer query returned invalid data")
        return value

    def _evaluate_send_button(self, expected_text):
        result = self._call("Runtime.evaluate", {"expression": _send_button_expression(
            self.session.id, expected_text), "returnByValue": True})
        if "exceptionDetails" in result:
            raise RuntimeError("Desktop Send-button query failed")
        value = result.get("result", {}).get("value")
        if not isinstance(value, dict):
            raise RuntimeError("Desktop Send-button query returned invalid data")
        return value

    @staticmethod
    def _ready(value, *, require_empty=False, require_match=False):
        return (value.get("valid") is True and value.get("pageFocused") is True
                and value.get("focused") is True and (not require_empty or value.get("empty") is True)
                and (not require_match or value.get("matches") is True))

    def prepare(self):
        """Find and focus exactly one empty composer, or withhold before input."""
        matches = []
        try:
            fresh = self._identity()
            for page in _read_targets(self._port, self.timeout):
                if not isinstance(page, dict) or fresh.title not in str(page.get("title") or ""):
                    continue
                url = _page_socket_url(page, self._port)
                if not url:
                    continue
                self._identity()
                ws = websocket.create_connection(url, timeout=self.timeout, suppress_origin=True,
                                                 http_no_proxy=["127.0.0.1"])
                self._socket = ws
                try:
                    state = self._evaluate()
                    if state.get("valid") is True:
                        matches.append((ws, state))
                    else:
                        ws.close()
                except Exception:
                    ws.close()
                    raise
                finally:
                    self._socket = None
            if len(matches) != 1:
                raise ProviderUnavailable("Cannot identify exactly one Antigravity chat composer")
            self._socket, state = matches.pop()
            if state.get("empty") is not True or state.get("pageFocused") is not True:
                raise ProviderUnavailable("Antigravity composer has a draft or its window is not focused")
            self._identity()
            if not self._ready(self._evaluate(focus=True), require_empty=True):
                raise ProviderUnavailable("Antigravity chat composer did not retain focus")
        except ProviderUnavailable:
            self.close()
            raise
        except (OSError, ValueError, RuntimeError, TimeoutError, websocket.WebSocketException) as exc:
            self.close()
            raise ProviderUnavailable("Cannot verify the Antigravity debugging composer") from exc
        finally:
            for ws, _state in matches:
                ws.close()

    def native_input(self, text):
        """Enter literal text with scoped Chromium key events.

        This intentionally avoids DOM setters and Input.insertText. Chromium
        receives one keyDown/keyUp pair per code point, so the editor's normal
        input path handles Unicode and updates its framework state.
        """
        normalized = text.replace("\r\n", "\n").replace("\r", "\n")
        if (self._socket is None or self._insertion_attempted or not normalized
                or any((ord(char) < 32 and char != "\n") or ord(char) == 127 for char in normalized)):
            raise ProviderUnavailable("Antigravity composer is not prepared for native input")
        self.verify_empty()
        key_attempted = False
        prefix = ""
        try:
            for char in normalized:
                self._identity()
                if prefix:
                    if not self._ready(self._evaluate(expected_text=prefix), require_match=True):
                        raise RuntimeError("composer changed before native key input")
                else:
                    self.verify_empty()
                newline = char == "\n"
                # Chromium's editor treats a Return key event as CR. Keep the
                # logical message normalized to LF, but use CR for the native
                # event payload so contenteditable dispatches a line break.
                event_text = "\r" if newline else char
                params = {
                    "type": "keyDown", "key": "Enter" if newline else char,
                    "code": "Enter" if newline else "Unidentified",
                    "modifiers": 8 if newline else 0,
                    "text": event_text, "unmodifiedText": event_text,
                    "windowsVirtualKeyCode": 13 if newline else 0,
                    "nativeVirtualKeyCode": 13 if newline else 0,
                }
                key_attempted = True
                self._insertion_attempted = True
                self._call("Input.dispatchKeyEvent", params)
                self._call("Input.dispatchKeyEvent", {**params, "type": "keyUp"})
                prefix += char
                self.verify_native_text(prefix)
            self._inserted_text = normalized
        except Exception as exc:
            if not key_attempted:
                raise ProviderUnavailable("Antigravity composer changed before native key input") from exc
            raise DeliveryUncertain("Antigravity native key input may have occurred; inspect before retrying") from exc

    def verify_native_text(self, text):
        """Verify exact identity, focus, and text between native input phases."""
        self._identity()
        if not self._ready(self._evaluate(expected_text=text), require_match=True):
            raise DeliveryUncertain("Antigravity composer changed during native input; inspect before retrying")

    def verify_empty(self):
        """Verify exact identity and a structurally empty focused composer."""
        self._identity()
        if not self._ready(self._evaluate(), require_empty=True):
            raise ProviderUnavailable("Antigravity composer is no longer the exact focused empty editor")

    def verify_inserted(self):
        """Recheck exact chat, focus and literal text immediately before submit."""
        if self._socket is None or self._inserted_text is None:
            raise DeliveryUncertain("Antigravity insertion was not confirmed; inspect the composer")
        try:
            self._identity()
            if not self._ready(self._evaluate(expected_text=self._inserted_text), require_match=True):
                raise RuntimeError("composer identity, focus or text changed")
            deadline = time.monotonic() + min(2.0, max(0.25, self.timeout))
            while True:
                send = self._evaluate_send_button(self._inserted_text)
                if (send.get("valid") is True and send.get("pageFocused") is True
                        and send.get("focused") is True and send.get("matches") is True
                        and send.get("sendCount") == 1 and send.get("sendEnabled") is True):
                    break
                if (send.get("valid") is not True or send.get("pageFocused") is not True
                        or send.get("focused") is not True or send.get("matches") is not True
                        or send.get("sendCount") != 1):
                    raise RuntimeError("Antigravity composer identity, focus, text, or Send-button uniqueness changed")
                if time.monotonic() >= deadline:
                    raise RuntimeError("Antigravity Send button is not enabled for the exact composer")
                time.sleep(0.05)
        except Exception as exc:
            raise DeliveryUncertain("Cannot verify Antigravity composer after input; inspect it before retrying") from exc

    def close(self):
        if self._socket is not None:
            try:
                self._socket.close()
            finally:
                self._socket = None


def inspect_composer_read_only(window, session, *, timeout=3.0):
    """Inspect an exact Antigravity composer without requiring an idle turn.

    This is deliberately separate from :meth:`AntigravityCDPComposer._identity`:
    recovery review may inspect a busy chat, while any insertion path continues
    to require the strict idle-state identity guard.
    """
    from .antigravity import antigravity_app_home, antigravity_desktop_config_dir
    from .session_catalog import validate_session
    from .targets import discover_windows

    if window.provider != "antigravity" or session.provider != "antigravity":
        raise ProviderUnavailable("Antigravity provider identity mismatch")
    if window.pid is None or window.instance.startswith("atspi:"):
        raise ProviderUnavailable("Unsupported Antigravity window identity")
    if Path(session.instance).resolve() != antigravity_app_home().resolve():
        raise ProviderUnavailable("Antigravity profile mismatch")
    try:
        fresh = validate_session(session)
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise ProviderUnavailable("Cannot verify Antigravity session identity") from exc
    if fresh.id != session.id or Path(fresh.endpoint).resolve() != Path(session.endpoint).resolve():
        raise ProviderUnavailable("Antigravity session identity changed")
    matches = [w for w in discover_windows("antigravity") if w.pid == window.pid]
    if len(matches) != 1 or matches[0].id != window.id or matches[0].title != window.title:
        raise ProviderUnavailable("Antigravity window identity changed")
    try:
        process = psutil.Process(window.pid)
        if Path(process.exe()).name.lower() not in {"antigravity", "antigravity-app", "antigravity-ide"}:
            raise ProviderUnavailable("Antigravity application process changed")
        port = int(antigravity_desktop_config_dir().joinpath("DevToolsActivePort").read_text().splitlines()[0])
    except (OSError, ValueError, IndexError, psutil.Error) as exc:
        raise ProviderUnavailable("Cannot verify Antigravity debugging endpoint") from exc
    if not _listener_is_owned(window.pid, port):
        raise ProviderUnavailable("Antigravity debugging listener ownership is unverified")
    pages = [p for p in _read_targets(port, timeout)
             if isinstance(p, dict) and fresh.title in str(p.get("title") or "")
             and _page_socket_url(p, port)]
    if len(pages) != 1:
        raise ProviderUnavailable("Cannot identify exactly one Antigravity chat page")
    sock = websocket.create_connection(_page_socket_url(pages[0], port), timeout=timeout,
                                       suppress_origin=True, http_no_proxy=["127.0.0.1"])
    try:
        request = {"id": 1, "method": "Runtime.evaluate",
                   "params": {"expression": _composer_expression(fresh.id), "returnByValue": True}}
        sock.send(json.dumps(request))
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            payload = json.loads(sock.recv())
            if payload.get("id") != 1:
                continue
            value = payload.get("result", {}).get("result", {}).get("value")
            if not isinstance(value, dict):
                raise ProviderUnavailable("Antigravity composer query returned invalid data")
            return {"session": fresh, "composer": value, "task_status": fresh.task_status,
                    "goal_status": fresh.goal_status}
        raise ProviderUnavailable("Antigravity composer query timed out")
    finally:
        sock.close()
