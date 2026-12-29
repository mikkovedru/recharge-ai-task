"""Safety boundaries for the optional Antigravity Desktop debugger path."""
import json
import shutil
import subprocess
from dataclasses import replace
from types import SimpleNamespace

import pytest

from recharge_ai_task import antigravity_cdp as cdp
from recharge_ai_task.domain.errors import DeliveryUncertain, ProviderUnavailable
from recharge_ai_task.targets import Target


CID = "f5352351-728e-4596-a469-b9526856ebce"
WINDOW = Target("window", "123", "Chat...", instance=":0:456", pid=456, provider="antigravity")
SESSION = Target("session", CID, "Chat title", provider="antigravity")
READY = {"valid": True, "pageFocused": True, "focused": True, "empty": True}


def listener(pid, ip="127.0.0.1", port=1234):
    return SimpleNamespace(pid=pid, laddr=SimpleNamespace(ip=ip, port=port), status=cdp.psutil.CONN_LISTEN)


@pytest.mark.parametrize("rows, main_rows, allowed", [
    ([listener(456)], [listener(456)], True),
    ([listener(None)], [listener(456)], False),
    ([listener(999)], [listener(456)], False),
    ([listener(456, "0.0.0.0")], [listener(456)], False),
    ([listener(456)], [], False),
])
def test_listener_requires_known_process_tree_and_loopback(monkeypatch, rows, main_rows, allowed):
    process = SimpleNamespace(pid=456, uids=lambda: SimpleNamespace(real=cdp.os.getuid()),
                              children=lambda recursive: [], net_connections=lambda kind: main_rows)
    monkeypatch.setattr(cdp.psutil, "Process", lambda _pid: process)
    monkeypatch.setattr(cdp.psutil, "net_connections", lambda kind: rows)
    assert cdp._listener_is_owned(456, 1234) is allowed


def test_page_url_cannot_leave_verified_loopback_endpoint():
    page = {"type": "page", "id": "ABC123", "webSocketDebuggerUrl": "ws://127.0.0.1:1234/devtools/page/ABC123"}
    assert cdp._page_socket_url(page, 1234)
    for url in ("ws://localhost:1234/devtools/page/ABC123", "ws://127.0.0.1:1235/devtools/page/ABC123",
                "ws://127.0.0.1:1234/devtools/page/OTHER", "ws://127.0.0.1:1234/devtools/page/ABC123?x=1"):
        assert cdp._page_socket_url({**page, "webSocketDebuggerUrl": url}, 1234) is None


@pytest.mark.parametrize("change", ["profile", "process_start", "port", "active_chat"])
def test_identity_rejects_changed_profile_process_port_or_active_chat(monkeypatch, tmp_path, change):
    from dataclasses import replace
    from recharge_ai_task import antigravity, session_catalog, targets

    profile = tmp_path / "antigravity"
    profile.mkdir()
    port_file = tmp_path / "DevToolsActivePort"
    port_file.write_text("1234\n")
    session = replace(SESSION, instance=str(profile), endpoint=str(profile / f"{CID}.db"),
                      status="Open in Antigravity Desktop", task_status="Idle")
    state = {"start": 10.0, "session": session, "profile": profile}
    monkeypatch.setattr(antigravity, "antigravity_app_home", lambda: state["profile"])
    monkeypatch.setattr(antigravity, "antigravity_desktop_config_dir", lambda: tmp_path)
    monkeypatch.setattr(session_catalog, "validate_session", lambda _target: state["session"])
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW])
    monkeypatch.setattr(cdp.psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: "/opt/antigravity-app", create_time=lambda: state["start"]))
    monkeypatch.setattr(cdp, "_listener_is_owned", lambda *_: True)
    composer = cdp.AntigravityCDPComposer(WINDOW, session)
    assert composer._identity() == session
    if change == "profile":
        state["profile"] = tmp_path / "different"
    elif change == "process_start":
        state["start"] = 11.0
    elif change == "port":
        port_file.write_text("1235\n")
    else:
        state["session"] = replace(session, id="00000000-0000-0000-0000-000000000000")
    with pytest.raises(ProviderUnavailable):
        composer._identity()


def test_read_only_inspector_allows_busy_exact_chat_but_strict_sender_rejects(monkeypatch, tmp_path):
    from recharge_ai_task import antigravity, session_catalog, targets
    profile = tmp_path / "antigravity"; profile.mkdir()
    port_file = tmp_path / "DevToolsActivePort"; port_file.write_text("1234\n")
    busy = replace(SESSION, instance=str(profile), endpoint=str(profile / f"{CID}.db"),
                   status="Open in Antigravity Desktop", task_status="Running")
    monkeypatch.setattr(antigravity, "antigravity_app_home", lambda: profile)
    monkeypatch.setattr(antigravity, "antigravity_desktop_config_dir", lambda: tmp_path)
    monkeypatch.setattr(session_catalog, "validate_session", lambda _target: busy)
    monkeypatch.setattr(targets, "discover_windows", lambda _provider: [WINDOW])
    monkeypatch.setattr(cdp.psutil, "Process", lambda _pid: SimpleNamespace(
        exe=lambda: "/opt/antigravity-app", uids=lambda: SimpleNamespace(real=cdp.os.getuid())))
    monkeypatch.setattr(cdp, "_listener_is_owned", lambda *_: True)
    monkeypatch.setattr(cdp, "_read_targets", lambda *_: [{
        "type": "page", "id": "ABC123", "title": "Chat title",
        "webSocketDebuggerUrl": "ws://127.0.0.1:1234/devtools/page/ABC123"}])
    class Socket:
        def __init__(self): self.calls=[]
        def send(self, payload): self.calls.append(json.loads(payload))
        def recv(self): return json.dumps({"id": 1, "result": {"result": {"value": READY}}})
        def close(self): pass
    sockets=[]
    def connect(*_a, **_kw):
        sock=Socket(); sockets.append(sock); return sock
    monkeypatch.setattr(cdp.websocket, "create_connection", connect)
    inspected = cdp.inspect_composer_read_only(WINDOW, busy)
    assert inspected["session"].task_status == "Running"
    assert inspected["composer"]["empty"] is True
    assert [call["method"] for call in sockets[0].calls] == ["Runtime.evaluate"]
    assert "requestFocus = false" in sockets[0].calls[0]["params"]["expression"]
    with pytest.raises(ProviderUnavailable, match="safely idle"):
        cdp.AntigravityCDPComposer(WINDOW, busy)._identity()


def test_read_only_inspector_rejects_wrong_profile(monkeypatch, tmp_path):
    profile = tmp_path / "antigravity"; profile.mkdir()
    monkeypatch.setattr(cdp, "_listener_is_owned", lambda *_: True)
    with pytest.raises(ProviderUnavailable, match="identity|profile mismatch"):
        cdp.inspect_composer_read_only(WINDOW, replace(SESSION, instance=str(profile),
            endpoint=str(profile / f"{CID}.db")))


def run_dom_fixture(fixture, *, focus=False, expected_text=None):
    setup = """const f=FIXTURE; const rect=()=>({width:1,height:1,left:f.offscreen?200:1,right:f.offscreen?201:2,top:1,bottom:2});
    const pane={getAttribute:k=>f.pane,getBoundingClientRect:rect};
    const cascade={getAttribute:k=>f.cascade}; const editor={innerText:f.newline?String.fromCharCode(10):(f.text??''),textContent:f.textContent??(f.newline?'':(f.text??'')),children:f.br?[{tagName:f.paragraph?'P':'BR',children:f.paragraph?[{tagName:'BR'}]:[],firstElementChild:f.paragraph?{tagName:'BR'}:null}]:[],get firstElementChild(){return this.children[0]},getAttribute:k=>k==='aria-label'?'Message input':'',
      getBoundingClientRect:rect,hasAttribute:k=>!!f[k],closest:k=>k.startsWith('[inert]')?(f.blocked?editor:null):k==='[data-cascade-id]'?cascade:pane,focus:()=>{if(f.focusDraft)editor.innerText='draft'}};
    if (f.modelKnown || f.modelError) editor.__lexicalEditor={getEditorState:()=>{if(f.modelError)throw new Error('model read failed');const state={_nodeMap:new Map([['root',{getTextContent:()=>f.modelText}]])};return { _nodeMap:state._nodeMap, read:fn=>fn() };}};
    global.document={visibilityState:'visible',activeElement:editor,hasFocus:()=>true,
      querySelectorAll:k=>k==='[data-quotable-pane-cascade-id]'?Array(f.panes).fill(pane):Array(f.composers).fill(editor)};
    global.innerWidth=100;global.innerHeight=100;global.getComputedStyle=()=>({visibility:'visible',display:'block',opacity:f.transparent?'0':'1'});
      console.log(JSON.stringify(EXPR));""".replace("FIXTURE", fixture).replace(
        "EXPR", cdp._composer_expression(CID, focus=focus, expected_text=expected_text))
    result = subprocess.run([shutil.which("node"), "-e", setup], capture_output=True, text=True, check=True)
    return json.loads(result.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
@pytest.mark.parametrize("pane_id,cascade_id,pane_count,composer_count,valid", [
    (CID, CID, 1, 1, True),
    ("other", CID, 1, 1, False),
    (CID, "other", 1, 1, False),
    (CID, CID, 2, 1, False),
    (CID, CID, 1, 2, False),
])
def test_dom_requires_unique_pane_and_composer_with_exact_chat_id(pane_id, cascade_id, pane_count, composer_count, valid):
    fixture = json.dumps({"pane": pane_id, "cascade": cascade_id, "panes": pane_count, "composers": composer_count})
    assert run_dom_fixture(fixture)["valid"] is valid


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
@pytest.mark.parametrize("blocker", ["offscreen", "transparent", "blocked", "disabled", "readonly"])
def test_dom_rejects_invisible_or_disabled_composer(blocker):
    fixture = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1, blocker: True})
    assert run_dom_fixture(fixture)["valid"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
def test_dom_rechecks_draft_after_focusing_composer():
    fixture = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1, "focusDraft": True})
    assert run_dom_fixture(fixture, focus=True)["empty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
def test_dom_accepts_only_structural_br_as_empty_composer():
    empty = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1, "newline": True, "br": True, "paragraph": True})
    whitespace = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1, "text": " "})
    assert run_dom_fixture(empty)["empty"] is True
    assert run_dom_fixture(whitespace)["empty"] is False
    newline_node = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1,
                               "newline": True, "textContent": "\n", "br": True, "paragraph": True})
    assert run_dom_fixture(newline_node)["empty"] is False


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
def test_dom_model_state_overrides_stale_dom_text():
    stale = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1,
                        "text": "draft", "modelKnown": True, "modelText": ""})
    partial = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1,
                          "text": "message", "modelKnown": True, "modelText": "mes"})
    assert run_dom_fixture(stale)["valid"] is True
    assert run_dom_fixture(stale, focus=False)["empty"] is False
    assert run_dom_fixture(stale, expected_text="draft")["matches"] is False
    assert run_dom_fixture(partial)["valid"] is True
    expression = cdp._composer_expression(CID, expected_text="message")
    assert run_dom_fixture(partial)["matches"] is False
    assert "getEditorState" in expression
    filler = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1,
                         "text": "message\n\n", "modelKnown": True, "modelText": "message"})
    assert run_dom_fixture(filler, expected_text="message")["matches"] is True


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is needed to exercise the DOM expression")
def test_dom_model_read_error_fails_closed():
    fixture = json.dumps({"pane": CID, "cascade": CID, "panes": 1, "composers": 1,
                          "modelError": True})
    state = run_dom_fixture(fixture)
    assert state["valid"] is False


def make_prepared(monkeypatch, states):
    composer = cdp.AntigravityCDPComposer(WINDOW, SESSION)
    composer._port = 1234
    monkeypatch.setattr(composer, "_identity", lambda: SESSION)
    monkeypatch.setattr(cdp, "_read_targets", lambda *_: [{"type": "page", "id": "ABC123", "title": "Chat title", "webSocketDebuggerUrl": "ws://127.0.0.1:1234/devtools/page/ABC123"}])
    sockets = []
    class Socket:
        def close(self): pass
    def connect(*_args, **_kwargs):
        sock = Socket(); sockets.append(sock); return sock
    monkeypatch.setattr(cdp.websocket, "create_connection", connect)
    iterator = iter(states)
    monkeypatch.setattr(composer, "_evaluate", lambda **_kwargs: next(iterator))
    return composer


def mark_inserted(composer, text):
    composer._insertion_attempted = True
    composer._inserted_text = text


def test_existing_draft_withholds_before_any_insertion(monkeypatch):
    composer = make_prepared(monkeypatch, [{**READY, "empty": False}])
    with pytest.raises(ProviderUnavailable, match="draft"):
        composer.prepare()
    assert not composer._insertion_attempted


def test_ambiguous_matching_pages_withhold_before_input(monkeypatch):
    composer = make_prepared(monkeypatch, [READY, READY])
    pages = [
        {"type": "page", "id": page_id, "title": "Chat title",
         "webSocketDebuggerUrl": f"ws://127.0.0.1:1234/devtools/page/{page_id}"}
        for page_id in ("ABC123", "DEF456")
    ]
    monkeypatch.setattr(cdp, "_read_targets", lambda *_: pages)
    with pytest.raises(ProviderUnavailable, match="exactly one"):
        composer.prepare()
    assert not composer._insertion_attempted


def test_focus_theft_before_insertion_withholds_without_input(monkeypatch):
    composer = make_prepared(monkeypatch, [READY, READY, {**READY, "focused": False}])
    composer.prepare()
    with pytest.raises(DeliveryUncertain, match="changed during native input"):
        composer.verify_native_text("message")
    assert not composer._insertion_attempted


def test_literal_multiline_input_is_inserted_once_and_verified(monkeypatch):
    text = "line one\nCID EXPECTED FOCUS\nline three"
    composer = make_prepared(monkeypatch, [READY, READY, {**READY, "matches": True}])
    calls = []
    monkeypatch.setattr(composer, "_call", lambda method, params=None: calls.append((method, params)) or {})
    monkeypatch.setattr(composer, "_evaluate_send_button", lambda _text: {
        "valid": True, "pageFocused": True, "focused": True, "matches": True,
        "sendCount": 1, "sendEnabled": True})
    composer.prepare(); mark_inserted(composer, text); composer.verify_inserted()
    assert calls == []
    with pytest.raises(ProviderUnavailable):
        composer.native_input(text)
    assert calls == []
    assert json.dumps(text) in cdp._composer_expression(CID, expected_text=text)


def test_native_input_rejects_unsupported_control_characters(monkeypatch):
    composer = cdp.AntigravityCDPComposer(WINDOW, SESSION)
    composer._socket = object()
    with pytest.raises(ProviderUnavailable):
        composer.native_input("bad\tcontrol")
    assert not composer._insertion_attempted


def test_native_input_pre_key_identity_failure_is_withheld(monkeypatch):
    composer = cdp.AntigravityCDPComposer(WINDOW, SESSION)
    composer._socket = object()
    monkeypatch.setattr(composer, "verify_empty", lambda: (_ for _ in ()).throw(
        ProviderUnavailable("identity changed")))
    with pytest.raises(ProviderUnavailable, match="identity changed"):
        composer.native_input("message")
    assert composer._insertion_attempted is False


def test_native_input_identity_failure_after_key_is_uncertain(monkeypatch):
    composer = cdp.AntigravityCDPComposer(WINDOW, SESSION)
    composer._socket = object()
    identities = [0]
    def identity():
        identities[0] += 1
        if identities[0] >= 2:
            raise ProviderUnavailable("identity changed")
        return SESSION
    monkeypatch.setattr(composer, "_identity", identity)
    monkeypatch.setattr(composer, "verify_empty", lambda: None)
    monkeypatch.setattr(composer, "_evaluate", lambda **_kwargs: {**READY, "matches": True})
    monkeypatch.setattr(composer, "_call", lambda *_args, **_kwargs: {})
    with pytest.raises(DeliveryUncertain, match="may have occurred"):
        composer.native_input("ab")
    assert composer._insertion_attempted is True


def test_native_input_uses_cr_payload_for_logical_newline(monkeypatch):
    composer = cdp.AntigravityCDPComposer(WINDOW, SESSION)
    composer._socket = object()
    calls = []
    monkeypatch.setattr(composer, "_identity", lambda: SESSION)
    monkeypatch.setattr(composer, "verify_empty", lambda: None)
    monkeypatch.setattr(composer, "_evaluate", lambda **_kwargs: {**READY, "matches": True})
    monkeypatch.setattr(composer, "verify_native_text", lambda _text: None)
    monkeypatch.setattr(composer, "_call", lambda method, params=None: calls.append((method, params)) or {})
    composer.native_input("a\nb")
    newline = [params for method, params in calls if method == "Input.dispatchKeyEvent"
               and params["key"] == "Enter"]
    assert [params["type"] for params in newline] == ["keyDown", "keyUp"]
    assert all(params["text"] == "\r" and params["unmodifiedText"] == "\r" for params in newline)
    assert all(params["modifiers"] == 8 for params in newline)


def test_native_input_with_disabled_send_withholds_submit_state(monkeypatch):
    composer = make_prepared(monkeypatch, [READY, READY, {**READY, "matches": True}])
    composer.timeout = .25
    composer.prepare(); mark_inserted(composer, "message")
    monkeypatch.setattr(composer, "_evaluate_send_button", lambda _text: {
        "valid": True, "pageFocused": True, "focused": True, "matches": True,
        "sendCount": 1, "sendEnabled": False})
    with pytest.raises(DeliveryUncertain, match="Cannot verify Antigravity composer"):
        composer.verify_inserted()


def test_focus_theft_after_insertion_is_uncertain(monkeypatch):
    composer = make_prepared(monkeypatch, [READY, READY, READY, {**READY, "focused": False, "matches": True}])
    monkeypatch.setattr(composer, "_call", lambda *_args, **_kwargs: {})
    composer.prepare(); mark_inserted(composer, "message")
    with pytest.raises(DeliveryUncertain):
        composer.verify_inserted()


def test_cdp_fallback_submits_once_and_never_retries_on_missing_ack(monkeypatch):
    from dataclasses import replace
    from recharge_ai_task import antigravity, session_catalog, session_delivery, target_delivery
    from recharge_ai_task.wayland_input import NativeComposerUnavailable

    fresh = replace(SESSION, status="Open in Antigravity Desktop")
    monkeypatch.setattr(session_catalog, "_read_antigravity_sessions", lambda *_a, **_kw: [fresh])
    monkeypatch.setattr(antigravity, "antigravity_send_shortcut", lambda: "modEnter")
    monkeypatch.setattr(target_delivery, "_send_window", lambda *_a, **_kw: (_ for _ in ()).throw(NativeComposerUnavailable("no bridge")))
    monkeypatch.setattr(session_delivery.subprocess, "check_output", lambda *_a, **_kw: WINDOW.id)
    monkeypatch.setattr(session_delivery.subprocess, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(session_delivery, "_antigravity_delivery_snapshot", lambda *_a: object())
    monkeypatch.setattr(session_delivery, "_antigravity_delivery_confirmed", lambda *_a: False)
    calls = []
    class Composer:
        def __init__(self, *_a): pass
        def prepare(self): calls.append("prepare")
        def verify_empty(self): calls.append("empty")
        def verify_native_text(self, _text): calls.append("phase")
        def native_input(self, message): calls.append(("native", message))
        def verify_inserted(self): calls.append("verify")
        def close(self): calls.append("close")
    monkeypatch.setattr(cdp, "AntigravityCDPComposer", Composer)
    monkeypatch.setattr(target_delivery, "_press_window_submit", lambda *_a, **_kw: calls.append("submit"))
    with pytest.raises(DeliveryUncertain, match="did not confirm"):
        session_delivery._send_and_verify_antigravity_window(WINDOW, fresh, "one\ntwo", key_delay=0, verify_timeout=.2)
    assert calls == ["prepare", ("native", "one\ntwo"), "verify", "submit", "close"]


def test_cdp_focus_theft_after_insertion_never_submits(monkeypatch):
    from recharge_ai_task import session_delivery, target_delivery
    calls = []
    class Composer:
        def __init__(self, *_a): pass
        def prepare(self): calls.append("prepare")
        def verify_empty(self): calls.append("empty")
        def verify_native_text(self, _text): calls.append("phase")
        def native_input(self, _message): calls.append("native")
        def verify_inserted(self): raise DeliveryUncertain("focus lost")
        def close(self): calls.append("close")
    monkeypatch.setattr(cdp, "AntigravityCDPComposer", Composer)
    monkeypatch.setattr(session_delivery.subprocess, "check_output", lambda *_a, **_kw: WINDOW.id)
    monkeypatch.setattr(session_delivery.subprocess, "run", lambda *_a, **_kw: None)
    monkeypatch.setattr(target_delivery, "_press_window_submit", lambda *_a, **_kw: pytest.fail("must not submit"))
    with pytest.raises(DeliveryUncertain):
        session_delivery._insert_antigravity_cdp(WINDOW, SESSION, "message", "enter", key_delay=0)
    assert calls == ["prepare", "native", "close"]


def test_cdp_fallback_uses_native_unicode_multiline_input_without_early_submit(monkeypatch):
    from recharge_ai_task import session_delivery, target_delivery
    calls = []
    commands = []
    class Composer:
        def __init__(self, *_a): pass
        def prepare(self): calls.append("prepare")
        def verify_empty(self): calls.append("empty")
        def verify_native_text(self, _text): calls.append("phase")
        def native_input(self, message): calls.append(("native", message))
        def verify_inserted(self): calls.append("verify")
        def close(self): calls.append("close")
    monkeypatch.setattr(cdp, "AntigravityCDPComposer", Composer)
    monkeypatch.setattr(session_delivery.subprocess, "check_output", lambda *_a, **_kw: WINDOW.id)
    monkeypatch.setattr(session_delivery.subprocess, "run", lambda command, **_kw: commands.append(command))
    monkeypatch.setattr(target_delivery, "_press_window_submit", lambda *_a, **_kw: calls.append("submit"))
    session_delivery._insert_antigravity_cdp(WINDOW, SESSION, "Ångström one\n二", "modEnter", key_delay=0)
    assert commands == []
    assert calls == ["prepare", ("native", "Ångström one\n二"), "verify", "submit", "close"]
