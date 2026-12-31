# -*- coding: utf-8 -*-
"""Notepad recipes (Windows 10 classic Edit and Windows 11 WinUI RichEditD2DPT)."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

import win32gui

from ..core import post_key, read_uia_control_text, read_uia_control_text, uia_find, uia_window, user32


def _find_notepad_edit(hwnd: int):
    from ..core import uia_find
    # Prefer Win11 Notepad's RichEditD2DPT via native class condition (avoids accidentally targeting search box Edit),
    # then fall back to first Edit (classic Win10 Notepad).
    el = uia_find(hwnd, {"type": "Edit", "cls": "RichEditD2DPT"}) or uia_find(hwnd, {"type": "Edit"})
    if el is not None:
        return el
    raise RuntimeError("Notepad edit control not found (is hwnd a Notepad window?)")


def notepad_set_content(d, hwnd: int, text: str, append: bool = False, allow_foreground: Optional[bool] = None) -> Dict[str, Any]:
    """Replace (or append to) the text of an open Notepad window via UIA ValuePattern, in the background."""
    desired = (lambda: ((read_uia_control_text(_find_notepad_edit(hwnd)) or '') or "") + text)() if append else text

    def _ok(ctx):
        try:
            return (read_uia_control_text(_find_notepad_edit(hwnd)) or '') == desired
        except Exception:
            return False

    return d.run(
        hwnd, "set_text",
        target={"type": "Edit", "index": 0},
        value=desired,
        expect={"kind": "custom_callable", "fn": _ok},
        strategies=["uia_valuepattern"],
        settle=0.4,
        allow_foreground=allow_foreground,
        tag="notepad_set",
    )


def _send_chord(hwnd: int, mods, vk: int) -> None:
    sc = lambda k: (user32.MapVirtualKeyW(k, 0) & 0xFF)
    for m in mods:
        win32gui.PostMessage(hwnd, 0x0100, m, 1 | (sc(m) << 16))
        time.sleep(0.02)
    win32gui.PostMessage(hwnd, 0x0100, vk, 1 | (sc(vk) << 16))
    time.sleep(0.03)
    win32gui.PostMessage(hwnd, 0x0101, vk, (sc(vk) << 16) | 0xC0000001)
    for m in reversed(mods):
        win32gui.PostMessage(hwnd, 0x0101, m, (sc(m) << 16) | 0xC0000001)


def notepad_save_to(d, hwnd: int, path: str, overwrite: bool = True, allow_foreground: Optional[bool] = None) -> Dict[str, Any]:
    """Save an open Notepad window to an absolute `path` using the Save As dialog via background messages.

    Note: Some sandboxed UWP Notepad builds ignore Ctrl+Shift+S posted while unfocused; in that case
    this recipe reports ok=False clearly rather than falling back to physical input silently.
    """
    from ..core import list_windows

    path = os.path.abspath(path)
    if not overwrite and os.path.exists(path):
        # Refuse BEFORE touching UI so an existing file can never be overwritten or opened for Save As.
        return {
            "ok": False,
            "error": f"Target file already exists and overwrite=False: {path}. Nothing was saved or modified.",
            "path": path,
            "file_exists": True,
        }
    _send_chord(hwnd, [0x11, 0x10], ord("S"))  # Ctrl+Shift+S
    time.sleep(1.8)

    # Find the Save As dialog (Win32 common dialog #32770, or Win11 modern save dialog)
    dlg_hwnd = None
    for w in list_windows():
        if w["class"] == "#32770" and any(k in w["title"] for k in ("另存为", "Save As")):
            dlg_hwnd = w["hwnd"]
            break
    if dlg_hwnd is None:
        return {
            "ok": False,
            "error": "Save As dialog did not appear within 1.8s (this Notepad build may ignore background Ctrl+Shift+S). "
                     "You can set content with notepad_set_content and write the file via filesystem tools instead.",
            "path": path,
        }

    try:
        win = uia_window(dlg_hwnd)
        boxes = win.descendants(control_type="ComboBox")
        target_el = None
        for e in boxes:
            nm = e.element_info.name or ""
            if "文件" in nm or "File" in nm:
                target_el = e
                break
        if target_el is None:
            edits = win.descendants(control_type="Edit")
            target_el = edits[-1] if edits else (boxes[-1] if boxes else None)
        if target_el is None:
            raise RuntimeError("File name input not found in Save As dialog")
        target_el.iface_value.SetValue(path)
        time.sleep(0.25)
        post_key(dlg_hwnd, 0x0D, target="main_and_children")
        time.sleep(1.5)

        # Overwrite confirmation if present
        for w in list_windows():
            if w["class"] == "#32770" and any(k in w["title"] for k in ("确认另存为", "Confirm Save As")):
                if not overwrite:
                    # Cancel instead of overwriting
                    try:
                        b = uia_find(w["hwnd"], {"name": "否", "type": "Button"})
                        b.iface_invoke.Invoke()
                    except Exception:
                        post_key(w["hwnd"], 0x1B, target="main_and_children")  # Esc
                    time.sleep(0.6)
                    return {"ok": False, "error": f"Overwrite confirmation cancelled (overwrite=False): {path}", "path": path}
                try:
                    b = uia_find(w["hwnd"], {"name": "是", "type": "Button"})
                    b.iface_invoke.Invoke()
                except Exception:
                    post_key(w["hwnd"], 0x0D, target="main_and_children")
                time.sleep(0.8)

        ok = os.path.exists(path)
        return {"ok": ok, "saved_path": path, "exists_on_disk": ok}
    except Exception as e:
        return {"ok": False, "error": str(e), "path": path}
