"""Chromium integration for Antigravity's scoped native key-event route."""
import json
import os
from pathlib import Path
import socket
import subprocess
import tempfile
import time
from urllib.request import urlopen

import pytest
import websocket

if os.environ.get("RECHARGE_AI_TASK_GUI_TESTS") != "1":
    pytest.skip("Requires isolated browser integration session", allow_module_level=True)

from recharge_ai_task.antigravity_cdp import AntigravityCDPComposer
from recharge_ai_task.targets import Target

CID = "f5352351-728e-4596-a469-b9526856ebce"


def _call(sock, ident, method, params=None):
    sock.send(json.dumps({"id": ident, "method": method, "params": params or {}}))
    while True:
        value = json.loads(sock.recv())
        if value.get("id") == ident:
            return value["result"]


def test_real_chromium_unicode_casing_multiline_key_events_without_early_submit(monkeypatch):
    chromium = "/usr/bin/chromium"
    if not Path(chromium).exists():
        pytest.skip("Chromium is not installed")
    port_socket = socket.socket(); port_socket.bind(("127.0.0.1", 0))
    port = port_socket.getsockname()[1]; port_socket.close()
    with tempfile.TemporaryDirectory(prefix="recharge-antigravity-browser-") as profile:
        html = ("<style>#pane{width:700px;height:120px}#editor{width:600px;height:40px;white-space:pre-wrap}</style>"
                "<title>fixture</title>"
                f"<div id='pane' data-quotable-pane-cascade-id='{CID}'>"
                f"<div id='editor' data-cascade-id='{CID}' contenteditable='true' role='combobox' "
                "aria-label='Message input'><p><br></p></div>"
                "<button class='agy-send-button' aria-label='Send message' disabled>Send</button></div>"
                "<script>const e=document.getElementById('editor'),b=document.querySelector('button');"
                "window.submitCount=0; window.eventLog=[]; window.modelText=''; window.modelReads=0;"
                "e.__lexicalEditor={getEditorState:()=>{const snapshot=window.modelText;"
                "return {_nodeMap:new Map([['root',{getTextContent:()=>snapshot}]]),"
                "read:fn=>{window.modelReads++;fn()}}}};"
                "e.addEventListener('input',x=>{window.eventLog.push({type:'input',inputType:x.inputType||'',data:x.data,"
                "trusted:x.isTrusted,text:e.innerText,html:e.innerHTML}); "
                "if(x.inputType==='insertLineBreak')window.modelText+='\\n';"
                "else if(x.inputType==='insertText'&&x.data)window.modelText+=x.data; "
                "b.disabled=window.modelText.length===0});"
                "e.addEventListener('keydown',x=>{window.eventLog.push({type:'keydown',key:x.key,shift:!!x.shiftKey,"
                "text:e.innerText,html:e.innerHTML}); "
                "if(x.key==='Enter'&&!x.shiftKey)window.submitCount++});</script>")
        page = Path(profile) / "fixture.html"; page.write_text(html, encoding="utf-8")
        proc = subprocess.Popen([chromium, "--headless=new", "--no-sandbox", "--disable-gpu",
                                 "--no-first-run", "--disable-background-networking", "--password-store=basic",
                                 f"--remote-debugging-port={port}", f"--user-data-dir={profile}",
                                 str(page)], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10; target = None
            while time.monotonic() < deadline:
                try:
                    with urlopen(f"http://127.0.0.1:{port}/json/list", timeout=1) as response:
                        rows = json.loads(response.read())
                    target = next((row for row in rows if row.get("type") == "page"), None)
                    if target: break
                except Exception:
                    time.sleep(.05)
            assert target and target.get("webSocketDebuggerUrl")
            sock = websocket.create_connection(target["webSocketDebuggerUrl"], timeout=5,
                                               suppress_origin=True, http_no_proxy=["127.0.0.1"])
            ready_expression = """(() => ({
                ready: document.readyState,
                title: document.title,
                editor: !!document.querySelector('[contenteditable][data-cascade-id="%s"]'),
                pane: !!document.querySelector('[data-quotable-pane-cascade-id="%s"]')
            }))()""" % (CID, CID)
            ready_deadline = time.monotonic() + 5
            while time.monotonic() < ready_deadline:
                ready = _call(sock, 1, "Runtime.evaluate", {"expression": ready_expression,
                    "returnByValue": True})["result"]["value"]
                if ready == {"ready": "complete", "title": "fixture", "editor": True, "pane": True}:
                    break
                time.sleep(.05)
            else:
                diagnostic = _call(sock, 2, "Runtime.evaluate", {"expression":
                    "(() => { const e=document.querySelector('[contenteditable]'); return "
                    "{ready:document.readyState,title:document.title,html:e?.innerHTML||'',"
                    "text:e?.textContent||'',codes:Array.from(e?.textContent||'', c=>c.codePointAt(0)),"
                    "selection:String(getSelection()?.toString()||'')}; })()",
                    "returnByValue": True})["result"]["value"]
                pytest.fail(f"Chromium fixture did not become ready: {diagnostic!r}")
            session = Target("session", CID, "fixture", instance="/fixture", provider="antigravity")
            window = Target("window", "fixture", "fixture", instance=":0:fixture", pid=proc.pid,
                            provider="antigravity")
            composer = AntigravityCDPComposer(window, session, timeout=1)
            composer._socket = sock
            composer._port = port
            monkeypatch.setattr(composer, "_identity", lambda: session)
            text = "Ångström One\n二😀"
            try:
                composer.prepare(); composer.native_input(text); composer.verify_inserted()
            except Exception as exc:
                diagnostic = _call(sock, 3, "Runtime.evaluate", {"expression":
                    "(() => { const e=document.querySelector('[contenteditable]'),s=getSelection(); return "
                    "{error:" + json.dumps(type(exc).__name__ + ': ' + str(exc)) + ",html:e?.innerHTML||'',"
                    "text:e?.innerText||'',codes:Array.from(e?.innerText||'',c=>c.codePointAt(0)),"
                    "modelText:window.modelText||'',modelCodes:Array.from(window.modelText||'',c=>c.codePointAt(0)),"
                    "anchor:s?.anchorOffset||0,focus:s?.focusOffset||0,collapsed:!!s?.isCollapsed,"
                    "events:window.eventLog||[],submits:window.submitCount}; })()",
                    "returnByValue": True})["result"]["value"]
                pytest.fail(f"Chromium native input failed: {diagnostic!r}")
            result = _call(sock, 99, "Runtime.evaluate", {"expression":
                "(() => ({text:document.querySelector('[contenteditable]').innerText, "
                "modelText:window.modelText, modelReads:window.modelReads, events:window.eventLog, "
                "disabled:document.querySelector('button').disabled, submits:window.submitCount}))()",
                "returnByValue": True})["result"]["value"]
            assert result["text"].startswith("Ångström One")
            assert result["modelText"] == text
            assert result["modelReads"] > 0
            inputs = [event for event in result["events"] if event["type"] == "input"]
            assert all(event["trusted"] for event in inputs)
            assert [(event["inputType"], event["data"]) for event in inputs] == [
                ("insertLineBreak", None) if char == "\n" else ("insertText", char)
                for char in text
            ]
            assert result["disabled"] is False
            assert result["submits"] == 0
            sock.close()
        finally:
            proc.terminate(); proc.wait(timeout=5)
