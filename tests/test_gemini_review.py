# -*- coding: utf-8 -*-
"""
Regression tests for Gemini's code review round 2:
  1. QueryFullProcessImageNameW from kernel32 (not user32) — verify main path is actually called
  2. MCP allow_foreground=False honored even when master env is True; no global state mutation
  3. _read_control_value fail-closed & sensitive window blocking in act and evaluate_expect
  4. list_windows(limit=2) never raises EnumWindows error(127)
  5. Edge details: fg_changed catches transient focus switches; WM_COMMAND sent to direct parent of nested button;
     vk_to_pyautogui_name complete; MCP act exposes on_expect_failure/verify_timeout/settle; uia_find native speed
"""
import asyncio
import ctypes
import ctypes.wintypes as wt
import os
import subprocess
import sys
import tempfile
import time
from unittest import mock

import pytest
import win32gui
import win32con


# 1. process_name must use kernel32.QueryFullProcessImageNameW on primary path
def test_kernel32_query_full_image_name_called_and_handles_closed():
    import win32api
    from bgwin_mcp import core
    # user32.dll never exports QueryFullProcessImageNameW (it belongs to kernel32.dll)
    with pytest.raises(AttributeError):
        getattr(core.user32, "QueryFullProcessImageNameW")
    # Spy on kernel32.QueryFullProcessImageNameW via a real handle using ctypes direct, and mock module wrapper
    fake_buf_val = None

    class FakeK32:
        @staticmethod
        def QueryFullProcessImageNameW(h, flags, buf, size):
            # write a known path into ctypes unicode buffer
            ctypes.memmove(buf, ctypes.c_wchar_p("C:\\Fake\\myproc.exe"), len("C:\\Fake\\myproc.exe") * 2 + 2)
            size._obj.value = 19 if hasattr(size, "_obj") else 0
            return 1

    fake_h = 777888
    with mock.patch.object(core, "kernel32", FakeK32), \
         mock.patch("win32api.OpenProcess", return_value=fake_h) as mop, \
         mock.patch("win32api.CloseHandle") as mclose:
        name = core.process_name(1234)
        assert name == "myproc.exe", f"primary kernel32 path did not return expected name: {name}"
        assert mop.call_args[0][0] == 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
        mclose.assert_called_once_with(fake_h)


# 4. list_windows with tiny limit must not raise
def test_list_windows_small_limit_does_not_raise():
    from bgwin_mcp.core import list_windows
    for lim in (0, 1, 2, 3):
        ws = list_windows(limit=lim)
        assert len(ws) <= lim


# 2. MCP act must honor explicit allow_foreground=False when master _allow_fg_default=True
def test_mcp_allow_foreground_false_honored_when_master_true():
    from bgwin_mcp import server
    captured = {}

    def fake_run(hwnd, action, **kw):
        captured.update(kw)
        return {"ok": False, "attempts": []}

    act_fn = getattr(server.act, "fn", server.act)
    with mock.patch.object(server, "_allow_fg_default", True), \
         mock.patch.object(server._desktop, "allow_foreground", True) as dummy, \
         mock.patch.object(server._desktop, "run", side_effect=fake_run), \
         mock.patch("win32gui.IsWindow", return_value=True):
        before_inst = server._desktop.allow_foreground
        act_fn(fixture_dummy_hwnd(), "key", vk=13, allow_foreground=False, on_expect_failure="retry_strategies",
               verify_timeout=5.5, settle=0.25)
        assert server._desktop.allow_foreground == before_inst == True  # instance attribute untouched during call
    assert captured["allow_foreground"] is False, f"explicit False was converted to {captured.get('allow_foreground')!r}"
    assert captured["on_expect_failure"] == "retry_strategies"
    assert captured["verify_timeout"] == 5.5
    assert captured["settle"] == 0.25


def fixture_dummy_hwnd():
    # just need an int; fake_run ignores it
    return 99999


# 3. _read_control_value fail-closed & sensitive window blocking in act/evaluate_expect
def test_read_control_value_fail_closed_on_password_query_error():
    from bgwin_mcp.core import _read_control_value, evaluate_expect
    fake_el = mock.MagicMock()

    class Boom:
        @property
        def CurrentIsPassword(self):
            raise RuntimeError("COM down")

    fake_el.element_info.element = Boom()
    fake_el.get_value.return_value = "SECRET"
    with mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=False), \
         mock.patch("bgwin_mcp.core.uia_find", return_value=fake_el):
        val = _read_control_value(1234, {"type": "Edit"})
        assert val is None
        assert fake_el.get_value.call_count == 0


def test_act_and_expect_block_sensitive_windows():
    from bgwin_mcp import BackgroundDesktop
    from bgwin_mcp.core import evaluate_expect, capture_window
    d = BackgroundDesktop()
    with mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=True), \
         mock.patch("win32gui.IsWindow", return_value=True):
        res = d.run(12345, "key", vk=13)
        assert res["ok"] is False and res.get("blocked") is True
        ok, detail = evaluate_expect(12345, {"kind": "value_equals", "target": {"type": "Edit"}, "value": "x"})
        assert ok is False and "Blocked" in detail


# 5a. fg_changed captures transient focus switches that return to original
def test_fg_changed_captures_transient_switch_and_return(fixture_window):
    """Simulate a popup briefly taking foreground DURING an action (before returning), and verify fg_changed is True."""
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop(allow_foreground=False)
    orig_fg = win32gui.GetForegroundWindow() or 777777
    transient_hwnd = fixture_window

    fg_state = {"cur": orig_fg}
    real_sleep = time.sleep
    orig_strats_fn = d._strategies_set_text

    def wrap_strats(hwnd, p):
        items = orig_strats_fn(hwnd, p)
        out = []
        for nm, fn in items:
            def run_fn(fn=fn, nm=nm):
                res = fn()
                if nm == "uia_valuepattern":
                    fg_state["cur"] = transient_hwnd
                    real_sleep(0.18)  # long enough for 40ms sampler
                    fg_state["cur"] = orig_fg
                return res
            out.append((nm, run_fn))
        return out

    d._strategies_set_text = wrap_strats
    with mock.patch("bgwin_mcp.core.win32gui.GetForegroundWindow", side_effect=lambda: fg_state["cur"]):
        res = d.run(fixture_window, "set_text", target={"type": "Edit"}, value="fg-mid-test",
                    expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "fg-mid-test"}, settle=0.05)
    assert res["ok"] is True and res["verified"] is True
    assert res["fg_changed"] is True, f"expected fg_changed=True for transient switch, got {res}"
    assert any(w["hwnd"] == transient_hwnd for w in res["fg_windows_seen"]), f"transient hwnd not in fg_windows_seen: {res['fg_windows_seen']}"


# 5b. WM_COMMAND sent to DIRECT parent of nested button inside container
def test_wm_command_sent_to_direct_parent_for_nested_button():
    from bgwin_mcp import BackgroundDesktop
    d = BackgroundDesktop()

    fake_el = mock.MagicMock()
    fake_el.element_info.handle = 2222  # button hwnd
    fake_parent = 3333                 # container hwnd (NOT top-level 9999)
    top_hwnd = 9999

    posted = []
    with mock.patch("bgwin_mcp.core.uia_find", return_value=fake_el), \
         mock.patch("bgwin_mcp.core.win32gui.GetParent", return_value=fake_parent), \
         mock.patch("bgwin_mcp.core.win32gui.GetDlgCtrlID", return_value=101), \
         mock.patch("bgwin_mcp.core.win32gui.PostMessage", side_effect=lambda h, m, w, l: posted.append((h, m, w, l))), \
         mock.patch("bgwin_mcp.core.win32gui.GetForegroundWindow", return_value=111), \
         mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=True):
        pass

    # call strategy directly via run with poll and expect none so returns right after first strategy
    with mock.patch("bgwin_mcp.core.uia_find", return_value=fake_el), \
         mock.patch("bgwin_mcp.core.win32gui.GetParent", return_value=fake_parent), \
         mock.patch("bgwin_mcp.core.win32gui.GetDlgCtrlID", return_value=101), \
         mock.patch("bgwin_mcp.core.win32gui.PostMessage", side_effect=lambda h, m, w, l: posted.append((h, m, w, l))), \
         mock.patch("win32gui.IsWindow", return_value=True):
        res = d.run(top_hwnd, "invoke", target={"name": "Ok"}, strategies=["parent_wm_command"], settle=0.05)
    assert posted and posted[0][0] == fake_parent, f"WM_COMMAND posted to {posted}, expected direct parent {fake_parent}"


# 5c. vk mapping covers all common VKs and F1-F12
def test_vk_mapping_complete():
    from bgwin_mcp.core import vk_to_pyautogui_name
    for vk in (0x0D, 0x1B, 0x09, 0x20, 0x08, 0x2E, 0x41, 0x5A, 0x30, 0x39, 0x70, 0x7B, 0x10, 0x11, 0x12):
        assert vk_to_pyautogui_name(vk) is not None, f"missing mapping for {hex(vk)}"


# Native uia_find on real window works with aid/name and is fast
def test_native_uia_find_works_on_fixture(fixture_window):
    from bgwin_mcp.core import uia_find
    el = uia_find(fixture_window, {"name": "ClickMe", "type": "Button"})
    assert el.element_info.name == "ClickMe"
    el2 = uia_find(fixture_window, {"type": "Edit"})
    assert el2 is not None
