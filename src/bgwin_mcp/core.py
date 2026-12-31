# -*- coding: utf-8 -*-
"""
bgwin_mcp.core — Background-first Windows GUI automation primitives.

Core principles:
  * Never move the physical mouse or steal the foreground window by default.
  * Capture windows even when covered/occluded via PrintWindow.
  * Act via UIA patterns and Win32 messages, with ordered strategy fallback.
  * Optional physical input ONLY when the caller explicitly opts in.
"""
from __future__ import annotations

import ctypes
import datetime
import hashlib
import os
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

if sys.platform == "win32":
    try:
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

import win32con
import win32gui
import win32process
import win32ui

user32 = ctypes.windll.user32
user32.PrintWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]

DEFAULT_EVIDENCE_DIR = os.environ.get(
    "BGWIN_EVIDENCE_DIR", os.path.join(tempfile.gettempdir(), "bgwin-mcp", "evidence")
)

# Window titles matching these substrings (case-insensitive) are blocked from capture/inspection
# by default to avoid leaking banking, password-manager, or system credential prompts to cloud LLMs.
# Override/extend via environment variable BGWIN_EXTRA_SENSITIVE_TITLES (semicolon-separated).
DEFAULT_SENSITIVE_PATTERNS = [
    "密码", "password", "passwd", "credential", "凭据",
    "keepass", "1password", "bitwarden", "lastpass", "dashlane",
    "网上银行", "网银", "u盾", "usbkey", "登录密码",
]

EXTRA_SENSITIVE = [s.strip().lower() for s in os.environ.get("BGWIN_EXTRA_SENSITIVE_TITLES", "").split(";") if s.strip()]


def is_sensitive_window(hwnd: int, ignore_override: bool = False) -> bool:
    if not ignore_override and os.environ.get("BGWIN_ALLOW_SENSITIVE_CAPTURE", "0").strip().lower() in ("1", "true", "yes"):
        return False
    try:
        if not win32gui.IsWindow(hwnd):
            return False
    except Exception:
        return False
    title = win32gui.GetWindowText(hwnd).lower()
    patterns = DEFAULT_SENSITIVE_PATTERNS + EXTRA_SENSITIVE
    return any(p.lower() in title for p in patterns)


def safe_evidence_path(out_path: Optional[str], prefix: str = "shot") -> str:
    """Resolve output paths safely: keep user-supplied save_path ONLY inside evidence dir or a dedicated
    user folder; never silently overwrite non-PNG arbitrary files."""
    import uuid
    root = os.path.abspath(DEFAULT_EVIDENCE_DIR)
    os.makedirs(root, exist_ok=True)
    if not out_path:
        return os.path.join(root, f"{prefix}_{uuid.uuid4().hex[:8]}.png")
    full = os.path.abspath(out_path)
    # Only allow paths inside the evidence dir (prevents AI from overwriting arbitrary files)
    if not full.lower().startswith(root.lower() + os.sep):
        raise PermissionError(
            f"save_path must be inside BGWIN_EVIDENCE_DIR ({root}) for safety; "
            f"omit save_path to auto-generate a filename."
        )
    if not full.lower().endswith(".png"):
        full += ".png"
    return full


def prune_evidence_dir(max_files: int = 100, max_age_seconds: int = 3600) -> None:
    """Keep evidence directory bounded: delete files older than 1 hour and cap count."""
    try:
        root = DEFAULT_EVIDENCE_DIR
        if not os.path.isdir(root):
            return
        now = time.time()
        items = []
        for f in os.listdir(root):
            p = os.path.join(root, f)
            if os.path.isfile(p):
                items.append((os.path.getmtime(p), p))
        for mt, p in items:
            if now - mt > max_age_seconds:
                try:
                    os.remove(p)
                except OSError:
                    pass
        remaining = sorted([(m, p) for m, p in items if os.path.exists(p)], key=lambda x: x[0])
        while len(remaining) > max_files:
            _, old_p = remaining.pop(0)
            try:
                os.remove(old_p)
            except OSError:
                pass
    except Exception:
        pass


def ensure_valid_window(hwnd: int) -> None:
    if not hwnd or not win32gui.IsWindow(hwnd):
        raise ValueError(f"Invalid or closed window handle (hwnd={hwnd}). Call list_windows to get fresh handles.")


kernel32 = ctypes.windll.kernel32
kernel32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.POINTER(ctypes.c_ulong)]
kernel32.QueryFullProcessImageNameW.restype = ctypes.c_int


def process_name(pid: int) -> str:
    """Return executable basename (e.g. 'msedge.exe') for a PID, or '?' only if all Win32 queries fail.
    Primary path: kernel32.QueryFullProcessImageNameW with PROCESS_QUERY_LIMITED_INFORMATION (0x1000),
    which works for most protected/elevated processes too; closes handle in finally."""
    import win32api
    if not pid:
        return "?"
    h = None
    try:
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        buf = ctypes.create_unicode_buffer(1024)
        size = ctypes.c_ulong(1024)
        ok = kernel32.QueryFullProcessImageNameW(int(h), 0, buf, ctypes.byref(size))
        if ok and buf.value:
            return os.path.basename(buf.value)
    except Exception:
        pass
    finally:
        if h is not None:
            try:
                win32api.CloseHandle(h)
            except Exception:
                pass
    # Fallback: win32process.GetModuleFileNameEx with PROCESS_QUERY_INFORMATION
    h = None
    try:
        h = win32api.OpenProcess(0x0400, False, pid)  # PROCESS_QUERY_INFORMATION
        p = win32process.GetModuleFileNameEx(h, 0)
        if p:
            return os.path.basename(p)
    except Exception:
        pass
    finally:
        if h is not None:
            try:
                win32api.CloseHandle(h)
            except Exception:
                pass
    return "?"


def _top_root(hwnd):
    if not hwnd:
        return 0
    try:
        r = user32.GetAncestor(ctypes.c_void_p(int(hwnd)), 2)  # GA_ROOT = 2
        return int(r) if r else int(hwnd)
    except Exception:
        return int(hwnd)


def list_windows(pid: Optional[int] = None, include_hidden: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    ensure_platform()
    if limit <= 0:
        return []
    res: List[Dict[str, Any]] = []

    def cb(h, _):
        # Never return False from pywin32 EnumWindows callback: pywin32 raises error(127) when cb returns False.
        # Always return True (or None) and simply skip adding once limit is reached.
        if len(res) >= limit:
            return True
        if not include_hidden and not win32gui.IsWindowVisible(h):
            return True
        _, p = win32process.GetWindowThreadProcessId(h)
        if pid is not None and p != pid:
            return True
        t = win32gui.GetWindowText(h)
        if not t and not include_hidden:
            return True
        ex = win32gui.GetWindowLong(h, win32con.GWL_EXSTYLE)
        res.append({
            "hwnd": h,
            "pid": p,
            "exe": process_name(p),
            "class": win32gui.GetClassName(h),
            "title": t,
            "rect": list(win32gui.GetWindowRect(h)),
            "visible": bool(win32gui.IsWindowVisible(h)),
            "minimized": bool(win32gui.IsIconic(h)),
            "topmost": bool(ex & win32con.WS_EX_TOPMOST),
        })
        return True

    win32gui.EnumWindows(cb, None)
    return res


def ensure_platform() -> None:
    if sys.platform != "win32":
        raise RuntimeError("bgwin-mcp only supports Windows.")


def child_handles(hwnd: int, include_invisible: bool = False) -> List[int]:
    out: List[int] = []

    def cb(c, a):
        if include_invisible or win32gui.IsWindowVisible(c):
            a.append(c)

    win32gui.EnumChildWindows(hwnd, cb, out)
    return out


def resolve_target(hwnd: int, spec: Any = "main"):
    if spec in ("main", None):
        return [hwnd]
    if spec == "child":
        ch = child_handles(hwnd)
        if not ch:
            return [hwnd]
        best, best_area = ch[0], -1
        for c in ch:
            try:
                r = win32gui.GetWindowRect(c)
                area = max(0, r[2] - r[0]) * max(0, r[3] - r[1])
                if area > best_area:
                    best, best_area = c, area
            except Exception:
                pass
        return [best]
    if spec == "main_and_children":
        return [hwnd] + child_handles(hwnd)
    if isinstance(spec, list):
        return [int(x) for x in spec]
    return [int(spec)]


BROWSER_WINDOW_CLASSES = ("Chrome_WidgetWin_1", "Chrome_WidgetWin_0", "MozillaWindowClass")
# Real browser executables (NOT Electron apps like Claude/DeepSeek Harness/Antigravity which share Chrome_WidgetWin_1!)
BROWSER_EXE_NAMES = {
    "msedge.exe", "chrome.exe", "chromium.exe", "firefox.exe", "brave.exe", "opera.exe",
    "vivaldi.exe", "360chrome.exe", "360se.exe", "qqbrowser.exe", "sogouexplorer.exe",
    "arc.exe", "zen.exe", "thorium.exe", "waterfox.exe", "librewolf.exe",
}


def is_browser_window(hwnd: int) -> bool:
    """Return True ONLY for real browser executables (by process image name), not Electron apps.
    Falls back to class name ONLY when exe name cannot be determined AND class is MozillaWindowClass."""
    try:
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        exe = process_name(pid).lower()
        if exe and exe != "?":
            return exe in BROWSER_EXE_NAMES
        return win32gui.GetClassName(hwnd) == "MozillaWindowClass"
    except Exception:
        return False

# Strategies that do not intentionally call UIA Invoke / BM_CLICK / SetFocus / physical input
STRICT_BACKGROUND_ALLOWED_STRATEGIES = {
    "parent_wm_command",
    "uia_valuepattern",
    "WM_SETTEXT",
    "postmessage_target",
    "postmessage_all_children",
    "WM_CHAR",
    "post_key_target",
    "post_key_both",
}


class CaptureError(RuntimeError):
    """Raised when PrintWindow cannot capture a window (e.g. minimized GPU/DirectX) and screen-grab fallback is disabled."""


def capture_window(hwnd: int, out_path: Optional[str] = None, _allow_sensitive: bool = False,
                   allow_screen_grab: Optional[bool] = None) -> "Image.Image":
    """Capture a window via PrintWindow (works when occluded by other windows).

    Never silently falls back to screen grab (which would photograph whatever window is on top and leak it).
    Pass allow_screen_grab=True (or set env BGWIN_ALLOW_SCREEN_GRAB=1) explicitly to permit screen-grab fallback;
    when used, callers MUST be warned via the image metadata / server warning message.
    """
    ensure_valid_window(hwnd)
    if not _allow_sensitive and is_sensitive_window(hwnd):
        raise PermissionError(
            f"Window {hwnd} title matches sensitive filter (password/banking/etc.). "
            "Refusing to capture. Set BGWIN_ALLOW_SENSITIVE_CAPTURE=1 only if you explicitly want to allow it."
        )
    if allow_screen_grab is None:
        allow_screen_grab = os.environ.get("BGWIN_ALLOW_SCREEN_GRAB", "0").strip().lower() in ("1", "true", "yes")

    from PIL import Image
    l, t, r, b = win32gui.GetWindowRect(hwnd)
    w, h = max(1, r - l), max(1, b - t)
    srcDC = win32gui.GetWindowDC(hwnd)
    mfc = win32ui.CreateDCFromHandle(srcDC)
    dc = mfc.CreateCompatibleDC()
    bmp = win32ui.CreateBitmap()
    bmp.CreateCompatibleBitmap(mfc, w, h)
    old = dc.SelectObject(bmp)
    ok = user32.PrintWindow(hwnd, dc.GetSafeHdc(), 2)  # PW_RENDERFULLCONTENT
    if not ok:
        ok = user32.PrintWindow(hwnd, dc.GetSafeHdc(), 0)
    img = None
    if ok:
        info = bmp.GetInfo()
        img = Image.frombuffer("RGB", (info["bmWidth"], info["bmHeight"]), bmp.GetBitmapBits(True), "raw", "BGRX", 0, 1).copy()
    dc.SelectObject(old)
    win32gui.DeleteObject(bmp.GetHandle())
    dc.DeleteDC()
    mfc.DeleteDC()
    win32gui.ReleaseDC(hwnd, srcDC)
    if img is None:
        if not allow_screen_grab:
            raise CaptureError(
                f"PrintWindow failed for hwnd={hwnd} (window may be minimized, elevated, or GPU-composited). "
                "Refusing to grab screen pixels (which could capture a different window covering it). "
                "Use inspect_controls (UIA) instead, or explicitly allow screen grab."
            )
        from PIL import ImageGrab
        # Clamp to valid screen bounds so off-screen test windows don't crash PIL crop
        img = ImageGrab.grab(all_screens=True)
        left_c, top_c = max(l, 0), max(t, 0)
        right_c, bottom_c = min(r, img.width), min(b, img.height)
        if right_c <= left_c or bottom_c <= top_c:
            raise CaptureError(f"Window {hwnd} rect { (l, t, r, b) } is completely outside the visible screen.")
        img = img.crop((left_c, top_c, right_c, bottom_c))
        img.info["source"] = "screen_grab_fallback_may_contain_other_windows"
    # Flag (not silently accept) blank/all-solid captures (e.g. Chromium GPU returns solid black via PrintWindow)
    try:
        from PIL import ImageStat
        st = ImageStat.Stat(img.convert("RGB"))
        is_blank = all(s < 0.5 for s in st.stddev)
        if is_blank:
            img.info["warning"] = "Captured image appears uniform/blank (PrintWindow often returns black for GPU-accelerated windows like Edge/Chrome). Prefer inspect_controls (UIA)."
    except Exception:
        pass
    if out_path:
        os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
        img.save(out_path)
    return img


def capture_px_to_client(hwnd: int, target: int, ix: float, iy: float) -> Tuple[int, int]:
    wl, wt = win32gui.GetWindowRect(hwnd)[:2]
    tl, tt = win32gui.ClientToScreen(target, (0, 0))
    return int(round(wl + ix - tl)), int(round(wt + iy - tt))


def post_click_client(hwnd: int, x: int, y: int, target: Any = "main", right: bool = False) -> List[int]:
    targets = resolve_target(hwnd, target)
    lp = (int(x) & 0xFFFF) | ((int(y) & 0xFFFF) << 16)
    for t in targets:
        win32gui.PostMessage(t, win32con.WM_MOUSEMOVE, 0, lp)
        time.sleep(0.06)
        dn, up, mk = (win32con.WM_RBUTTONDOWN, win32con.WM_RBUTTONUP, win32con.MK_RBUTTON) if right else (
            win32con.WM_LBUTTONDOWN, win32con.WM_LBUTTONUP, win32con.MK_LBUTTON)
        win32gui.PostMessage(t, dn, mk, lp)
        time.sleep(0.06)
        win32gui.PostMessage(t, up, 0, lp)
    return targets


def post_key(hwnd: int, vk: int, target: Any = "main", count: int = 1) -> None:
    targets = resolve_target(hwnd, target)
    sc = user32.MapVirtualKeyW(vk, 0) & 0xFF
    lp_down = 1 | (sc << 16)
    lp_up = 1 | (sc << 16) | 0xC0000000
    for _ in range(count):
        for t in targets:
            win32gui.PostMessage(t, win32con.WM_KEYDOWN, vk, lp_down)
        time.sleep(0.04)
        for t in targets:
            win32gui.PostMessage(t, win32con.WM_KEYUP, vk, lp_up)
        time.sleep(0.08)


def post_text(hwnd: int, text: str, target: Any = "main") -> None:
    targets = resolve_target(hwnd, target)
    for ch in text:
        for t in targets:
            win32gui.PostMessage(t, win32con.WM_CHAR, ord(ch), 0)
        time.sleep(0.01)


# ---------------------------------------------------------------------------
# UIA helpers
# ---------------------------------------------------------------------------

def uia_window(hwnd: int):
    ensure_valid_window(hwnd)
    from pywinauto import Application
    app = Application(backend="uia").connect(handle=hwnd)
    return app.window(handle=hwnd)


def _get_uia_iuia():
    from pywinauto.uia_defines import IUIA
    return IUIA()


def _control_type_num(type_name: str, uia) -> Optional[int]:
    return uia.known_control_types.get(type_name) or uia.known_control_types.get(type_name.lower()) if type_name in uia.known_control_types else next(
        (v for k, v in uia.known_control_types.items() if k.lower() == type_name.lower()), None
    )


def _uia_find_native(hwnd: int, spec: Optional[Dict[str, Any]] = None, index: int = 0, all_matches: bool = False):
    """Query UIA via native COM FindAll (property conditions) instead of building Python wrappers for every node
    in a huge UIA tree. Returns pywinauto UIAWrapper(s) or None/list. Falls back to python search on COM error."""
    from pywinauto.uia_element_info import UIAElementInfo
    from pywinauto.controls.uiawrapper import UIAWrapper

    spec = spec or {}
    win = uia_window(hwnd)
    root_el = win.element_info.element
    uia = _get_uia_iuia()
    dll = uia.UIA_dll

    def cond_for(s):
        conds = []
        t = s.get("type")
        if t:
            ct_num = _control_type_num(t, uia)
            if ct_num is not None:
                conds.append(uia.iuia.CreatePropertyCondition(dll.UIA_ControlTypePropertyId, ct_num))
        if s.get("cls"):
            conds.append(uia.iuia.CreatePropertyCondition(dll.UIA_ClassNamePropertyId, str(s["cls"])))
        aid = s.get("aid", s.get("auto_id"))
        if aid:
            conds.append(uia.iuia.CreatePropertyCondition(dll.UIA_AutomationIdPropertyId, str(aid)))
        name = s.get("name")
        if name is not None and not spec.get("_substring_only"):
            conds.append(uia.iuia.CreatePropertyCondition(dll.UIA_NamePropertyId, str(name)))
        if not conds:
            return None
        if len(conds) == 1:
            return conds[0]
        return uia.iuia.CreateAndCondition(conds[0], conds[1]) if len(conds) == 2 else uia.iuia.CreateAndConditionFromArray(conds)

    tree_scope_desc = dll.TreeScope_Descendants
    c = cond_for(spec)
    raw_items = []
    if c is not None:
        try:
            arr = root_el.FindAll(tree_scope_desc, c)
            raw_items = [arr.GetElement(i) for i in range(arr.Length)]
        except Exception:
            raw_items = []

    # Fallback to substring name match or broader search when exact condition found nothing
    if not raw_items and spec.get("name") is not None:
        s2 = dict(spec)
        s2.pop("name", None)
        c2 = cond_for(s2)
        try:
            arr = root_el.FindAll(tree_scope_desc, c2) if c2 is not None else root_el.FindAll(tree_scope_desc, uia.iuia.CreateTrueCondition())
            needle = str(spec["name"])
            for i in range(arr.Length):
                raw = arr.GetElement(i)
                try:
                    nm = raw.CurrentName
                except Exception:
                    nm = None
                if nm and needle in nm:
                    raw_items.append(raw)
        except Exception:
            pass
    elif not raw_items and (spec.get("aid") or spec.get("type")) and c is None:
        pass

    wrappers = [UIAWrapper(UIAElementInfo(raw)) for raw in raw_items]
    if all_matches:
        return wrappers
    idx = spec.get("index", index)
    if idx >= len(wrappers):
        return None
    return wrappers[idx]


def uia_list_controls(hwnd: int, max_items: int = 300, include_truncation_flag: bool = False) -> List[Dict[str, Any]]:
    """Return a compact list of UIA controls. Uses native UIA property filtering where possible so it doesn't
    build Python wrappers for thousands of layout panes in Chromium/IDE trees."""
    if is_sensitive_window(hwnd):
        blocked_list = [{"blocked": True, "reason": "Window title matches sensitive/credential filter (BGWIN)."}]
        return (blocked_list, False) if include_truncation_flag else blocked_list
    out: List[Dict[str, Any]] = []
    truncated = False
    try:
        win = uia_window(hwnd)
        uia = _get_uia_iuia()
        dll = uia.UIA_dll
        root_el = win.element_info.element
        # Only request meaningful leaf/element control types (skip pure layout Containers/Panes with no name via name check)
        arr = root_el.FindAll(dll.TreeScope_Descendants, uia.iuia.CreateTrueCondition())
        n_total = arr.Length
        raw_items = [arr.GetElement(i) for i in range(min(n_total, 5000))]
        processed = 0
        from pywinauto.uia_element_info import UIAElementInfo
        from pywinauto.controls.uiawrapper import UIAWrapper
        for raw in raw_items:
            processed += 1
            try:
                nm = raw.CurrentName or ""
                ct_num = raw.CurrentControlType
                ct = uia.known_control_type_ids.get(ct_num, str(ct_num))
                aid = raw.CurrentAutomationId or ""
                if not nm and ct in ("Pane", "Custom", "Group"):
                    continue
                # Only materialize a Python wrapper when we actually need get_value()
                r = raw.CurrentBoundingRectangle
                rect = [int(r.left), int(r.top), int(r.right), int(r.bottom)]
                val = None
                is_pwd = False
                try:
                    is_pwd = bool(raw.CurrentIsPassword)
                except Exception:
                    is_pwd = (ct in ("Edit", "Document", "ComboBox"))
                if is_pwd:
                    nm = "<password field>"
                if ct in ("Edit", "ComboBox", "Spinner", "Document"):
                    try:
                        if not is_pwd:
                            el = UIAWrapper(UIAElementInfo(raw))
                            val = read_uia_control_text(el)
                    except Exception:
                        val = None
                out.append({
                    "tree_order": processed - 1,
                    "type": ct,
                    "name": nm[:120],
                    "aid": aid,
                    "rect": rect,
                    "value": (val[:80] if isinstance(val, str) else val),
                })
                if len(out) >= max_items:
                    truncated = True  # reached max_items, there may be more matching items
                    break
            except Exception:
                continue
        # Also truncated if the underlying UIA tree had more descendants than our safety scan cap (5000)
        if n_total > len(raw_items):
            truncated = True
    except Exception as e:
        out.append({"error": str(e)})
    if include_truncation_flag:
        return out, truncated
    return out


def uia_find(hwnd: int, spec: Optional[Dict[str, Any]] = None, index: int = 0):
    res = _uia_find_native(hwnd, spec, index=index, all_matches=False)
    if res is not None:
        return res
    # Last resort fallback to pywinauto python traversal (handles odd COM edge cases)
    spec = spec or {}
    win = uia_window(hwnd)
    t = spec.get("type")
    name = spec.get("name")
    aid = spec.get("aid", spec.get("auto_id"))
    idx = spec.get("index", index)
    cls_filter = spec.get("class_name", spec.get("cls"))
    kw = {"control_type": t} if t else {}
    cands = []
    if aid:
        cands = [e for e in win.descendants(**kw) if e.element_info.automation_id == aid]
    if not cands and name is not None:
        allm = win.descendants(**kw)
        exact = [m for m in allm if m.element_info.name == name]
        part = [m for m in allm if m.element_info.name and name in m.element_info.name]
        cands = exact or part
    if not cands and name is None and not aid and t:
        cands = win.descendants(**kw)
    if cls_filter:
        cands = [e for e in cands if e.element_info.class_name == cls_filter]
    if idx >= len(cands):
        raise RuntimeError(f"No UIA control matched spec={spec} (index={idx}, matched={len(cands)})")
    return cands[idx]


def som_screenshot(hwnd: int, out_path: str, max_marks: int = 150, interactive_only: bool = True) -> Tuple[str, List[Dict[str, Any]]]:
    """Set-of-Marks annotated screenshot: draw numbered boxes on interactive UIA controls
    and return (image_path, legend). Great for vision-capable models to click by mark id."""
    from PIL import ImageDraw, ImageFont
    img = capture_window(hwnd)
    l0, t0 = win32gui.GetWindowRect(hwnd)[:2]
    draw = ImageDraw.Draw(img)
    try:
        font = ImageFont.truetype("arial.ttf", 15)
    except Exception:
        font = ImageFont.load_default()

    ctrls = uia_list_controls(hwnd, max_items=400)
    marks = []
    interactive_types = {"Button", "Edit", "ComboBox", "CheckBox", "RadioButton", "MenuItem",
                         "ListItem", "TabItem", "Hyperlink", "SplitButton"}
    for c in ctrls:
        if "rect" not in c:
            continue
        if interactive_only and c["type"] not in interactive_types:
            continue
        r = c["rect"]
        x1, y1, x2, y2 = r[0] - l0, r[1] - t0, r[2] - l0, r[3] - t0
        # skip invisible/offscreen boxes
        W, H = img.size
        if x2 <= 0 or y2 <= 0 or x1 >= W or y1 >= H or (x2 - x1) < 4 or (y2 - y1) < 4:
            continue
        mark_id = len(marks) + 1
        color = (220, 40, 40) if c["type"] == "Edit" else ((30, 120, 220) if "Button" in c["type"] else (30, 160, 70))
        draw.rectangle([x1, y1, min(x2, W - 1), min(y2, H - 1)], outline=color, width=2)
        label = str(mark_id)
        bx, by = max(0, x1), max(0, y1 - 19)
        draw.rectangle([bx, by, bx + 12 + 9 * len(label), by + 18], fill=color)
        draw.text((bx + 5, by + 1), label, fill=(255, 255, 255), font=font)
        marks.append({"mark": mark_id, "type": c["type"], "name": c["name"], "aid": c["aid"],
                      "img_rect": [int(x1), int(y1), int(x2), int(y2)],
                      "tree_order": c["tree_order"]})
        if len(marks) >= max_marks:
            break
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path)
    return out_path, marks


# ---------------------------------------------------------------------------
# Expect verification
# ---------------------------------------------------------------------------

def read_uia_control_text(el) -> Optional[str]:
    """Read text/value from a pywinauto UIAWrapper safely across pywinauto versions.

    pywinauto 0.6.9 UIAWrapper does NOT have get_value() on many controls (e.g. Win11 Notepad's
    Document control raises AttributeError). Try in order:
      1) ValuePattern.CurrentValue
      2) TextPattern.DocumentRange.GetText(-1) (covers Document / RichEditD2DPT / Notepad Win11)
      3) WM_GETTEXT via SendMessageW on control's native HWND
      4) element_info.name
    """
    # Check password field fail-closed: if IsPassword query itself fails, refuse to read text at all.
    try:
        if bool(el.element_info.element.CurrentIsPassword):
            return None
    except Exception:
        return None

    # 1) ValuePattern
    try:
        v = el.iface_value.CurrentValue
        if v is not None:
            return str(v)
    except Exception:
        pass

    # 2) TextPattern (Notepad Win11 Document / RichEditD2DPT)
    try:
        dr = el.iface_text.DocumentRange
        t = dr.GetText(-1)
        if t is not None:
            return str(t)
    except Exception:
        pass

    # 3) WM_GETTEXT on native handle
    ch = None
    try:
        ch = el.element_info.handle
    except Exception:
        ch = None
    if ch:
        try:
            n = int(user32.SendMessageW(ch, 0x000E, 0, 0))  # WM_GETTEXTLENGTH
            if n >= 0 and n < 10_000_000:
                buf = ctypes.create_unicode_buffer(n + 4)
                user32.SendMessageW(ch, 0x000D, n + 1, ctypes.addressof(buf))
                return buf.raw.decode("utf-16-le", errors="ignore").split("\x00")[0]
        except Exception:
            pass

    try:
        return el.element_info.name or ""
    except Exception:
        return None


def _read_control_value(hwnd: int, target_spec: Optional[Dict[str, Any]]) -> Optional[str]:
    # Block reading from sensitive-titled windows unless explicitly allowed by env
    if is_sensitive_window(hwnd):
        return None
    target_spec = target_spec or {}
    if target_spec.get("hwnd"):
        ch = int(target_spec["hwnd"])
        n = win32gui.SendMessage(ch, win32con.WM_GETTEXTLENGTH, 0, 0)
        buf = ctypes.create_string_buffer(max(4, (n + 1) * 4))
        user32.SendMessageW(ch, win32con.WM_GETTEXT, n + 1, ctypes.addressof(buf))
        return buf.raw.decode("utf-16-le", errors="ignore").split("\x00")[0]
    try:
        el = uia_find(hwnd, target_spec)
        return read_uia_control_text(el)
    except Exception:
        return None


def evaluate_expect(hwnd: int, expect: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
    # Sensitive windows (password/banking titles) never have values or text read via expect probes
    if is_sensitive_window(hwnd) and expect and expect.get("kind") not in (None, "none", "window_gone"):
        return False, f"Blocked: window {hwnd} matches sensitive filter; content inspection refused."
    if not expect or expect.get("kind") in (None, "none"):
        return True, "NOT VERIFIED (no expect condition provided)"
    kind = expect["kind"]
    if kind == "window_gone":
        exists = bool(win32gui.IsWindow(hwnd))
        return (not exists), f"window_exists={exists}"
    if kind == "title_contains":
        t = win32gui.GetWindowText(hwnd)
        ok = str(expect.get("value", "")) in t
        return ok, f"window_title={t!r}"
    if kind == "value_equals":
        val = _read_control_value(hwnd, expect.get("target"))
        ok = (val == expect.get("value"))
        return ok, f"actual_value={val!r}"
    if kind == "text_in_window":
        needle = str(expect.get("value", ""))
        t = win32gui.GetWindowText(hwnd)
        found_in_title = needle in t
        found_in_uia = []
        try:
            # Native FindAll scoped to Text/ListItem/Button instead of walking full tree in Python
            uia = _get_uia_iuia()
            dll = uia.UIA_dll
            root_el = uia_window(hwnd).element_info.element
            for ct_name in ("ListItem", "Text", "Button"):
                ct_num = _control_type_num(ct_name, uia)
                c = uia.iuia.CreatePropertyCondition(dll.UIA_ControlTypePropertyId, ct_num)
                arr = root_el.FindAll(dll.TreeScope_Descendants, c)
                for i in range(min(arr.Length, 300)):
                    try:
                        nm = arr.GetElement(i).CurrentName or ""
                    except Exception:
                        nm = ""
                    if needle in nm:
                        found_in_uia.append(nm[:80])
                        break
                if found_in_uia:
                    break
        except Exception:
            pass
        ok = found_in_title or bool(found_in_uia)
        return ok, f"title_match={found_in_title}, uia_matches={found_in_uia}"
    if kind == "custom_callable" and callable(expect.get("fn")):
        ok = bool(expect["fn"]({"hwnd": hwnd}))
        return ok, "custom callable evaluated"
    return False, f"unsupported expect kind {kind!r}"


# Complete VK -> pyautogui name mapping (letters, digits, F-keys, modifiers, navigation, etc.)
def vk_to_pyautogui_name(vk: int) -> Optional[str]:
    special = {
        0x08: "backspace", 0x09: "tab", 0x0D: "enter", 0x13: "pause", 0x14: "capslock",
        0x1B: "esc", 0x20: "space", 0x21: "pgup", 0x22: "pgdn", 0x23: "end", 0x24: "home",
        0x25: "left", 0x26: "up", 0x27: "right", 0x28: "down", 0x2D: "insert", 0x2E: "delete",
        0x5B: "win", 0x5C: "winright", 0x6A: "multiply", 0x6B: "add", 0x6C: "separator",
        0x6D: "subtract", 0x6E: "decimal", 0x6F: "divide",
        0x10: "shift", 0xA0: "shiftleft", 0xA1: "shiftright",
        0x11: "ctrl", 0xA2: "ctrlleft", 0xA3: "ctrlright",
        0x12: "alt", 0xA4: "altleft", 0xA5: "altright",
    }
    if vk in special:
        return special[vk]
    if 0x30 <= vk <= 0x39:  # '0'..'9'
        return chr(vk)
    if 0x41 <= vk <= 0x5A:  # 'A'..'Z'
        return chr(vk).lower()
    if 0x70 <= vk <= 0x87:  # F1..F24
        return f"f{vk - 0x70 + 1}"
    if 0x60 <= vk <= 0x69:  # numpad0..9 (pyautogui may not name these -> use digits as fallback? skip)
        return None
    return None


# ---------------------------------------------------------------------------
# Action router with strategy fallback
# ---------------------------------------------------------------------------

class BackgroundDesktop:
    """Core action router. allow_foreground defaults to False (never moves mouse or steals focus)."""

    def __init__(self, allow_foreground: bool = False, evidence_dir: Optional[str] = None, verbose: bool = False):
        self.allow_foreground = allow_foreground
        self.evidence_dir = evidence_dir or DEFAULT_EVIDENCE_DIR
        self.verbose = verbose
        self._recipes: Dict[str, Callable[..., Dict[str, Any]]] = {}
        self._load_recipes()

    def register_recipe(self, name: str, fn: Callable[..., Dict[str, Any]]) -> None:
        self._recipes[name] = fn

    def list_recipes(self) -> List[Dict[str, str]]:
        return [{"name": k, "doc": (v.__doc__ or "").strip().splitlines()[0] if v.__doc__ else ""} for k, v in self._recipes.items()]

    def recipe(self, name: str, hwnd: int, **kwargs) -> Dict[str, Any]:
        if name not in self._recipes:
            raise KeyError(f"Unknown recipe {name!r}. Available: {list(self._recipes)}")
        return self._recipes[name](self, hwnd, **kwargs)

    def _load_recipes(self) -> None:
        from .recipes import load_builtin_recipes
        for name, fn in load_builtin_recipes().items():
            self.register_recipe(name, fn)

    # --- strategy builders ---

    def _strategies_invoke(self, hwnd: int, p: dict):
        spec = p.get("target") or {}

        def via_uia_invoke():
            el = uia_find(hwnd, spec)
            el.iface_invoke.Invoke()
            return "uia_invoke"

        def via_own_hwnd():
            el = uia_find(hwnd, spec)
            chwnd = el.element_info.handle
            if not chwnd or chwnd == hwnd:
                raise RuntimeError("UIA element has no own child HWND handle (using UIA Invoke instead)")
            cls = win32gui.GetClassName(chwnd).lower()
            if cls != "button":
                raise RuntimeError(f"Control HWND class {cls!r} is not a standard Win32 button")
            win32gui.SendMessage(chwnd, win32con.BM_CLICK, 0, 0)
            return f"BM_CLICK_to_own_hwnd({chwnd})"

        def via_physical():
            self._assert_physical_allowed(p)
            el = uia_find(hwnd, spec)
            r = el.rectangle()
            self._physical_click_screen(hwnd, (r.left + r.right) // 2, (r.top + r.bottom) // 2)
            return "physical_click"

        def via_parent_wm_command():
            el = uia_find(hwnd, spec)
            chwnd = el.element_info.handle
            if not chwnd or chwnd == hwnd:
                raise RuntimeError("UIA element has no child HWND")
            # Send to DIRECT parent window (handles buttons nested inside GroupBox / TabControl / sub-dialogs)
            parent = win32gui.GetParent(chwnd) or hwnd
            cid = win32gui.GetDlgCtrlID(chwnd)
            # BN_CLICKED (0) in HIWORD, control ID in LOWORD, lParam = child hwnd -> no SetFocus, no activation!
            win32gui.PostMessage(parent, win32con.WM_COMMAND, cid & 0xFFFF, chwnd)
            return f"WM_COMMAND(BN_CLICKED) to direct parent {parent} from child({chwnd})"

        # 1. WM_COMMAND(BN_CLICKED) to parent: never focuses/activates standard Win32 dialog buttons.
        # 2. UIA Invoke: works for WPF/Qt/UWP custom controls (WeChat, Notepad WinUI, etc.).
        # 3. BM_CLICK to own HWND: legacy fallback (note: may activate window on classic Win32).
        return [
            ("parent_wm_command", via_parent_wm_command),
            ("uia_invoke", via_uia_invoke),
            ("own_hwnd_bmclick", via_own_hwnd),
            ("physical_click", via_physical),
        ]

    def _strategies_click(self, hwnd: int, p: dict):
        ix, iy = float(p["x"]), float(p["y"])
        target_win = p.get("target_window", "main")
        in_img = p.get("img", True)
        right = p.get("right", False)

        def via_target():
            targets = resolve_target(hwnd, target_win)
            t = targets[0]
            cx, cy = capture_px_to_client(hwnd, t, ix, iy) if in_img else (int(ix), int(iy))
            post_click_client(hwnd, cx, cy, target=t, right=right)
            return f"postmessage_to_hwnd({t}) at client ({cx},{cy})"

        def via_all_children():
            chs = child_handles(hwnd) or [hwnd]
            for c in chs:
                cx, cy = capture_px_to_client(hwnd, c, ix, iy) if in_img else (int(ix), int(iy))
                post_click_client(hwnd, cx, cy, target=c, right=right)
            return f"postmessage_to_all_children({len(chs)})"

        def via_physical():
            self._assert_physical_allowed(p)
            wl, wt = win32gui.GetWindowRect(hwnd)[:2]
            sx, sy = (wl + int(ix), wt + int(iy)) if in_img else win32gui.ClientToScreen(hwnd, (int(ix), int(iy)))
            self._physical_click_screen(hwnd, sx, sy, right=right)
            return "physical_click_coords"

        return [("postmessage_target", via_target), ("postmessage_all_children", via_all_children), ("physical_click", via_physical)]

    def _strategies_set_text(self, hwnd: int, p: dict):
        spec = p.get("target") or {"type": "Edit"}
        text = p["value"]

        def via_value_pattern():
            el = uia_find(hwnd, spec)
            el.iface_value.SetValue(text)
            return "uia_valuepattern.SetValue"

        def via_wm_settext():
            ch = int(spec["hwnd"]) if spec.get("hwnd") else uia_find(hwnd, spec).element_info.handle
            if not ch:
                raise RuntimeError("Control has no native HWND for WM_SETTEXT")
            user32.SendMessageW(ch, win32con.WM_SETTEXT, 0, ctypes.c_wchar_p(text))
            return f"WM_SETTEXT({ch})"

        def via_wm_char():
            t = resolve_target(hwnd, p.get("target_window", "child"))[0]
            self._post_combo_to(t, [0x11], ord("A"))  # Ctrl+A
            post_key(hwnd, 0x2E, target=t)  # VK_DELETE
            post_text(hwnd, text, target=t)
            return f"postmessage_WM_CHAR_to({t})"

        # Prefer WM_SETTEXT first for native-HWND controls (zero focus transfer even on WinUI Document/RichEdit
        # where ValuePattern moves keyboard focus to the internal RichEditD2DPT child handle!). Qt custom controls
        # (WeChat chat_input_field has hwnd=None) automatically use uia_valuepattern.
        items = [("WM_SETTEXT", via_wm_settext), ("uia_valuepattern", via_value_pattern), ("WM_CHAR", via_wm_char)]
        return items

    def _strategies_key(self, hwnd: int, p: dict):
        vk = p["vk"] if isinstance(p["vk"], int) else int(str(p["vk"]), 0)
        cnt = int(p.get("count", 1))

        def via_post_target():
            post_key(hwnd, vk, target=p.get("target_window", "main"), count=cnt)
            return f"post_key({p.get('target_window', 'main')}, {hex(vk)})"

        def via_post_all():
            post_key(hwnd, vk, target="main_and_children", count=cnt)
            return f"post_key(main_and_children, {hex(vk)})"

        def via_physical():
            self._assert_physical_allowed(p)
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.15)
            import pyautogui
            pyautogui.FAILSAFE = False
            key_name = vk_to_pyautogui_name(vk)
            if key_name is None:
                raise RuntimeError(f"No pyautogui key mapping for virtual key code {hex(vk)}")
            for _ in range(cnt):
                pyautogui.press(key_name)
            return "physical_key"

        return [("post_key_target", via_post_target), ("post_key_both", via_post_all), ("physical_key", via_physical)]

    def _post_combo_to(self, t: int, mods: List[int], vk: int):
        sc = lambda k: (user32.MapVirtualKeyW(k, 0) & 0xFF)
        for m in mods:
            win32gui.PostMessage(t, win32con.WM_KEYDOWN, m, 1 | (sc(m) << 16))
        win32gui.PostMessage(t, win32con.WM_KEYDOWN, vk, 1 | (sc(vk) << 16))
        time.sleep(0.03)
        win32gui.PostMessage(t, win32con.WM_KEYUP, vk, (sc(vk) << 16) | 0xC0000001)
        for m in reversed(mods):
            win32gui.PostMessage(t, win32con.WM_KEYUP, m, (sc(m) << 16) | 0xC0000001)

    def _assert_physical_allowed(self, p: dict) -> None:
        # Pure per-call decision (thread-safe, never mutates instance state):
        # None -> instance default; True -> allow; False -> explicitly forbid for this call.
        flag = p.get("allow_foreground")
        allowed = self.allow_foreground if flag is None else bool(flag)
        if not allowed:
            raise RuntimeError(
                "Physical mouse/foreground input is disabled (pass allow_foreground=True and enable it in server config to permit)."
            )

    def _physical_click_screen(self, hwnd: int, sx: int, sy: int, right: bool = False) -> None:
        win32gui.SetForegroundWindow(hwnd)
        time.sleep(0.15)
        import pyautogui
        pyautogui.FAILSAFE = False
        pyautogui.moveTo(sx, sy, duration=0.05)
        if right:
            pyautogui.rightClick()
        else:
            pyautogui.click()

    def run(self, hwnd: int, action: str, target: Optional[Dict[str, Any]] = None, value: Any = None,
            x: Optional[float] = None, y: Optional[float] = None, vk: Any = None, count: int = 1,
            target_window: str = "main", expect: Optional[Dict[str, Any]] = None,
            strategies: Optional[List[str]] = None, img: bool = True, right: bool = False,
            settle: float = 0.8, allow_foreground: Optional[bool] = None, tag: str = "",
            on_expect_failure: str = "poll", verify_timeout: float = 3.0,
            strict_background: Optional[bool] = None) -> Dict[str, Any]:
        """Execute an action with strategy fallback and post-action verification.

        Semantics of result fields:
          - `ok`: True iff the action produced its intended effect. If `expect` was supplied, `ok` == expect passed.
            If `expect` is omitted, `ok` only means a strategy ran without raising an exception (`verified` is False!).
          - `verified`: True ONLY when an explicit `expect` condition was evaluated and passed.
          - `fg_changed`: True if the foreground window changed at ANY point during this action (including recipes).

        Non-idempotent safety (`on_expect_failure`):
          - "poll" (default, safe): once a strategy executes without throwing, DO NOT re-fire click/key/message actions
            on expect failure — only poll/read the expect condition until `verify_timeout` (app UI may be async).
          - "retry_strategies": legacy behavior (try next strategy on expect failure). Only use for idempotent actions.
          - Strategies that raise an exception BEFORE executing are always skipped to the next strategy.
        """
        ensure_valid_window(hwnd)
        # Refuse actions on sensitive windows (password/banking titles) unless BGWIN_ALLOW_SENSITIVE_CAPTURE=1
        if is_sensitive_window(hwnd):
            return {
                "ok": False, "verified": False, "action": action, "strategy_used": None, "attempts": [],
                "blocked": True,
                "error": f"Target window {hwnd} title matches sensitive filter (password/credential/banking). Action refused.",
                "fg_changed": False,
            }
        if strict_background is None:
            strict_background = os.environ.get("BGWIN_STRICT_BACKGROUND", "1").strip().lower() not in ("0", "false", "no")

        try:
            win_cls = win32gui.GetClassName(hwnd)
        except Exception:
            win_cls = ""
        if strict_background and is_browser_window(hwnd):
            return {
                "ok": False, "verified": False, "action": action, "strategy_used": None, "attempts": [],
                "blocked": True, "strict_background_blocked": True, "window_class": win_cls,
                "error": (
                    f"Window {hwnd} is a browser ({win_cls}). Sending mouse/key/UIA-Invoke messages to Chromium activates it. "
                    "Use the CDP browser tools (browser_list_tabs, browser_act) instead — they operate inside the browser without focusing it."
                ),
                "fg_changed": False,
            }
        t0 = time.time()
        fg0 = win32gui.GetForegroundWindow()
        has_expect = bool(expect and expect.get("kind") not in (None, "none"))
        if on_expect_failure not in ("poll", "retry_strategies"):
            raise ValueError("on_expect_failure must be 'poll' or 'retry_strategies'")

        prune_evidence_dir() if self.evidence_dir == DEFAULT_EVIDENCE_DIR else None
        stamp = datetime.datetime.now().strftime("%H%M%S") + "_" + hashlib.md5(str(time.time()).encode()).hexdigest()[:5]
        label = f"{stamp}_{action}" + (f"_{tag}" if tag else "")
        before_png = None
        try:
            if not is_sensitive_window(hwnd):
                os.makedirs(self.evidence_dir, exist_ok=True)
                before_png = os.path.join(self.evidence_dir, label + "_before.png")
                capture_window(hwnd, before_png)
        except Exception:
            pass

        p = {"target": target, "value": value, "x": x, "y": y, "vk": vk, "count": count,
             "target_window": target_window, "img": img, "right": right, "allow_foreground": allow_foreground}
        builders = {
            "invoke": self._strategies_invoke,
            "click": self._strategies_click,
            "set_text": self._strategies_set_text,
            "key": self._strategies_key,
            "type_text": self._strategies_type_text,
        }
        if action not in builders:
            raise ValueError(f"Unsupported action {action!r}; choose from {list(builders)}")
        import threading
        fg_seen = {int(fg0): time.time() - t0}
        fg_roots_seen = {_top_root(fg0): time.time() - t0}
        stop_event = threading.Event()

        # Build strategy list BEFORE starting the sampler thread (so parameter errors like click without x/y
        # raise cleanly without ever spawning a background thread).
        all_strats = builders[action](hwnd, p)
        if strategies:
            byname = {k: v for k, v in all_strats}
            all_strats = [(nm, byname[nm]) for nm in strategies if nm in byname]
        if strict_background:
            all_strats = [(nm, fn) for nm, fn in all_strats if nm in STRICT_BACKGROUND_ALLOWED_STRATEGIES]

        def _sample_loop():
            while not stop_event.is_set():
                try:
                    cur = int(win32gui.GetForegroundWindow() or 0)
                    if cur and cur not in fg_seen:
                        fg_seen[cur] = round(time.time() - t0, 3)
                    root = _top_root(cur)
                    if root and root not in fg_roots_seen:
                        fg_roots_seen[root] = round(time.time() - t0, 3)
                except Exception:
                    pass
                stop_event.wait(0.04)

        sampler = threading.Thread(target=_sample_loop, daemon=True)
        sampler.start()

        def _fg_now():
            return win32gui.GetForegroundWindow()

        def _result(ok, verified, strategy_used, attempts):
            # Wait briefly (up to 0.6s) for transient child/helper HWNDs (which self-close and restore focus) to settle.
            # fg_changed must reflect the FINAL steady foreground state, not a 100ms internal WinUI child HWND.
            fg1 = _fg_now()
            settle_start = time.time()
            while fg1 != fg0 and time.time() - settle_start < 0.6:
                time.sleep(0.08)
                fg1 = _fg_now()
            try:
                fg1_int = int(fg1 or 0)
                if fg1_int and fg1_int not in fg_seen:
                    fg_seen[fg1_int] = round(time.time() - t0, 3)
                r1 = _top_root(fg1)
                if r1 and r1 not in fg_roots_seen:
                    fg_roots_seen[r1] = round(time.time() - t0, 3)
            except Exception:
                pass
            if self.evidence_dir == DEFAULT_EVIDENCE_DIR:
                prune_evidence_dir()
            root0 = _top_root(fg0)
            # Compare on TOP-LEVEL root windows (GA_ROOT): focus switching to a child HWND inside a minimized target
            # window (e.g. Win11 Notepad's internal RichEditD2DPT) does NOT pop the window to front.
            transient_roots = [h for h in fg_roots_seen if h != root0]
            raw_children_only = [h for h in fg_seen if h != int(fg0 or 0) and _top_root(h) == root0]
            return {
                "ok": bool(ok),
                "verified": bool(verified),
                "action": action,
                "strategy_used": strategy_used,
                "attempts": attempts,
                "fg_changed": bool(_top_root(fg1) != root0 or transient_roots),
                "fg_raw_handle_changed": bool(fg1 != fg0),
                "fg_after": _redact_fg_title(fg1),
                "fg_after_hwnd": int(fg1) if fg1 is not None else 0,
                "fg_after_top_root": _top_root(fg1),
                "strict_background": bool(strict_background),
                "strict_background_violation": bool(strict_background and (_top_root(fg1) != root0 or transient_roots)),
                "fg_windows_seen": [
                    {"hwnd": h, "top_root": _top_root(h), "title": _redact_fg_title(h), "offset_s": fg_seen[h]}
                    for h in sorted(fg_seen, key=lambda k: fg_seen[k])
                ],
                "note_fg": ("Only child-control handle of the same top-level window changed focus; top-level window stayed minimized/unraised." if (not transient_roots and raw_children_only) else None),
                "elapsed_s": round(time.time() - t0, 2),
                "note": None if has_expect else "NOT VERIFIED — no 'expect' condition was provided: 'ok' only means the message was sent without error, NOT that it took effect.",
            }

        def _redact_fg_title(h) -> str:
            try:
                if h and is_sensitive_window(int(h), ignore_override=True):
                    return "<sensitive window redacted>"
                if not h or not win32gui.IsWindow(h):
                    return "<closed>"
                return win32gui.GetWindowText(h)
            except Exception:
                return "<unknown>"

        try:
            return self._run_loop(hwnd, action, all_strats, expect, has_expect, settle, verify_timeout, on_expect_failure, label, before_png, _result)
        finally:
            stop_event.set()
            sampler.join(timeout=0.3)

    def _run_loop(self, hwnd, action, all_strats, expect, has_expect, settle, verify_timeout, on_expect_failure, label, before_png, _result):
        attempts = []
        for name, fn in all_strats:
            att: Dict[str, Any] = {"strategy": name}
            try:
                att["exec_detail"] = fn()
                side_effect_fired = True
            except Exception as e:
                # Strategy failed before (or while) attempting -> safe to try next strategy
                att["error"] = f"{type(e).__name__}: {e}"
                att["ok"] = False
                att["verified"] = False
                attempts.append(att)
                if self.verbose:
                    print(f"[bgwin] {action} via {name} failed (trying next): {e}")
                continue

            time.sleep(settle)
            try:
                if not is_sensitive_window(hwnd):
                    after_png = os.path.join(self.evidence_dir, label + f"_{name}_after.png")
                    capture_window(hwnd, after_png)
                    att["after_png"] = after_png
            except Exception:
                pass

            # Expect check: poll read-only if expect is asynchronous and hasn't settled yet
            if not has_expect:
                att["expect_ok"] = True
                att["expect_detail"] = "NOT VERIFIED (no expect condition provided)"
                att["ok"] = True
                att["verified"] = False
                attempts.append(att)
                return _result(True, False, name, attempts)

            ok, exp_detail = evaluate_expect(hwnd, expect)
            poll_deadline = time.time() + max(0.0, verify_timeout - settle)
            while not ok and on_expect_failure == "poll" and time.time() < poll_deadline:
                time.sleep(0.2)
                ok, exp_detail = evaluate_expect(hwnd, expect)

            att["expect_ok"] = ok
            att["expect_detail"] = exp_detail
            att["ok"] = ok
            att["verified"] = ok
            attempts.append(att)
            if self.verbose:
                print(f"[bgwin] {action} via {name}: expect_ok={ok} ({exp_detail})")
            if ok:
                return _result(True, True, name, attempts)
            if on_expect_failure == "poll":
                # NEVER re-trigger a non-idempotent side effect on expect failure — stop and report honestly.
                res = _result(False, False, name, attempts)
                res["side_effect_may_have_occurred"] = True
                res["note"] = ("Strategy executed but expect did not pass within verify_timeout. "
                               "To avoid duplicate side effects (e.g. double-send), strategies were NOT retried. "
                               "Inspect the window and retry manually if safe.")
                return res
            # else on_expect_failure == "retry_strategies": continue loop to next strategy

        return _result(False, False, None, attempts)

    def _strategies_type_text(self, hwnd: int, p: dict):
        text = p["value"]
        target_win = p.get("target_window", "main")

        def via_wm_char():
            post_text(hwnd, text, target=target_win)
            return f"WM_CHAR_to({target_win})"

        def via_physical():
            self._assert_physical_allowed(p)
            win32gui.SetForegroundWindow(hwnd)
            time.sleep(0.15)
            import pyautogui
            pyautogui.FAILSAFE = False
            pyautogui.write(text, interval=0.02)
            return "physical_type"

        return [("WM_CHAR", via_wm_char), ("physical_type", via_physical)]
