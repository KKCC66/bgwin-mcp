# -*- coding: utf-8 -*-
"""Test fixtures: spawn an isolated native Win32 window (with real Button + Edit controls)
in a child process with CREATE_NO_WINDOW, run tests against it, then force-terminate in finally.
"""
import os
import socket
import shutil
import subprocess
import sys
import tempfile
import time

import pytest

TARGET_SCRIPT = r'''
import sys, ctypes, ctypes.wintypes as wt
import win32gui, win32con
u = ctypes.windll.user32
u.DefWindowProcW.argtypes = [wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM]
u.DefWindowProcW.restype = ctypes.c_longlong
WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_longlong, wt.HWND, ctypes.c_uint, wt.WPARAM, wt.LPARAM)

class WC(ctypes.Structure):
    _fields_ = [("style", ctypes.c_uint), ("lpfnWndProc", WNDPROC), ("cbClsExtra", ctypes.c_int),
                ("cbWndExtra", ctypes.c_int), ("hInstance", wt.HINSTANCE), ("hIcon", wt.HICON),
                ("hCursor", wt.HANDLE), ("hbrBackground", wt.HBRUSH), ("lpszMenuName", wt.LPCWSTR),
                ("lpszClassName", wt.LPCWSTR)]

clicks = {"n": 0}
@WNDPROC
def wp(hwnd, msg, wp, lp):
    if msg == 0x0021:  # WM_MOUSEACTIVATE: behave like custom-drawn apps (WeChat / Qt) — never steal focus on click
        return 3  # MA_NOACTIVATE
    if msg == win32con.WM_COMMAND and lp:  # from child button
        btn_id = wp & 0xFFFF
        if btn_id == 101:
            clicks["n"] += 1
            edit = u.GetDlgItem(hwnd, 102)
            u.SetWindowTextW(edit, f"clicked-{clicks['n']}")
            return 0
    return u.DefWindowProcW(hwnd, msg, wp, lp)

hinst = k32 = __import__("ctypes").windll.kernel32.GetModuleHandleW(None)
u.RegisterClassW.argtypes = [ctypes.c_void_p]
u.CreateWindowExW.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
u.CreateWindowExW.restype = wt.HWND
u.GetDlgItem.argtypes = [wt.HWND, ctypes.c_int]; u.GetDlgItem.restype = wt.HWND
u.SetWindowPos.argtypes = [wt.HWND, wt.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
u.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]

cls = "BGWinTestFixtureWnd"
u.RegisterClassW(ctypes.byref(WC(0, wp, 0, 0, hinst, None, u.LoadCursorW(None, 32512), wt.HBRUSH(6), None, cls)))
u.LoadCursorW.argtypes = [wt.HINSTANCE, ctypes.c_void_p]
hwnd = u.CreateWindowExW(0, cls, "bgwin-fixture", 0x00CF0000, -3000, -3000, 520, 300, None, None, hinst, None)
btn = u.CreateWindowExW(0, "Button", "ClickMe", 0x50010000, 20, 20, 160, 44, hwnd, wt.HMENU(101), hinst, None)
edit = u.CreateWindowExW(0, "Edit", "", 0x50010000 | 0x0002, 20, 90, 440, 32, hwnd, wt.HMENU(102), hinst, None)
# Put at bottom of Z-order, visible, NOT activated (keeps user focus untouched)
u.SetWindowPos(hwnd, 1, -3000, -3000, 520, 300, 0x0054)
with open(sys.argv[1], "w", encoding="utf-8") as f:
    f.write(str(hwnd))
msg = wt.MSG()
while u.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
    u.TranslateMessage(ctypes.byref(msg))
    u.DispatchMessageW(ctypes.byref(msg))
'''


@pytest.fixture(scope="module")
def fixture_window():
    tmp = tempfile.gettempdir()
    hwnd_file = os.path.join(tmp, "bgwin_fixture_hwnd.txt")
    script_file = os.path.join(tmp, "bgwin_fixture_target.py")
    if os.path.exists(hwnd_file):
        os.remove(hwnd_file)
    with open(script_file, "w", encoding="utf-8") as f:
        f.write(TARGET_SCRIPT)
    proc = subprocess.Popen(
        [sys.executable, script_file, hwnd_file],
        creationflags=0x08000000,  # CREATE_NO_WINDOW: never shows a console window on the user's desktop
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    hwnd = None
    try:
        import win32gui
        fg_original = win32gui.GetForegroundWindow()
        for _ in range(50):
            time.sleep(0.1)
            if os.path.exists(hwnd_file) and os.path.getsize(hwnd_file) > 0:
                with open(hwnd_file, encoding="utf-8") as f:
                    content = f.read().strip()
                if content.isdigit():
                    hwnd = int(content)
                    break
        assert hwnd is not None, "test target window did not start in time"
        # Restore original foreground window in case CreateWindowExW grabbed it during startup
        import ctypes
        user32 = ctypes.windll.user32
        user32.SwitchToThisWindow(ctypes.c_void_p(fg_original), True)
        time.sleep(0.2)
        yield hwnd
    finally:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        for p in (hwnd_file, script_file):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except Exception:
                pass

# ---------------------------------------------------------------------------
# Shared headless browser fixture (isolated temp profile, CREATE_NO_WINDOW, killed in finally)
# ---------------------------------------------------------------------------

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
        creationflags=0x08000000,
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
        # Also kill any child processes of that headless instance
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        shutil.rmtree(tmpdir, ignore_errors=True)
