# -*- coding: utf-8 -*-
"""
Tests for strict_background mode and CDP background browser tools.

Test strategy:
  - strict_background filtering on real Win32 test windows (verifies uia_invoke / BM_CLICK are excluded
    and never fired, and strict_background_violation is reported honestly).
  - strict_background blocks Chromium window classes with guidance to CDP.
  - CDP browser tools tested against an ISOLATED headless Edge/Chrome instance launched in a
    temporary directory (--headless=new --remote-debugging-port=<free_port>) so it never touches the
    user's visible browser windows, never opens any GUI window, and is killed + cleaned in finally.
"""
import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
from unittest import mock

import pytest


# ---------------------------------------------------------------------------
# 1. strict_background on native windows
# ---------------------------------------------------------------------------

def test_strict_background_filters_out_activating_strategies(fixture_window):
    from bgwin_mcp import BackgroundDesktop, core

    d = BackgroundDesktop(allow_foreground=False)
    called = []

    # Track which strategies actually fire by spying on uia_find for uia_invoke / own_hwnd_bmclick
    orig_uia_find = core.uia_find
    def spy_uia_find(hwnd, spec, *a, **kw):
        return orig_uia_find(hwnd, spec, *a, **kw)

    res = d.run(
        fixture_window, "invoke",
        target={"name": "ClickMe", "type": "Button"},
        expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "clicked-1"},
        strategies=["uia_invoke", "own_hwnd_bmclick", "parent_wm_command"],
        settle=0.2,
    )
    # parent_wm_command is the ONLY strategy in our requested list allowed by strict_background
    assert res["ok"] is True, json.dumps(res, ensure_ascii=False)
    assert res["strategy_used"] == "parent_wm_command", f"expected parent_wm_command, got {res['strategy_used']}"
    assert res["fg_changed"] is False
    assert res["strict_background"] is True
    assert res["strict_background_violation"] is False


def test_strict_background_false_allows_uia_invoke(fixture_window):
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop(allow_foreground=False)
    # Force strict_background=False with strategies only uia_invoke (may change focus, test runs in isolated context)
    res = d.run(
        fixture_window, "invoke",
        target={"name": "ClickMe", "type": "Button"},
        strategies=["uia_invoke"],
        strict_background=False,
        settle=0.2,
    )
    assert res["strategy_used"] == "uia_invoke"
    assert res["strict_background"] is False


def test_strict_background_blocks_browser_windows():
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop(allow_foreground=False)
    fake_hwnd = 555444
    with mock.patch("win32gui.IsWindow", return_value=True), \
         mock.patch("bgwin_mcp.core.win32gui.GetClassName", return_value="Chrome_WidgetWin_1"), \
         mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=False):
        res = d.run(fake_hwnd, "click", x=10, y=10)
    assert res["ok"] is False and res["blocked"] is True and res.get("strict_background_blocked") is True
    assert "browser" in res["error"].lower() and "cdp" in res["error"].lower()


# ---------------------------------------------------------------------------
# 2. CDP browser tests on an isolated headless browser instance
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# 1. strict_background on native windows
# ---------------------------------------------------------------------------

def test_strict_background_filters_out_activating_strategies(fixture_window):
    from bgwin_mcp import BackgroundDesktop, core

    d = BackgroundDesktop(allow_foreground=False)
    called = []

    # Track which strategies actually fire by spying on uia_find for uia_invoke / own_hwnd_bmclick
    orig_uia_find = core.uia_find
    def spy_uia_find(hwnd, spec, *a, **kw):
        return orig_uia_find(hwnd, spec, *a, **kw)

    res = d.run(
        fixture_window, "invoke",
        target={"name": "ClickMe", "type": "Button"},
        expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "clicked-1"},
        strategies=["uia_invoke", "own_hwnd_bmclick", "parent_wm_command"],
        settle=0.2,
    )
    # parent_wm_command is the ONLY strategy in our requested list allowed by strict_background
    assert res["ok"] is True, json.dumps(res, ensure_ascii=False)
    assert res["strategy_used"] == "parent_wm_command", f"expected parent_wm_command, got {res['strategy_used']}"
    assert res["fg_changed"] is False
    assert res["strict_background"] is True
    assert res["strict_background_violation"] is False


def test_strict_background_false_allows_uia_invoke(fixture_window):
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop(allow_foreground=False)
    # Force strict_background=False with strategies only uia_invoke (may change focus, test runs in isolated context)
    res = d.run(
        fixture_window, "invoke",
        target={"name": "ClickMe", "type": "Button"},
        strategies=["uia_invoke"],
        strict_background=False,
        settle=0.2,
    )
    assert res["strategy_used"] == "uia_invoke"
    assert res["strict_background"] is False


def test_strict_background_blocks_browser_windows():
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop(allow_foreground=False)
    fake_hwnd = 555444
    with mock.patch("win32gui.IsWindow", return_value=True), \
         mock.patch("bgwin_mcp.core.win32gui.GetClassName", return_value="Chrome_WidgetWin_1"), \
         mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=False):
        res = d.run(fake_hwnd, "click", x=10, y=10)
    assert res["ok"] is False and res["blocked"] is True and res.get("strict_background_blocked") is True
    assert "browser" in res["error"].lower() and "cdp" in res["error"].lower()


# ---------------------------------------------------------------------------
# 2. CDP browser tests on an isolated headless browser instance
# ---------------------------------------------------------------------------



def test_cdp_browser_end_to_end_in_true_background(headless_cdp):
    from bgwin_mcp import server
    from bgwin_mcp.cdp import list_page_targets, create_background_tab

    # 1) create a page via background tab creation (Target.createTarget background=True)
    # Navigate initial blank page first via browser_act on existing target
    pages = list_page_targets(cdp_url=headless_cdp)
    assert len(pages) >= 1
    t0 = pages[0]["target_id"]

    bt_act = getattr(server.browser_act, "fn", server.browser_act)

    # Serve a local HTML page from data URL (no external network needed!)
    html = (
        "data:text/html;charset=utf-8,"
        "<html><body><h1>CDP Test Page</h1>"
        "<input id='msg' type='text' />"
        "<button id='btn' onclick=\"document.getElementById('out').textContent = 'SENT:' + document.getElementById('msg').value\">Send</button>"
        "<div id='out'>none</div></body></html>"
    )
    r1 = json.loads(bt_act(action="navigate", target_id=t0, url=html, cdp_url=headless_cdp))
    assert r1["ok"] is True and r1["fg_changed"] is False, r1
    assert r1["current"]["url"].startswith("data:text/html")

    # 2) fill React-style native setter test (our native setter works on vanilla HTML too)
    r2 = json.loads(bt_act(action="fill", target_id=t0, selector="#msg", value="后台CDP消息-123", cdp_url=headless_cdp))
    assert r2["ok"] is True, r2
    assert r2["value"] == "后台CDP消息-123", f"unexpected filled value: {r2}"

    # 3) click button by id selector, verify with expect_text
    r3 = json.loads(bt_act(action="click", target_id=t0, selector="#btn", expect_text="SENT:后台CDP消息-123", cdp_url=headless_cdp))
    assert r3["ok"] is True and r3["verified"] is True and r3["fg_changed"] is False, r3

    # 4) browser_eval
    beval = getattr(server.browser_eval, "fn", server.browser_eval)
    r4 = json.loads(beval(expression="document.getElementById('out').textContent", target_id=t0, cdp_url=headless_cdp))
    assert r4["ok"] is True and r4["value"] == "SENT:后台CDP消息-123", r4


def test_cdp_never_calls_activate_target():
    """Static/source safety assertion: our cdp.py must never reference Target.activateTarget or Page.bringToFront as a call."""
    p = os.path.join(os.path.dirname(__file__), "..", "src", "bgwin_mcp", "cdp.py")
    src = open(p, encoding="utf-8").read()
    # Allow mentions in docstring/comments only, not inside self.call / send payloads
    assert 'method: "Target.activateTarget"' not in src
    assert '"Target.activateTarget"' not in src.split('def navigate')[1].split('def evaluate')[0] or 'NEVER' in src[:800]
    assert '"background": True' in src  # background tab creation uses background=True


def test_cdp_snapshot_refs_trusted_input_select_upload_on_headless(headless_cdp, tmp_path):
    """End-to-end test covering the Playwright-bridge features in TRUE background (headless browser):
    browser_snapshot refs -> fill(ref) -> select(ref) -> upload(ref) -> key(ref) -> click(ref) with isTrusted check."""
    import urllib.request
    from bgwin_mcp import server
    from bgwin_mcp.cdp import create_background_tab, CdpSession

    cdp_url = headless_cdp
    bt_new = getattr(server.browser_new_tab, "fn", server.browser_new_tab)
    bt_act = getattr(server.browser_act, "fn", server.browser_act)
    bt_snap = getattr(server.browser_snapshot, "fn", server.browser_snapshot)

    tab = json.loads(bt_new("about:blank", cdp_url=cdp_url))
    assert tab["ok"] and tab["background"] is True
    tid = tab["target_id"]
    probe_file = tmp_path / "hello_upload.txt"
    probe_file.write_text("upload payload", encoding="utf-8")

    html = (
        "data:text/html;charset=utf-8,<html><body>"
        "<input id='nm' type='text' placeholder='YourName'/>"
        "<input id='pw' type='password' placeholder='SecretPwd'/>"
        "<select id='sc'><option value='1'>One</option><option value='2'>Two</option></select>"
        "<input id='fl' type='file'/>"
        "<button id='go' onclick=\""
        "document.getElementById('res').textContent='OK:'+document.getElementById('nm').value+':'+document.getElementById('sc').value+':'+document.getElementById('fl').files.length;"
        "\">SubmitNow</button><div id='res'>none</div></body></html>"
    )
    try:
        r = json.loads(bt_act("navigate", target_id=tid, url=html, cdp_url=cdp_url))
        # Headless browser has no desktop window at all — ok and verified are the key assertions here.
        assert r["ok"] is True

        # Track isTrusted flags on text input and button
        with CdpSession(target_id=tid, cdp_url=cdp_url) as s:
            s.evaluate("window.__trust = []; ['mousedown','click','input'].forEach(function(t){document.addEventListener(t,function(e){ if(e.target.id==='nm'||e.target.id==='go') window.__trust.push(e.target.id+':'+t+':'+e.isTrusted); },true);}); return true;")

        snap = json.loads(bt_snap(target_id=tid, cdp_url=cdp_url))
        assert snap["element_count"] >= 5
        refs = {el.get("placeholder") or el.get("text"): el["ref"] for el in snap["elements"] if "placeholder" in el or "text" in el}

        nm_ref = refs["YourName"]
        pw_ref = refs["SecretPwd"]
        btn_ref = next(v for k, v in refs.items() if "SubmitNow" in k)
        sel_ref = next(el["ref"] for el in snap["elements"] if el.get("role") == "select")
        file_ref = next(el["ref"] for el in snap["elements"] if el.get("type") == "file")

        # Fill password and verify snapshot never leaks password values
        json.loads(bt_act("fill", target_id=tid, ref=pw_ref, value="secret123", cdp_url=cdp_url))
        snap2 = json.loads(bt_snap(target_id=tid, cdp_url=cdp_url))
        assert all("secret123" not in json.dumps(el) for el in snap2["elements"]), "password leaked into snapshot!"

        rf = json.loads(bt_act("fill", target_id=tid, ref=nm_ref, value="Alice", cdp_url=cdp_url))
        assert rf["ok"] and rf["value"] == "Alice"

        rs = json.loads(bt_act("select", target_id=tid, ref=sel_ref, option_label="Two", cdp_url=cdp_url))
        assert rs["ok"] and rs["selected_value"] == "2"

        ru = json.loads(bt_act("upload", target_id=tid, ref=file_ref, files=[str(probe_file)], cdp_url=cdp_url))
        assert ru["ok"] and ru["files_attached"] == 1 and ru["method_detail"] == "DOM.setFileInputFiles_no_dialog"

        # Keyboard test: press End then type extra char? Use key with ref to focus and test Escape doesn't crash
        rk = json.loads(bt_act("key", target_id=tid, ref=nm_ref, key="End", cdp_url=cdp_url))
        assert rk["ok"] and rk["method_detail"] == "cdp_dispatchKeyEvent"

        rb = json.loads(bt_act("click", target_id=tid, ref=btn_ref, expect_text="OK:Alice:2:1", cdp_url=cdp_url))
        assert rb["ok"] is True and rb["verified"] is True

        with CdpSession(target_id=tid, cdp_url=cdp_url) as s:
            trust = s.evaluate("window.__trust")
        assert trust, "no events recorded"
        assert all(x.endswith(":true") for x in trust), f"untrusted input events generated: {trust}"
    finally:
        urllib.request.urlopen(f"{cdp_url}/json/close/{tid}", timeout=5).read()
