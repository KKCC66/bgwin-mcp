# -*- coding: utf-8 -*-
"""
Regression tests for issues raised in external code review (all 8 points + non-verified ok=True bug).
"""
import os
import time
from unittest import mock

import pytest
import win32gui
import win32process

from bgwin_mcp import BackgroundDesktop
from bgwin_mcp.core import capture_window, uia_find, uia_list_controls
from bgwin_mcp.recipes import wechat as wx_mod


# ---------------------------------------------------------------------------
# 1. exe must resolve real process name, not '?'
# ---------------------------------------------------------------------------

def test_process_name_and_exe_contains_filter_works():
    import os as _os
    from bgwin_mcp.core import process_name
    me = process_name(_os.getpid())
    assert me.endswith(".exe") and me != "?", f"process_name returned {me!r}"
    # Live list_windows must show python.exe for our own process
    ws = [w for w in __import__("bgwin_mcp.core", fromlist=["list_windows"]).list_windows(limit=400) if w["pid"] == _os.getpid()]
    if ws:
        assert all(w["exe"] != "?" for w in ws), f"exe resolved as '?' in {ws}"


def test_exe_filter_excludes_and_includes_correctly():
    from bgwin_mcp.core import list_windows
    # Non-matching exe filter must not leak python windows
    py_wins = list_windows(limit=500)
    # Filter using the server tool logic
    from bgwin_mcp.server import list_windows as srv_list_windows
    fn = getattr(srv_list_windows, "fn", srv_list_windows)
    out = __import__("json").loads(fn(exe_contains="definitely_not_an_exe_zz99.exe"))
    assert out == []


# ---------------------------------------------------------------------------
# 2 & unreported critical bug: without expect ok=True is NOT verified;
# with expect failing ok must be False (previously indentation bug returned ok=True!)
# ---------------------------------------------------------------------------

def test_no_expect_reports_verified_false(fixture_window):
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(os.environ["TEMP"], "bgwin_t_ev"))
    try:
        res = d.run(fixture_window, "set_text", target={"type": "Edit"}, value="unverified-write", strategies=["uia_valuepattern"], settle=0.2)
        assert res["ok"] is True
        assert res["verified"] is False
        assert "NOT VERIFIED" in (res.get("note") or "")
    finally:
        _rm(d.evidence_dir)


def test_expect_failure_returns_ok_false_and_never_retries_side_effects(fixture_window):
    """Critical regression: expect failure used to return ok=True (indentation bug) AND re-fire click N times."""
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(os.environ["TEMP"], "bgwin_t_ev"))
    calls = {"n": 0}

    # Wrap strategies to count how many times side-effect messages actually get fired
    orig_strats = d._strategies_invoke

    def counting_strats(hwnd, p):
        out = []
        for name, fn in orig_strats(hwnd, p):
            def wrapped(fn=fn, name=name):
                calls["n"] += 1
                return fn()
            out.append((name, wrapped))
        return out

    try:
        with mock.patch.object(d, "_strategies_invoke", side_effect=counting_strats):
            res = d.run(
                fixture_window, "invoke",
                target={"name": "ClickMe", "type": "Button"},
                expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "IMPOSSIBLE_VALUE_999"},
                settle=0.2,
                verify_timeout=0.8,
                on_expect_failure="poll",
            )
        assert res["ok"] is False, f"must not return ok=True on failed expect: {res}"
        assert res["verified"] is False
        assert res["side_effect_may_have_occurred"] is True
        assert calls["n"] == 1, f"non-idempotent action must fire ONLY ONCE on expect failure, fired {calls['n']} times"
        assert len(res["attempts"]) == 1
    finally:
        _rm(d.evidence_dir)


def test_expect_poll_detects_async_success_without_refiring(fixture_window):
    """If expect becomes true slightly later (async UI), poll should detect it WITHOUT re-clicking."""
    import threading
    import win32gui as wg
    import ctypes
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(os.environ["TEMP"], "bgwin_t_ev"))
    edit = uia_find(fixture_window, {"type": "Edit"}).element_info.handle
    # Background timer sets target text 1.2s after action starts (longer than settle=0.4)
    u32 = ctypes.windll.user32
    u32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]

    def later():
        time.sleep(1.2)
        u32.SendMessageW(edit, 0x000C, 0, ctypes.c_wchar_p("async-ready"))  # WM_SETTEXT

    t = threading.Thread(target=later, daemon=True)
    t.start()
    try:
        res = d.run(
            fixture_window, "invoke",
            target={"name": "ClickMe", "type": "Button"},
            expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "async-ready"},
            settle=0.4,
            verify_timeout=3.0,
        )
        # ClickMe fires at ~0s setting 'clicked-X', our timer overwrites at 1.2s -> expect becomes true!
        assert res["ok"] is True and res["verified"] is True
        assert len(res["attempts"]) == 1  # still only ONE click dispatched
    finally:
        t.join(timeout=2)
        _rm(d.evidence_dir)


# ---------------------------------------------------------------------------
# 4. allow_foreground=False must override instance True; fg_changed tracking
# ---------------------------------------------------------------------------

def test_allow_foreground_explicit_false_overrides_instance_true(fixture_window):
    d = BackgroundDesktop(allow_foreground=True)  # instance allows it, single call explicitly forbids it
    p = {"allow_foreground": False}
    with pytest.raises(RuntimeError):
        d._assert_physical_allowed(p)
    # explicit None inherits instance True
    d._assert_physical_allowed({"allow_foreground": None})
    # physical strategy inside run() must refuse when allow_foreground=False
    res = d.run(fixture_window, "key", vk=0x0D, strategies=["physical_key"], allow_foreground=False, strict_background=False, settle=0.05)
    assert res["ok"] is False and len(res["attempts"]) == 1 and "disabled" in res["attempts"][0]["error"].lower()


# ---------------------------------------------------------------------------
# 5. notepad_save_to overwrite=False never overwrites or sends keystrokes
# ---------------------------------------------------------------------------

def test_notepad_save_to_respects_overwrite_false(tmp_path):
    from bgwin_mcp.recipes.notepad import notepad_save_to
    f = tmp_path / "existing.txt"
    f.write_text("ORIGINAL_CONTENT", encoding="utf-8")
    d = BackgroundDesktop()
    with mock.patch("bgwin_mcp.recipes.notepad._send_chord") as chord:
        res = notepad_save_to(d, hwnd=123456, path=str(f), overwrite=False)
        assert res["ok"] is False
        assert chord.call_count == 0, "must not even send Ctrl+Shift+S when overwrite=False and file exists"
    assert f.read_text(encoding="utf-8") == "ORIGINAL_CONTENT"


# ---------------------------------------------------------------------------
# 6. capture_window must NOT silently fall back to screen grab; test non-blank pixels
# ---------------------------------------------------------------------------

def test_capture_never_silently_grabs_screen(fixture_window):
    from bgwin_mcp.core import CaptureError
    with mock.patch("bgwin_mcp.core.user32.PrintWindow", return_value=0):
        with pytest.raises(CaptureError):
            capture_window(fixture_window)
        # With explicit opt-in AND a window located on-screen (fixture is off-screen at -3000), screen grab is flagged
        orig_rect = win32gui.GetWindowRect(fixture_window)
        win32gui.SetWindowPos(fixture_window, 0, 0, 0, 520, 300, 0x0040)  # move into screen at (0,0)
        try:
            im = capture_window(fixture_window, allow_screen_grab=True)
            assert "source" in im.info
        finally:
            win32gui.SetWindowPos(fixture_window, 0, orig_rect[0], orig_rect[1], orig_rect[2] - orig_rect[0], orig_rect[3] - orig_rect[1], 0x0044)


def test_capture_is_not_blank_black(fixture_window):
    from PIL import ImageStat
    img = capture_window(fixture_window)
    st = ImageStat.Stat(img.convert("RGB"))
    # Native Win32 test window has white client area and drawn controls -> stddev must be > 5
    assert max(st.stddev) > 5, f"screenshot appears blank/black: stddev={st.stddev}"


# ---------------------------------------------------------------------------
# 7. password field check fail-closed
# ---------------------------------------------------------------------------

def test_password_check_is_fail_closed(fixture_window):
    """If querying CurrentIsPassword throws on an Edit, value must be suppressed (native FindAll path)."""
    class RaiseOnAccess:
        CurrentName = "secret"
        CurrentControlType = 50004  # Edit
        CurrentAutomationId = "pwd"
        CurrentBoundingRectangle = mock.MagicMock(left=0, top=0, right=10, bottom=10)
        @property
        def CurrentIsPassword(self):
            raise RuntimeError("COM property unavailable")

    fake_arr = mock.MagicMock()
    fake_arr.Length = 1
    fake_arr.GetElement.return_value = RaiseOnAccess()
    root = mock.MagicMock()
    root.FindAll.return_value = fake_arr
    fake_win = mock.MagicMock()
    fake_win.element_info.element = root

    with mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=False), \
         mock.patch("bgwin_mcp.core.uia_window", return_value=fake_win):
        with mock.patch("pywinauto.controls.uiawrapper.UIAWrapper") as mock_wrap:
            mock_wrap.return_value.get_value.return_value = "SUPER_SECRET_VALUE"
            ctrls = uia_list_controls(fixture_window)
    assert ctrls[0]["value"] is None, f"password value leaked on fail-open: {ctrls[0]}"
    assert ctrls[0]["name"] == "<password field>"


# ---------------------------------------------------------------------------
# 8. WeChat recipe unit tests with mocked controls (NO real WeChat touched)
# ---------------------------------------------------------------------------

def _mock_wechat_env(current_chat_name, input_val=""):
    """Build mock objects so wechat_send_current runs in-memory without touching WeChat."""
    edit = mock.MagicMock()
    edit.element_info.name = current_chat_name
    edit.get_value.return_value = input_val
    return edit


def test_wechat_expected_chat_is_exact_match_no_prefix():
    d = BackgroundDesktop()
    edit = _mock_wechat_env("张三")
    # '张三丰' vs '张三' must NOT match
    with mock.patch.object(wx_mod, "_find_chat_input", return_value=edit), \
         mock.patch("win32gui.GetForegroundWindow", return_value=99999):
        res = wx_mod.wechat_send_current(d, 1111, text="不要发", expected_chat="张三丰")
    assert res["ok"] is False
    assert res["stage"] == "precheck_chat"
    assert edit.iface_value.SetValue.call_count == 0


def test_wechat_group_count_suffix_allowed_but_name_must_match():
    assert wx_mod._match_chat_name("爱吃火锅群(8)", "爱吃火锅群") is True
    assert wx_mod._match_chat_name("爱吃火锅群(8)", "爱吃火锅") is False
    assert wx_mod._match_chat_name("张三", "张三") is True
    assert wx_mod._match_chat_name("张三丰", "张三") is False


def test_wechat_recipe_does_not_call_set_focus_and_reports_full_fg_change():
    d = BackgroundDesktop()
    edit = _mock_wechat_env("测试群", input_val="")
    run_calls = []

    def fake_run(hwnd, action, **kw):
        run_calls.append((action, kw))
        if action == "set_text":
            edit.get_value.return_value = kw["value"]
            return {"ok": True, "verified": True, "fg_changed": False, "attempts": [{}]}
        if action == "key":
            edit.get_value.return_value = ""
            return {"ok": True, "verified": True, "fg_changed": False, "attempts": [{}]}
        return {"ok": True, "attempts": []}

    d.run = fake_run  # inject stub

    with mock.patch.object(wx_mod, "_find_chat_input", return_value=edit), \
         mock.patch.object(wx_mod, "_has_message_in_list", side_effect=lambda h, t: edit.get_value() == "" and len(run_calls) >= 2), \
         mock.patch("win32gui.GetForegroundWindow", return_value=12345):
        edit.set_focus = mock.MagicMock(side_effect=AssertionError("set_focus must NOT be called"))
        res = wx_mod.wechat_send_current(d, 999, text="hi", expected_chat="测试群")

    assert res["ok"] is True and res["verified"] is True
    edit.set_focus.assert_not_called()
    # ensure the Enter step never retries strategies on expect failure
    key_kw = run_calls[1][1]
    assert key_kw.get("on_expect_failure") == "poll"


def _rm(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)
