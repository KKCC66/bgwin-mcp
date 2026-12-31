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


def is_sensitive_window(hwnd: int) -> bool:
    if os.environ.get("BGWIN_ALLOW_SENSITIVE_CAPTURE", "0").strip().lower() in ("1", "true", "yes"):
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


def process_name(pid: int) -> str:
    """Return executable basename (e.g. 'msedge.exe') for a PID, or '?' only if all Win32 queries fail.
    Uses PROCESS_QUERY_LIMITED_INFORMATION (0x1000) so protected/system processes can still be named,
    and always closes the process handle."""
    import win32api
    if not pid:
        return "?"
    # Primary: QueryFullProcessImageNameW (works with PROCESS_QUERY_LIMITED_INFORMATION, no module enum needed)
    h = None
    try:
        h = win32api.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        user32.QueryFullProcessImageNameW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_wchar_p, ctypes.POINTER(_wt.DWORD)]
        user32.QueryFullProcessImageNameW.restype = ctypes.c_int
        p = _query_full_image_name(h)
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
    # Fallback: win32process.GetModuleFileNameEx (NOT win32api — pywin32 exposes it in win32process)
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


import ctypes.wintypes as _wt


def _query_full_image_name(h):
    buf = ctypes.create_unicode_buffer(1024)
    size = _wt.DWORD(1024)
    ok = user32.QueryFullProcessImageNameW(int(h), 0, buf, ctypes.byref(size))
    return buf.value if ok else None


def list_windows(pid: Optional[int] = None, include_hidden: bool = False, limit: int = 100) -> List[Dict[str, Any]]:
    ensure_platform()
    res: List[Dict[str, Any]] = []

    def cb(h, _):
        if len(res) >= limit:
            return False
        if not include_hidden and not win32gui.IsWindowVisible(h):
            return
        _, p = win32process.GetWindowThreadProcessId(h)
        if pid is not None and p != pid:
            return
        t = win32gui.GetWindowText(h)
        if not t and not include_hidden:
            return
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


def uia_list_controls(hwnd: int, max_items: int = 300) -> List[Dict[str, Any]]:
    """Return a compact, LLM-friendly list of UIA controls with stable indices for this call."""
    if is_sensitive_window(hwnd):
        return [{"blocked": True, "reason": "Window title matches sensitive/credential filter (BGWIN)."}]
    out: List[Dict[str, Any]] = []
    try:
        win = uia_window(hwnd)
        for i, el in enumerate(win.descendants()):
            if len(out) >= max_items:
                break
            try:
                info = el.element_info
                nm = info.name or ""
                ct = info.control_type or ""
                aid = info.automation_id or ""
                if not nm and ct in ("Pane", "Custom", "Group"):
                    continue
                r = info.rectangle
                rect = [int(r.left), int(r.top), int(r.right), int(r.bottom)]
                val = None
                # Fail-CLOSED password check: if querying IsPassword fails on an editable control, treat as password.
                is_pwd = False
                try:
                    is_pwd = bool(info.element.CurrentIsPassword)
                except Exception:
                    is_pwd = (ct in ("Edit", "Document", "ComboBox"))
                if is_pwd:
                    nm = "<password field>" if not nm else nm
                if ct in ("Edit", "ComboBox", "Spinner", "Document"):
                    try:
                        val = None if is_pwd else el.get_value()
                    except Exception:
                        val = None
                out.append({
                    "index": i,
                    "type": ct,
                    "name": nm[:120],
                    "aid": aid,
                    "rect": rect,
                    "value": (val[:80] if isinstance(val, str) else val),
                })
            except Exception:
                continue
    except Exception as e:
        out.append({"error": str(e)})
    return out


def uia_find(hwnd: int, spec: Optional[Dict[str, Any]] = None, index: int = 0):
    spec = spec or {}
    win = uia_window(hwnd)
    t = spec.get("type")
    name = spec.get("name")
    aid = spec.get("aid", spec.get("auto_id"))
    idx = spec.get("index", index)
    kw = {}
    if t:
        kw["control_type"] = t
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
                      "uia_index": c["index"]})
        if len(marks) >= max_marks:
            break
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    img.save(out_path)
    return out_path, marks


# ---------------------------------------------------------------------------
# Expect verification
# ---------------------------------------------------------------------------

def _read_control_value(hwnd: int, target_spec: Optional[Dict[str, Any]]) -> Optional[str]:
    target_spec = target_spec or {}
    if target_spec.get("hwnd"):
        ch = int(target_spec["hwnd"])
        n = win32gui.SendMessage(ch, win32con.WM_GETTEXTLENGTH, 0, 0)
        buf = ctypes.create_string_buffer(max(4, (n + 1) * 4))
        user32.SendMessageW(ch, win32con.WM_GETTEXT, n + 1, ctypes.addressof(buf))
        return buf.raw.decode("utf-16-le", errors="ignore").split("\x00")[0]
    try:
        el = uia_find(hwnd, target_spec)
        # Never read value from a password field during verification
        try:
            if bool(el.element_info.element.CurrentIsPassword):
                return None
        except Exception:
            pass
        v = el.get_value()
        if v is not None:
            return v
        return el.element_info.name or ""
    except Exception as e:
        return None


def evaluate_expect(hwnd: int, expect: Optional[Dict[str, Any]]) -> Tuple[bool, str]:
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
            win = uia_window(hwnd)
            for ct in ("ListItem", "Text", "Button"):
                for it in win.descendants(control_type=ct)[:300]:
                    nm = it.element_info.name or ""
                    if needle in nm:
                        found_in_uia.append(nm[:80])
                        if len(found_in_uia) >= 3:
                            break
        except Exception:
            pass
        ok = found_in_title or bool(found_in_uia)
        return ok, f"title_match={found_in_title}, uia_matches={found_in_uia}"
    if kind == "custom_callable" and callable(expect.get("fn")):
        ok = bool(expect["fn"]({"hwnd": hwnd}))
        return ok, "custom callable evaluated"
    return False, f"unsupported expect kind {kind!r}"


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
            cid = win32gui.GetDlgCtrlID(chwnd)
            # BN_CLICKED (0) in HIWORD, control ID in LOWORD, lParam = child hwnd -> no SetFocus, no activation!
            win32gui.PostMessage(hwnd, win32con.WM_COMMAND, cid & 0xFFFF, chwnd)
            return f"WM_COMMAND(BN_CLICKED) to parent from child({chwnd})"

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

        items = [("uia_valuepattern", via_value_pattern), ("WM_SETTEXT", via_wm_settext), ("WM_CHAR", via_wm_char)]
        if spec.get("hwnd"):
            items = [items[1], items[0], items[2]]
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
            names = {0x0D: "enter", 0x1B: "esc", 0x09: "tab", 0x20: "space", 0x28: "down", 0x26: "up", 0x25: "left", 0x27: "right"}
            for _ in range(cnt):
                pyautogui.press(names.get(vk, vk))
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
        # Tri-state: per-call allow_foreground=False explicitly forbids physical input even if instance default is True;
        # allow_foreground=None falls back to instance default; allow_foreground=True opts in for this call.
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
            on_expect_failure: str = "poll", verify_timeout: float = 3.0) -> Dict[str, Any]:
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
        all_strats = builders[action](hwnd, p)
        if strategies:
            byname = {k: v for k, v in all_strats}
            all_strats = [(nm, byname[nm]) for nm in strategies if nm in byname]

        def _fg_now():
            return win32gui.GetForegroundWindow()

        def _result(ok, verified, strategy_used, attempts):
            fg1 = _fg_now()
            if self.evidence_dir == DEFAULT_EVIDENCE_DIR:
                prune_evidence_dir()
            return {
                "ok": bool(ok),
                "verified": bool(verified),
                "action": action,
                "strategy_used": strategy_used,
                "attempts": attempts,
                "fg_changed": bool(fg1 != fg0),
                "fg_after": win32gui.GetWindowText(fg1),
                "fg_after_hwnd": int(fg1),
                "elapsed_s": round(time.time() - t0, 2),
                "note": None if has_expect else "NOT VERIFIED — no 'expect' condition was provided: 'ok' only means the message was sent without error, NOT that it took effect.",
            }

        attempts = []
        side_effect_fired = False  # True once a strategy executed without raising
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
                time.sleep(0.3)
                if _fg_now() not in (fg0, hwnd):
                    pass  # track any focus change in final fg_changed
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
