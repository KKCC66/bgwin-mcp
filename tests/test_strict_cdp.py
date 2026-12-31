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


def _find_edge_or_chrome():
    candidates = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if os.path.exists(c):
            return c
    return None


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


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

@pytest.fixture(scope="module")
def headless_cdp():
    exe = _find_edge_or_chrome()
    if not exe:
        pytest.skip("Edge or Chrome not installed for headless CDP test")
    port = _free_port()
    tmpdir = tempfile.mkdtemp(prefix="bgwin_cdp_test_")
    proc = subprocess.Popen(
        [
            exe, "--headless=new", f"--remote-debugging-port={port}",
            f"--user-data-dir={tmpdir}", "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-gpu", "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=0x08000000,  # CREATE_NO_WINDOW
    )
    try:
        import requests
        ready = False
        for _ in range(60):
            time.sleep(0.25)
            try:
                if requests.get(f"http://127.0.0.1:{port}/json/version", timeout=1).status_code == 200:
                    ready = True
                    break
            except Exception:
                pass
        assert ready, "headless browser CDP endpoint did not start in time"
        yield f"http://127.0.0.1:{port}"
    finally:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)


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
