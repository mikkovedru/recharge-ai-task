"""Reveal one verified Antigravity Desktop conversation through its sidebar."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time
import uuid

import psutil
import websocket

from .antigravity import antigravity_app_home, antigravity_desktop_config_dir
from .antigravity_cdp import (
    _composer_expression, _listener_is_owned, _page_socket_url, _read_targets,
)
from .domain.errors import ProviderUnavailable
from .session_catalog import validate_session

_APP_EXECUTABLES = {"antigravity", "antigravity-app", "antigravity-ide"}
_DEFAULT_TIMEOUT = 5.0
_RECHECK_INTERVAL = 0.1


def verified_navigation_window():
    """Return the unique window only when its existing debugging listener is owned."""
    if sys.platform != "linux" or not shutil.which("xdotool"):
        return None
    try:
        from .targets import discover_windows
        port = int(antigravity_desktop_config_dir().joinpath("DevToolsActivePort")
                   .read_text(encoding="utf-8").splitlines()[0])
        try:
            windows = discover_windows("antigravity")
        except Exception:
            # A missing or inaccessible desktop means no verified capability.
            return None
        if len(windows) != 1:
            return None
        window = windows[0]
        if (window.provider != "antigravity" or not window.id.isdecimal()
                or window.pid is None or window.instance.startswith("atspi:")):
            return None
        process = psutil.Process(window.pid)
        if (Path(process.exe()).name.lower() not in _APP_EXECUTABLES
                or not hasattr(process, "uids") or process.uids().real != os.getuid()):
            return None
        owner = subprocess.check_output(["xdotool", "getwindowpid", window.id],
                                        text=True, timeout=2).strip()
        if owner != str(window.pid) or not 1 <= port <= 65535:
            return None
        return window if _listener_is_owned(window.pid, port) else None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, psutil.Error):
        return None


def _validate_identity(window, target, *, expected_start=None):
    from .targets import discover_windows
    if (sys.platform != "linux" or window.provider != "antigravity"
            or target.provider != "antigravity" or target.kind != "session"
            or not window.id.isdecimal() or window.pid is None
            or window.instance.startswith("atspi:")):
        raise ProviderUnavailable("Unsupported Antigravity Desktop window or session")
    try:
        uuid.UUID(target.id)
        profile = antigravity_app_home().resolve()
        if Path(target.instance).resolve() != profile:
            raise ValueError("profile mismatch")
        expected_db = (profile / "conversations" / f"{target.id}.db").resolve()
        if Path(target.endpoint).resolve() != expected_db:
            raise ValueError("conversation database mismatch")
        fresh = validate_session(target)
        if (fresh.provider != "antigravity" or fresh.id != target.id
                or Path(fresh.instance).resolve() != profile
                or Path(fresh.endpoint).resolve() != expected_db):
            raise ValueError("fresh session identity mismatch")

        windows = [item for item in discover_windows("antigravity") if item.pid == window.pid]
        if len(windows) != 1 or windows[0].id != window.id:
            raise ValueError("window identity is not unique")
        process = psutil.Process(window.pid)
        if Path(process.exe()).name.lower() not in _APP_EXECUTABLES:
            raise ValueError("application executable mismatch")
        if not hasattr(process, "uids") or process.uids().real != os.getuid():
            raise ValueError("application user mismatch")
        start = process.create_time()
        if expected_start is not None and start != expected_start:
            raise ValueError("application process changed")
        x11_pid = subprocess.check_output(
            ["xdotool", "getwindowpid", window.id], text=True, timeout=2
        ).strip()
        if x11_pid != str(window.pid):
            raise ValueError("window owner mismatch")
        port = int(antigravity_desktop_config_dir().joinpath("DevToolsActivePort")
                   .read_text(encoding="utf-8").splitlines()[0])
        if not 1 <= port <= 65535 or not _listener_is_owned(window.pid, port):
            raise ValueError("debugging listener ownership is unverified")
        return fresh, start, port, windows[0]
    except ProviderUnavailable:
        raise
    except (OSError, ValueError, IndexError, subprocess.SubprocessError, psutil.Error) as exc:
        raise ProviderUnavailable(f"Cannot verify Antigravity Desktop identity: {exc}") from exc


def _call(sock, request_id, method, params=None, *, timeout=_DEFAULT_TIMEOUT):
    sock.send(json.dumps({"id": request_id, "method": method, "params": params or {}}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        payload = json.loads(sock.recv())
        if not isinstance(payload, dict) or payload.get("id") != request_id:
            continue
        if "error" in payload:
            raise ProviderUnavailable("Antigravity page inspection failed")
        result = payload.get("result")
        if not isinstance(result, dict):
            raise ProviderUnavailable("Antigravity page returned invalid inspection data")
        return result
    raise ProviderUnavailable("Antigravity page inspection timed out")


def _evaluate(sock, request_id, expression, *, timeout=_DEFAULT_TIMEOUT):
    result = _call(sock, request_id, "Runtime.evaluate", {
        "expression": expression, "returnByValue": True, "awaitPromise": False,
    }, timeout=timeout)
    if "exceptionDetails" in result:
        raise ProviderUnavailable("Antigravity page inspection failed")
    value = result.get("result", {}).get("value")
    if not isinstance(value, dict):
        raise ProviderUnavailable("Antigravity page returned invalid inspection data")
    return value


def _open_pages(port, timeout):
    pages = []
    for page in _read_targets(port, timeout):
        address = _page_socket_url(page, port)
        if address:
            pages.append((page, address))
    return pages


def _composer_state(address, target_id, timeout):
    sock = websocket.create_connection(address, timeout=timeout, suppress_origin=True,
                                       http_no_proxy=["127.0.0.1"])
    try:
        return _evaluate(sock, 1, _composer_expression(target_id, focus=False), timeout=timeout)
    finally:
        sock.close()


def _row_expression(target_id):
    return """(() => {
      const cid = CID, href = '/c/' + CID;
      const visible = e => {
        const r=e.getBoundingClientRect(), s=getComputedStyle(e);
        return r.width>0 && r.height>0 && r.right>0 && r.bottom>0
          && r.left<innerWidth && r.top<innerHeight && s.display!=='none'
          && s.visibility!=='hidden' && Number(s.opacity)>0;
      };
      const links=[...document.querySelectorAll('a[href]')]
        .filter(a=>a.getAttribute('href')===href
          && a.closest('[data-sidebar-row-id]')?.getAttribute('data-sidebar-row-id')===cid
          && visible(a));
      const info=links.map(a=>{
        const r=a.getBoundingClientRect(), x=r.x+r.width/2, y=r.y+r.height/2;
        const hit=document.elementFromPoint(x,y);
        return {x,y,width:r.width,height:r.height,
          hitMatches:!!hit && (hit===a || a.contains(hit)),
          focused:document.hasFocus(), visible:document.visibilityState==='visible'};
      });
      return {focused:document.hasFocus(),visible:document.visibilityState==='visible',
        count:links.length,links:info};
    })()""".replace("CID", json.dumps(target_id))


def _anchor_state(sock, target_id, timeout):
    return _evaluate(sock, 1, _row_expression(target_id), timeout=timeout)


def _active_window(window_id):
    return subprocess.check_output(["xdotool", "getactivewindow"], text=True,
                                   timeout=2).strip() == window_id


def _click_link(sock, x, y, timeout):
    _call(sock, 10, "Input.dispatchMouseEvent", {
        "type": "mouseMoved", "x": x, "y": y,
    }, timeout=timeout)
    pressed = False
    try:
        _call(sock, 11, "Input.dispatchMouseEvent", {
            "type": "mousePressed", "x": x, "y": y, "button": "left", "clickCount": 1,
        }, timeout=timeout)
        pressed = True
        _call(sock, 12, "Input.dispatchMouseEvent", {
            "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
        }, timeout=timeout)
        pressed = False
    finally:
        if pressed:
            try:
                _call(sock, 13, "Input.dispatchMouseEvent", {
                    "type": "mouseReleased", "x": x, "y": y, "button": "left", "clickCount": 1,
                }, timeout=timeout)
            except Exception:
                pass


def reveal_exact_desktop_chat(window, target, *, timeout=_DEFAULT_TIMEOUT):
    """Show and verify one saved Antigravity chat using its visible sidebar link.

    This function never types, evaluates page handlers, changes composer state,
    or sends a message. It returns refreshed ``(window, session)`` objects only
    after the exact CID composer is visible in the foreground app page.
    """
    if timeout <= 0:
        raise ValueError("timeout must be positive")
    deadline = time.monotonic() + timeout
    fresh, start, port, current_window = _validate_identity(window, target)
    try:
        subprocess.run(["xdotool", "windowactivate", "--sync", current_window.id],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=min(3, timeout))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProviderUnavailable("Cannot activate the verified Antigravity window") from exc
    if not _active_window(current_window.id):
        raise ProviderUnavailable("Antigravity window did not become foreground")

    pages = _open_pages(port, min(timeout, 3))
    if not pages:
        raise ProviderUnavailable("No owned Antigravity app page is available")

    active_composers = []
    for page, address in pages:
        state = _composer_state(address, target.id, min(timeout, 3))
        if state.get("valid") is True and state.get("pageFocused") is True:
            active_composers.append((page, address))
    if len(active_composers) > 1:
        raise ProviderUnavailable("Multiple visible exact Antigravity chat composers were found")
    if active_composers:
        chosen_page, chosen_address = active_composers[0]
    else:
        row_matches = []
        for page, address in pages:
            sock = websocket.create_connection(address, timeout=min(timeout, 3), suppress_origin=True,
                                               http_no_proxy=["127.0.0.1"])
            try:
                state = _anchor_state(sock, target.id, min(timeout, 3))
            finally:
                sock.close()
            if state.get("focused") and state.get("visible"):
                for link in state.get("links", []):
                    if link.get("hitMatches") and link.get("visible") and link.get("focused"):
                        row_matches.append((page, address, link))
        if len(row_matches) != 1:
            raise ProviderUnavailable("Cannot identify one visible, unobscured exact Antigravity sidebar row")
        chosen_page, chosen_address, point = row_matches[0]
        # Revalidate process, session, window, page URL, foreground, and hit-test
        # immediately before the single normal pointer click.
        fresh, start, port, current_window = _validate_identity(
            current_window, target, expected_start=start)
        if not _active_window(current_window.id):
            raise ProviderUnavailable("Focus moved away from the verified Antigravity window")
        now_pages = _open_pages(port, min(timeout, 3))
        current = [address for page, address in now_pages if page.get("id") == chosen_page.get("id")]
        if current != [chosen_address]:
            raise ProviderUnavailable("Antigravity page identity changed before navigation")
        sock = websocket.create_connection(chosen_address, timeout=min(timeout, 3),
                                           suppress_origin=True, http_no_proxy=["127.0.0.1"])
        try:
            state = _anchor_state(sock, target.id, min(timeout, 3))
            links = state.get("links", [])
            if (not state.get("focused") or not state.get("visible") or len(links) != 1
                    or not links[0].get("hitMatches") or not links[0].get("visible")
                    or not links[0].get("focused")
                    or links[0].get("x") != point.get("x") or links[0].get("y") != point.get("y")):
                raise ProviderUnavailable("Exact Antigravity sidebar row changed or became occluded")
            if not _active_window(current_window.id):
                raise ProviderUnavailable("Focus moved away before Antigravity navigation")
            _click_link(sock, links[0]["x"], links[0]["y"], min(timeout, 3))
        finally:
            sock.close()

    while time.monotonic() < deadline:
        fresh, _new_start, port, current_window = _validate_identity(
            current_window, target, expected_start=start)
        if not _active_window(current_window.id):
            raise ProviderUnavailable("Focus moved away while verifying Antigravity navigation")
        pages = _open_pages(port, min(timeout, 3))
        matching_pages = [address for page, address in pages if page.get("id") == chosen_page.get("id")]
        if len(matching_pages) != 1 or matching_pages[0] != chosen_address:
            raise ProviderUnavailable("Antigravity page identity changed during navigation")
        state = _composer_state(chosen_address, target.id, min(timeout, 3))
        if state.get("valid") is True and state.get("pageFocused") is True:
            fresh, _new_start, _port, current_window = _validate_identity(
                current_window, target, expected_start=start)
            return current_window, fresh
        time.sleep(min(_RECHECK_INTERVAL, max(0.0, deadline - time.monotonic())))
    raise ProviderUnavailable("Antigravity did not show the exact requested chat")
