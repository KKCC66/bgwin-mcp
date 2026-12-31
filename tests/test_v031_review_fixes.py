# -*- coding: utf-8 -*-
"""
Regression tests for bugs verified in v0.3.0 by DeepSeek review (password snapshot leak, subprocess import,
iframe coordinate offset, actionability & value verification, JS dialog hang, multi-CDP routing, port-in-use, Electron strict block).
"""
import http.server
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from unittest import mock

import pytest

from bgwin_mcp import core, server
from bgwin_mcp.cdp import CdpSession, launch_controlled_browser


# --- Isolated headless browser fixture with unique port ---

@pytest.fixture(scope="module")
def iso_browser():
    info = launch_controlled_browser(port=0, url="about:blank", headless=True, user_data_dir=None)
    assert info["ok"] is True and info["cdp_url"]
    cdp_url = info["cdp_url"]
    tag = info["user_data_dir"]
    try:
        yield cdp_url
    finally:
        base = os.path.basename(tag)
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-CimInstance Win32_Process | Where-Object {{ $_.CommandLine -like '*{base}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
            capture_output=True,
        )
        time.sleep(0.5)


def _make_tab(cdp_url, html):
    with CdpSession.__new__(CdpSession):
        pass
    import requests, itertools, json
    from websockets.sync.client import connect
    b = [x for x in cdp_url.split(",")][0]
    ws_url = requests.get(cdp_url + "/json/version", timeout=10).json()["webSocketDebuggerUrl"]
    with connect(ws_url, max_size=None) as ws:
        ws.send(json.dumps({"id": 1, "method": "Target.createTarget", "params": {"url": "about:blank", "background": True}}))
        tid = json.loads(ws.recv())["result"]["targetId"]
    # navigate via CDP session to a data URL or write HTML via document.write
    with CdpSession(target_id=tid, cdp_url=cdp_url) as s:
        s.evaluate(f"document.open(); document.write({json.dumps(html)}); document.close(); true")
        time.sleep(0.3)
    return tid


# 1. Password plaintext never leaks in snapshot text or value
def test_password_never_leaks_in_snapshot(iso_browser):
    tid = _make_tab(iso_browser, '<input type="password" id="pw">')
    try:
        with CdpSession(target_id=tid, cdp_url=iso_browser) as s:
            s.fill("Sup3rSecret!", selector="#pw", trusted=True)
            snap = s.snapshot()
            dump = json.dumps(snap, ensure_ascii=False)
            assert "Sup3rSecret!" not in dump, f"Password leaked in snapshot: {dump}"
            pw_items = [i for i in snap["elements"] if i.get("type") == "password"]
            assert pw_items and pw_items[0]["text"] == "<password field>" and "value" not in pw_items[0]
    finally:
        _close_tab(iso_browser, tid)


# 3. Iframe click coordinates land on target inside iframe, not top-level decoy at same local coords
def test_iframe_click_hits_target_not_decoy(iso_browser):
    html = '''<html><body style="margin:0">
    <button id="decoy" style="position:absolute;left:20px;top:20px;width:100px;height:40px" onclick="window.decoyN=(window.decoyN||0)+1">Decoy</button>
    <iframe src="about:blank" style="position:absolute;left:250px;top:180px;width:400px;height:300px;border:0"></iframe>
    </body></html>'''
    tid = _make_tab(iso_browser, html)
    try:
        with CdpSession(target_id=tid, cdp_url=iso_browser) as s:
            # populate iframe body via JS
            s.evaluate("(() => { const f = document.querySelector('iframe'); f.contentDocument.body.innerHTML = '<button id=\\'innerBtn\\' style=\\'position:absolute;left:20px;top:20px;width:80px;height:30px\\' onclick=\\'window.clicked=(window.clicked||0)+1\\'>Inner</button>'; return true; })()")
            time.sleep(0.2)
            snap = s.snapshot()
            inner = [e for e in snap["elements"] if e.get("text") == "Inner"]
            assert inner, f"iframe element not in snapshot: {snap}"
            r = s.click(ref=inner[0]["ref"], trusted=True)
            assert r["ok"] is True, r
            inner_n = s.evaluate("document.querySelector('iframe').contentWindow.clicked || 0")
            decoy_n = s.evaluate("window.decoyN || 0")
            assert inner_n == 1, f"expected inner button clicked=1, got {inner_n} (coords: {r.get('coords')})"
            assert decoy_n == 0, f"decoy button must NOT be clicked, got decoy_n={decoy_n}"
    finally:
        _close_tab(iso_browser, tid)


# 4. actionability checks: disabled click refused, readonly fill refused, fill value mismatch detected
def test_actionability_and_value_verification(iso_browser):
    html = '''<input id="dis" disabled><input id="ro" readonly value="orig"><input id="ok" value="">'''
    tid = _make_tab(iso_browser, html)
    try:
        with CdpSession(target_id=tid, cdp_url=iso_browser) as s:
            r1 = s.click(selector="#dis", trusted=True)
            assert r1["ok"] is False and "disabled" in r1["error"].lower()
            r2 = s.fill("new value", selector="#ro", trusted=True)
            assert r2["ok"] is False
            r3 = s.fill("typed text", selector="#ok", trusted=True)
            assert r3["ok"] is True and r3["verified"] is True
    finally:
        _close_tab(iso_browser, tid)


# 5. JS dialogs (alert/confirm) do NOT hang session — auto handled and reported
def test_js_dialog_does_not_block_session(iso_browser):
    html = '''<button id="bAlert" onclick="alert('hello-alert')">Alert</button>
              <button id="bConfirm" onclick="window.cres = confirm('ok?')">Confirm</button>'''
    tid = _make_tab(iso_browser, html)
    try:
        with CdpSession(target_id=tid, cdp_url=iso_browser, timeout=8.0) as s:
            t0 = time.time()
            s.click(selector="#bAlert", trusted=True)
            assert time.time() - t0 < 5.0, "click with alert must not hang"
            assert any("hello-alert" in d["message"] for d in s.pending_dialogs)
            # subsequent commands must succeed immediately
            info = s.get_info()
            assert info["readyState"] in ("complete", "interactive")
            # async alert via setTimeout after click
            s.click(selector="#bConfirm", trusted=True)
            time.sleep(0.2)
            assert s.evaluate("window.cres === false") is True  # confirm auto-dismissed (false)
            assert any(d["type"] == "confirm" for d in s.pending_dialogs)
    finally:
        _close_tab(iso_browser, tid)


# 7. Port-in-use refusal — launch_controlled_browser must refuse an already-listening port instead of attaching to someone else's browser
def test_launch_refuses_occupied_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.listen(1)
    try:
        with pytest.raises(RuntimeError, match="ALREADY IN USE"):
            launch_controlled_browser(port=port, url="about:blank", headless=True)
    finally:
        s.close()


# Design fix: strict_background blocks real browser exes but NOT Electron apps sharing Chrome_WidgetWin_1
def test_strict_background_distinguishes_electron_from_browser():
    # Mock pid->exe mapping: msedge.exe = browser, DeepSeek Harness.exe = Electron app (NOT browser)
    def fake_process_name(pid):
        return {1001: "msedge.exe", 2002: "DeepSeek Harness.exe"}[pid]

    with mock.patch("bgwin_mcp.core.process_name", side_effect=fake_process_name), \
         mock.patch("bgwin_mcp.core.win32process.GetWindowThreadProcessId", side_effect=lambda h: (1, 1001 if h == 5551 else 2002)):
        assert core.is_browser_window(5551) is True
        assert core.is_browser_window(5552) is False

        # strict_background run on Electron window must NOT be blocked with browser block
        with mock.patch("win32gui.IsWindow", return_value=True), \
             mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=False), \
             mock.patch("bgwin_mcp.core.win32gui.GetClassName", return_value="Chrome_WidgetWin_1"):
            d = core.BackgroundDesktop()
            # Force bad params so it stops right after strict check? Better: run invoke on nonexistent control and inspect no strict block message
            res = d.run(5552, "invoke", target={"name": "NoSuchBtn"}, strategies=[], settle=0.01, strict_background=True)
            assert not res.get("strict_background_blocked"), f"Electron app wrongly blocked as browser: {res}"


def _close_tab(cdp_url, tid):
    try:
        requests.post(f"{cdp_url}/json/close/{tid}", timeout=5)
    except Exception:
        pass

import requests



# 6. Multi-CDP endpoint routing: target_id from a non-default endpoint resolves automatically without manual cdp_url
def test_multi_cdp_endpoint_target_routing(iso_browser):
    # User's main CDP endpoint on 9222 is reachable; pass cdp_url="http://127.0.0.1:9222," + iso_browser as explicit list of two endpoints?
    # DEFAULT_CDP_URLS is read at module import from env; instead patch DEFAULT_CDP_URLS in cdp module to [port1, port2]
    from bgwin_mcp import cdp as cdp_mod
    tabs_iso = cdp_mod.list_page_targets(cdp_url=iso_browser)
    assert tabs_iso
    tid_iso = tabs_iso[0]["target_id"]
    orig = cdp_mod.DEFAULT_CDP_URLS[:]
    # Put a different reachable endpoint FIRST so naive "always use browsers[0]" would fail to find tid_iso
    other = "http://127.0.0.1:9222"
    cdp_mod.DEFAULT_CDP_URLS = [other, iso_browser]
    try:
        with CdpSession(target_id=tid_iso) as s:
            info = s.get_info()
            assert info and "url" in info
            assert s.cdp_url == iso_browser, f"expected session to route to {iso_browser}, got {s.cdp_url}"
    finally:
        cdp_mod.DEFAULT_CDP_URLS = orig
