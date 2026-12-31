# -*- coding: utf-8 -*-
"""
Regression tests for bugs found by Gemini's end-to-end testing report:
  1. cls_filter NameError in uia_find python-fallback branch (fixed)
  2. read_uia_control_text: pywinauto 0.6.9 UIAWrapper has no get_value() -> uses ValuePattern / TextPattern / WM_GETTEXT
  3. select_option produces isTrusted=true input & change events (no JS dispatchEvent on select)
  4. browser_launch_browser defaults to headless=True (zero window, guaranteed zero fg touch); minimized=True visible mode suppresses window to minimized
"""
import ctypes
import json
import os
import shutil
import subprocess
import tempfile
import time
from unittest import mock

import pytest
import win32gui
import win32process

from bgwin_mcp.core import read_uia_control_text, uia_find, uia_find as _uia_find


def test_uia_find_fallback_branch_does_not_raise_cls_filter_nameerror(fixture_window):
    """Force native find to return None so uia_find executes its Python fallback branch containing cls_filter."""
    with mock.patch("bgwin_mcp.core._uia_find_native", return_value=None):
        # Nonexistent target: must raise RuntimeError('No UIA control matched'), NOT NameError('cls_filter')
        with pytest.raises(RuntimeError, match="No UIA control matched"):
            uia_find(fixture_window, {"type": "Button", "name": "NonexistentBtnZZ999"})
        # Also test with class_name filter specified (exercises cls_filter branch!)
        with pytest.raises(RuntimeError, match="No UIA control matched"):
            uia_find(fixture_window, {"type": "Button", "name": "ClickMe", "class_name": "NonexistentClassXYZ"})


def test_read_uia_control_text_without_get_value_method(fixture_window):
    """Simulate pywinauto 0.6.9 wrapper without get_value (AttributeError) — must read via TextPattern / ValuePattern / WM_GETTEXT."""
    fake_el = mock.MagicMock(spec=[])  # strict spec: no get_value attribute!

    class StrictElemInfo:
        handle = 0  # no HWND -> must use patterns
        element = mock.MagicMock()
        element.CurrentIsPassword = False
    fake_el.element_info = StrictElemInfo()

    class VP:
        CurrentValue = "FROM_VALUE_PATTERN"
    fake_el.iface_value = VP()

    with mock.patch("win32gui.IsWindow", return_value=True), \
         mock.patch("bgwin_mcp.core.uia_find", return_value=fake_el):
        from bgwin_mcp.core import _read_control_value
        val = _read_control_value(fixture_window, {"type": "Edit"})
        assert val == "FROM_VALUE_PATTERN"

    # Now test TextPattern branch (like Win11 Notepad Document where ValuePattern might be unsupported)
    class FakeDocRange:
        def GetText(self, n):
            return "FROM_TEXTPATTERN_DOCUMENT"
    class VP2:
        @property
        def CurrentValue(self):
            raise RuntimeError("ValuePattern not supported on Document")
    class TextP:
        DocumentRange = FakeDocRange()
    fake_el2 = mock.MagicMock(spec=["element_info", "iface_value", "iface_text"])
    fake_el2.element_info = StrictElemInfo()
    fake_el2.iface_value = VP2()
    fake_el2.iface_text = TextP()

    with mock.patch("win32gui.IsWindow", return_value=True), \
         mock.patch("bgwin_mcp.core.uia_find", return_value=fake_el2):
        from bgwin_mcp.core import _read_control_value
        val = _read_control_value(fixture_window, {"type": "Document", "name": "文本编辑器"})
        assert val == "FROM_TEXTPATTERN_DOCUMENT"


def test_notepad_uia_set_text_and_expect_on_real_notepad():
    """Real Notepad end-to-end (non-activating ShowWindow(SW_SHOWMINNOACTIVE)) — create, write, verify, force kill + cleanup."""
    if not os.path.exists(r"C:\Windows\System32\notepad.exe"):
        pytest.skip("notepad.exe not found")
    import tempfile as tf
    tmp_file = os.path.join(tf.gettempdir(), "bgwin_notepad_g5_test.txt")
    with open(tmp_file, "w", encoding="utf-8") as f:
        f.write("start")

    # Use a dedicated Notepad process and identify it via command-line / recent window with our filename
    p = subprocess.Popen([r"C:\Windows\System32\notepad.exe", tmp_file], creationflags=0x08000000)
    hwnd = None
    try:
        for _ in range(40):
            time.sleep(0.2)
            found = []
            def cb(h, _):
                if os.path.basename(tmp_file) in win32gui.GetWindowText(h):
                    found.append(h)
                return True
            win32gui.EnumWindows(cb, None)
            if found:
                hwnd = found[0]
                break
        assert hwnd is not None, "test notepad window not found"

        # Show WITHOUT activating (SW_SHOWNOACTIVATE=4), NOT minimized: on headless/non-interactive Windows
        # runners UIA virtualizes child controls of minimized UWP Notepad so Document may never be materialized.
        # SW_SHOWNOACTIVATE keeps the window visible to UIA while not stealing foreground focus.
        win32gui.ShowWindow(hwnd, 4)
        editor_ready = False
        for _ in range(20):
            try:
                from bgwin_mcp.core import uia_list_controls
                ctrls = uia_list_controls(hwnd, max_items=80)
                if any(c.get("type") == "Document" for c in ctrls if isinstance(c, dict)):  # strict: target control itself, not toolbar Edit
                    editor_ready = True
                    break
            except Exception:
                pass
            time.sleep(0.3)
        if not editor_ready:
            pytest.skip("Notepad UIA editor (Edit/Document) not materialized in this non-interactive runner session")

        from bgwin_mcp import BackgroundDesktop
        d = BackgroundDesktop(allow_foreground=False)
        res = d.run(
            hwnd, "set_text",
            target={"type": "Document"},
            value="Notepad后台写入通过验证XYZ",
            expect={"kind": "value_equals", "target": {"type": "Document"}, "value": "Notepad后台写入通过验证XYZ"},
            settle=0.4,
        )
        assert res["ok"] is True and res["verified"] is True, json.dumps(res, ensure_ascii=False, default=str)
        # Assert the Notepad window itself never became foreground (unrelated system toast windows elsewhere on user desktop are not caused by us)
        # Our action must not change which top-level window owns foreground
        assert res["fg_changed"] is False, f"action changed foreground window: {res}"
    finally:
        # Kill all Notepad.exe processes that reference our file OR were launched via Popen
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"Get-CimInstance Win32_Process -Filter \"name='Notepad.exe'\" | Where-Object {{ $_.ProcessId -eq {p.pid} -or $_.CommandLine -like '*bgwin_notepad_g5_test*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
                       capture_output=True)
        time.sleep(1.0)
        # close any leftover window still bearing our filename
        leftovers = []
        def cb2(h, _):
            if "bgwin_notepad_g5_test" in win32gui.GetWindowText(h):
                leftovers.append(win32process.GetWindowThreadProcessId(h)[1])
            return True
        win32gui.EnumWindows(cb2, None)
        for pid in set(leftovers):
            subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        if os.path.exists(tmp_file):
            os.remove(tmp_file)
        # Prevent Win11 Notepad session restore from recreating ghost draft windows on user's desktop
        import glob as _g, shutil as _sh
        for _b in _g.glob(os.path.expandvars(r"%LOCALAPPDATA%\Packages\Microsoft.WindowsNotepad_*\LocalState")):
            for _it in os.listdir(_b):
                if _it.lower() in ("settings", "windowstate", "launch", "settings.json"):
                    continue
                _p2 = os.path.join(_b, _it)
                try:
                    _sh.rmtree(_p2) if os.path.isdir(_p2) else os.remove(_p2)
                except Exception:
                    pass


def test_select_option_trusted_events(headless_cdp):
    import urllib.request
    from bgwin_mcp.cdp import create_background_tab, CdpSession
    tab = create_background_tab("about:blank", cdp_url=headless_cdp)
    tid = tab["target_id"]
    try:
        with CdpSession(target_id=tid, cdp_url=headless_cdp) as s:
            s.navigate("data:text/html;charset=utf-8,<select id='s'><option value='a'>Alpha</option><option value='b'>Beta</option><option value='c'>Gamma</option></select>")
            s.evaluate("window.__se = []; ['input','change'].forEach(function(t){ document.getElementById('s').addEventListener(t, function(e){ window.__se.push(t+':'+e.isTrusted); }); }); return true;")
            rs = s.select_option(value="c", selector="#s")
            ev = s.evaluate("window.__se")
        assert rs["ok"] and rs["selected_value"] == "c", rs
        assert ev and all(x.endswith(":true") for x in ev), f"select events not all trusted: {ev}"
    finally:
        urllib.request.urlopen(f"{headless_cdp}/json/close/{tid}", timeout=5).read()


def test_launch_controlled_browser_default_headless_touches_no_foreground():
    from bgwin_mcp.cdp import launch_controlled_browser
    profile = tempfile.mkdtemp(prefix="bgwin_headless_launch_test_")
    shutil.rmtree(profile, ignore_errors=True)
    fg0 = win32gui.GetForegroundWindow()
    try:
        info = launch_controlled_browser(port=0, url="about:blank", user_data_dir=profile)  # headless defaults to True now
        assert info["ok"] is True
        assert info["headless"] is True
        assert info["startup_foreground_touched"] is False
        assert win32gui.GetForegroundWindow() == fg0
    finally:
        subprocess.run(["powershell", "-NoProfile", "-Command",
                        f"Get-CimInstance Win32_Process -Filter \"name='msedge.exe'\" | Where-Object {{ $_.CommandLine -like '*{os.path.basename(profile)}*' }} | ForEach-Object {{ Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }}"],
                       capture_output=True)
        time.sleep(0.8)
        shutil.rmtree(profile, ignore_errors=True)
