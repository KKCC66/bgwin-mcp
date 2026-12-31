# -*- coding: utf-8 -*-
"""WeChat (Weixin 4.x, Qt-based Windows client) recipes.

Verified behavior on WeChat 4.x:
  * Main window class is Qt51514QWindowIcon; UIA tree is available even when minimized.
  * Chat input is an Edit with automation_id == 'chat_input_field'; its `name` equals the open chat title.
  * Setting via UIA ValuePattern works in background; the '发送' (Send) button's UIA Invoke
    only activates the main window and often does NOT send. Sending Enter (VK_RETURN) via
    PostMessage to main + child hwnds DOES send reliably.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import win32con
import win32gui

from ..core import post_key


def _find_chat_input(hwnd: int):
    from ..core import uia_window
    win = uia_window(hwnd)
    edits = [e for e in win.descendants(control_type="Edit") if e.element_info.automation_id == "chat_input_field"]
    if not edits:
        raise RuntimeError("WeChat chat_input_field not found. Open a chat first (or check WeChat window class/version).")
    return edits[0]


def _has_message_in_list(hwnd: int, text: str) -> bool:
    from ..core import uia_window
    try:
        win = uia_window(hwnd)
        lsts = [l for l in win.descendants(control_type="List") if l.element_info.automation_id == "chat_message_list"]
        if not lsts:
            return False
        items = lsts[0].children(control_type="ListItem")
        return any(text in (it.element_info.name or "") for it in items[-6:])
    except Exception:
        return False


def _read_input(hwnd: int) -> Optional[str]:
    try:
        return _find_chat_input(hwnd).get_value()
    except Exception:
        return None


def wechat_find_window() -> List[Dict[str, Any]]:
    """wechat_find_window() -> list all visible WeChat (Weixin) main windows on this machine (title contains 微信/Weixin or class Qt51514QWindowIcon)."""
    from ..core import list_windows
    out = []
    for w in list_windows():
        if w["class"].startswith("Qt5") and w["title"] in ("微信", "Weixin"):
            out.append(w)
    return out


def _strip_group_count(title: str) -> str:
    """Strip trailing WeChat group member count like '(8)' or '（8）' while keeping the exact chat name."""
    import re
    t = (title or "").strip()
    t = re.sub(r"\s*[\(（]\d+[\)）]\s*$", "", t)
    return t.strip()


def _match_chat_name(actual: str, expected: str, allow_count_suffix: bool = True) -> bool:
    """Exact match by default; only ignores the trailing '(N)' group member count when allow_count_suffix=True."""
    a = actual or ""
    e = expected or ""
    if a == e:
        return True
    if allow_count_suffix and _strip_group_count(a) == e:
        return True
    return False


def wechat_send_current(d, hwnd: int, text: str, expected_chat: Optional[str] = None, allow_foreground: Optional[bool] = None) -> Dict[str, Any]:
    """Send text to the chat currently open in WeChat (Weixin 4.x), verifying chat name first.

    SAFETY:
      - `expected_chat` uses EXACT match by default ('张三' will NOT match '张三丰'). The trailing group
        member count (e.g. '(8)') on the window title is ignored when comparing.
      - Refuses before touching the input box on mismatch.
      - Does NOT call UIA set_focus() (which can activate the main window); instead posts VK_RETURN
        directly to WeChat's main and child hwnds, then verifies input cleared AND message appears in chat list.
      - Reports `fg_changed` across the ENTIRE recipe (not just individual steps).
    """
    fg_start = win32gui.GetForegroundWindow()
    ed0 = _find_chat_input(hwnd)
    chat_name = ed0.element_info.name or ""
    if expected_chat:
        if not _match_chat_name(chat_name, expected_chat):
            return {
                "ok": False,
                "verified": False,
                "stage": "precheck_chat",
                "error": f"Open chat is {chat_name!r}, which does not exactly match expected_chat={expected_chat!r} (ignoring trailing member count). Nothing was typed or sent.",
                "current_chat": chat_name,
            }

    r1 = d.run(
        hwnd, "set_text",
        target={"aid": "chat_input_field"},
        value=text,
        expect={"kind": "value_equals", "target": {"aid": "chat_input_field"}, "value": text},
        strategies=["uia_valuepattern"],
        settle=0.3,
        allow_foreground=allow_foreground,
        tag="wechat_fill",
    )
    if not r1["ok"]:
        return {"ok": False, "verified": False, "stage": "fill", "chat": chat_name, "detail": r1,
                "fg_changed": bool(win32gui.GetForegroundWindow() != fg_start)}

    # No set_focus() here — PostMessage keyboard events go to WeChat's Qt hwnds without activating the window.
    def _sent_ok(ctx):
        val = _read_input(hwnd)
        return (val in ("", None)) and _has_message_in_list(hwnd, text)

    r2 = d.run(
        hwnd, "key",
        vk=0x0D,
        target_window="main_and_children",
        expect={"kind": "custom_callable", "fn": _sent_ok},
        strategies=["post_key_both"],
        settle=1.4,
        verify_timeout=3.0,
        on_expect_failure="poll",  # never double-send Enter on timeout!
        tag="wechat_enter",
    )
    fg_end = win32gui.GetForegroundWindow()
    fg_any = bool(r1.get("fg_changed") or r2.get("fg_changed") or (fg_end != fg_start))
    return {
        "ok": bool(r2["ok"]),
        "verified": bool(r2.get("verified", r2["ok"])),
        "stage": "send",
        "chat": chat_name,
        "text": text,
        "fg_changed": fg_any,
        "detail": r2,
    }
