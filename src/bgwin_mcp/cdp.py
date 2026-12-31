# -*- coding: utf-8 -*-
"""
bgwin_mcp.cdp — True background browser control via Chrome DevTools Protocol (CDP).

Replaces Playwright-style extension bridges for browsers reachable via a CDP debugging port:
  * Input via CDP Input.dispatchMouseEvent / Input.dispatchKeyEvent / Input.insertText produces
    isTrusted=true input events inside the page — without moving the OS mouse, without SetFocus,
    and WITHOUT activating or bringing the browser window to the foreground.
  * Compact interactive element snapshot (with refs e1, e2, ...) stored in window.__bgwinRefs
    (an in-memory Map, so no DOM attributes are polluted).
  * File uploads via DOM.setFileInputFiles — NEVER opens a native OS file-picker dialog.
  * Select dropdowns, hover, keyboard keys, automatic element-wait polling, and same-origin iframe traversal.
  * NEVER calls Target.activateTarget or Page.bringToFront.
  * Suppresses JS alert/confirm/prompt dialogs during evaluations so native dialogs never block/pop.
"""
from __future__ import annotations

import ctypes
import itertools
import subprocess
import json
import os
import time
from typing import Any, Dict, List, Optional

import requests
import win32con
import win32gui
import win32process
from websockets.sync.client import connect

DEFAULT_CDP_URLS = os.environ.get("BGWIN_CDP_URLS", "http://127.0.0.1:9222,http://127.0.0.1:9223").split(",")


def normalize_cdp_url(url: str) -> str:
    u = (url or "").strip().rstrip("/")
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    return u


def discover_cdp_browsers(cdp_url: Optional[str] = None, timeout: float = 2.0) -> List[Dict[str, Any]]:
    """Find reachable CDP debugging endpoints via HTTP GET /json/version (read-only, never focuses windows)."""
    urls = [cdp_url] if cdp_url else DEFAULT_CDP_URLS
    found = []
    for raw in urls:
        base = normalize_cdp_url(raw)
        if not base:
            continue
        try:
            r = requests.get(base + "/json/version", timeout=timeout)
            if r.status_code == 200:
                info = r.json()
                found.append({
                    "cdp_url": base,
                    "browser": info.get("Browser", ""),
                    "webSocketDebuggerUrl": info.get("webSocketDebuggerUrl", ""),
                })
        except Exception:
            continue
    return found


def list_page_targets(cdp_url: Optional[str] = None) -> List[Dict[str, Any]]:
    """List open page tabs via HTTP GET /json/list (pure HTTP query — never focuses or switches any tab)."""
    browsers = discover_cdp_browsers(cdp_url)
    out: List[Dict[str, Any]] = []
    for b in browsers:
        try:
            r = requests.get(b["cdp_url"] + "/json/list", timeout=2.0)
            for t in r.json():
                if t.get("type") == "page":
                    out.append({
                        "target_id": t.get("id"),
                        "title": t.get("title", ""),
                        "url": t.get("url", ""),
                        "cdp_url": b["cdp_url"],
                        "browser": b["browser"],
                    })
        except Exception:
            continue
    return out


# ---------------------------------------------------------------------------
# Snapshot JS (collects interactive controls with temporary refs in window.__bgwinRefs)
# ---------------------------------------------------------------------------

_SNAPSHOT_JS = r"""
(function() {
  const prev = window.__bgwinRefs;
  const refs = new Map();
  window.__bgwinRefs = refs;
  // Keep old refs working if still attached? Start fresh numbering for unambiguous snapshots.
  const items = [];
  let counter = 0;
  const seen = new Set();

  function isVisible(el) {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || style.visibility === 'collapse' || parseFloat(style.opacity || '1') === 0) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    return true;
  }

  function labelFor(el) {
    const isPwd = (el.tagName && el.tagName.toLowerCase() === 'input' && (el.getAttribute('type') || '').toLowerCase() === 'password');
    let t = (el.getAttribute('aria-label') || el.getAttribute('title') || el.getAttribute('placeholder') || el.getAttribute('alt') || '').trim();
    if (t) return t;
    if (el.labels && el.labels.length) {
      t = Array.from(el.labels).map(l => (l.innerText || '').trim()).join(' ').trim();
      if (t) return t;
    }
    t = isPwd ? '<password field>' : (el.innerText || el.textContent || el.value || '').trim();
    return isPwd ? t : t.replace(/\s+/g, ' ').slice(0, 120);
  }

  function collectFromDoc(doc, framePrefix, win) {
    const sel = 'a, button, input, textarea, select, summary, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="checkbox"], [role="combobox"], [role="textbox"], [contenteditable="true"], [onclick], [data-action]';
    let list;
    try { list = doc.querySelectorAll(sel); } catch (e) { return; }
    for (const el of list) {
      if (seen.has(el)) continue;
      seen.add(el);
      // skip invisible unless it's a hidden file input (hidden file inputs can't be clicked normally anyway)
      if (!isVisible(el) && !(el.tagName.toLowerCase() === 'input' && el.type === 'file')) continue;
      // skip duplicate nested [onclick] when inner button already covered? keep simple: skip empty non-interactive spans with onclick inside buttons
      const tag = el.tagName.toLowerCase();
      if (!['a','button','input','textarea','select','summary'].includes(tag) && el.closest('a, button') && el !== el.closest('a, button')) continue;
      counter++;
      const ref = (framePrefix || '') + 'e' + counter;
      refs.set(ref, el);
      let r = el.getBoundingClientRect();
      // Map coordinates from sub-frame viewport into TOP-LEVEL window viewport coordinates so CDP Input clicks land right.
      if (win && win !== win.top) {
        try {
          let w = win;
          let xOff = 0, yOff = 0;
          while (w && w !== w.top && w.frameElement) {
            const fr = w.frameElement.getBoundingClientRect();
            xOff += fr.left + (w.getComputedStyle(w.frameElement).borderLeftWidth ? parseFloat(w.getComputedStyle(w.frameElement).borderLeftWidth) : 0);
            yOff += fr.top + (w.getComputedStyle(w.frameElement).borderTopWidth ? parseFloat(w.getComputedStyle(w.frameElement).borderTopWidth) : 0);
            w = w.parent;
          }
          r = { left: r.left + xOff, top: r.top + yOff, width: r.width, height: r.height };
        } catch (e) {}
      }
      let type = el.getAttribute('type') || '';
      const role = el.getAttribute('role') || tag;
      if (tag === 'input' && type.toLowerCase() === 'password') type = 'password';
      const item = {
        ref: ref,
        role: role,
        type: type || undefined,
        text: (type === 'password' ? '<password field>' : labelFor(el)),
        value: (tag === 'input' && el.type !== 'password') || tag === 'textarea' || tag === 'select' ? String(el.value || '').slice(0, 80) : undefined,
        placeholder: el.getAttribute('placeholder') || undefined,
        checked: (el.type === 'checkbox' || el.type === 'radio') ? !!el.checked : undefined,
        disabled: !!el.disabled || undefined,
        frame: framePrefix || undefined,
        rect: [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)],
      };
      // trim undefined keys for compact JSON
      for (const k of Object.keys(item)) if (item[k] === undefined) delete item[k];
      items.push(item);
    }
    // Same-origin iframes: include their interactive elements prefixed (e.g. f0-e1)
    try {
      const frames = doc.querySelectorAll('iframe');
      let fi = 0;
      for (const fr of frames) {
        try {
          if (fr.contentDocument) collectFromDoc(fr.contentDocument, (framePrefix || '') + 'f' + fi + '-', fr.contentWindow);
        } catch (e) {}
        fi++;
      }
    } catch (e) {}
  }

  collectFromDoc(document, '', window);
  return { url: location.href, title: document.title, count: items.length, items: items };
})()
"""


class CdpSession:
    """Short-lived CDP session attached (flatten mode) to one page target — attaching never focuses anything."""

    def __init__(self, target_id: Optional[str] = None, cdp_url: Optional[str] = None,
                 match_url: Optional[str] = None, match_title: Optional[str] = None, timeout: float = 15.0):
        browsers = discover_cdp_browsers(cdp_url)
        if not browsers:
            raise RuntimeError(
                f"No CDP debugging endpoint reachable (checked {cdp_url or DEFAULT_CDP_URLS}). "
                "Start Edge/Chrome with --remote-debugging-port=9222 (or use browser_launch_browser to start a background-controlled browser instance)."
            )
        chosen = None
        chosen_cdp = None
        chosen_browser = None
        if target_id:
            # Search ALL reachable endpoints for this target_id so multi-browser setups work without manual cdp_url
            for b in browsers:
                try:
                    pages = [t for t in requests.get(b["cdp_url"] + "/json/list", timeout=timeout).json() if t.get("type") == "page"]
                except Exception:
                    continue
                hit = next((t for t in pages if t.get("id") == target_id), None)
                if hit:
                    chosen, chosen_cdp, chosen_browser = hit, b["cdp_url"], b
                    break
            if not chosen:
                raise RuntimeError(f"target_id {target_id!r} not found on any reachable CDP endpoint ({[b['cdp_url'] for b in browsers]}). Call browser_list_tabs first.")
            self.cdp_url = chosen_cdp
            ws_browser_url = chosen_browser.get("webSocketDebuggerUrl") or requests.get(self.cdp_url + "/json/version", timeout=timeout).json()["webSocketDebuggerUrl"]
        else:
            self.cdp_url = browsers[0]["cdp_url"]
            ws_browser_url = browsers[0]["webSocketDebuggerUrl"]
            if not ws_browser_url:
                r = requests.get(self.cdp_url + "/json/version", timeout=timeout).json()
                ws_browser_url = r["webSocketDebuggerUrl"]
            if match_url or match_title:
                # Search all endpoints in order for match_url/match_title too
                for b in browsers:
                    try:
                        pages = [t for t in requests.get(b["cdp_url"] + "/json/list", timeout=timeout).json() if t.get("type") == "page"]
                    except Exception:
                        continue
                    for t in pages:
                        if (match_url and match_url.lower() in t.get("url", "").lower()) or (match_title and match_title.lower() in t.get("title", "").lower()):
                            chosen = t
                            self.cdp_url = b["cdp_url"]
                            ws_browser_url = b.get("webSocketDebuggerUrl") or ws_browser_url
                            break
                    if chosen:
                        break
                if not chosen:
                    raise RuntimeError(f"No tab matched url~{match_url!r} or title~{match_title!r} on any reachable CDP endpoint.")
            else:
                raise RuntimeError("Specify target_id, match_url, or match_title (call browser_list_tabs first).")

        self.target_id = chosen["id"]
        self.pending_dialogs: List[Dict[str, str]] = []
        self._ws = connect(ws_browser_url, max_size=None, open_timeout=timeout)
        self._ids = itertools.count(1)
        self._timeout = timeout
        self.session_id = self.call("Target.attachToTarget", {"targetId": self.target_id, "flatten": True}, attach=False)["sessionId"]
        self.call("Page.enable")
        self.call("Runtime.enable")
        # Prevent native OS file-picker dialogs from opening when a page clicks <input type=file>; callers use upload_files explicitly.
        try:
            self.call("Page.setInterceptFileChooserDialog", {"enabled": True})
        except Exception:
            pass
        self.call("DOM.enable")
        # Critical for background tabs: Chromium throttles/ignores Input.dispatchMouseEvent and key events
        # on tabs with visibilityState === 'hidden' unless renderer focus emulation is enabled.
        # Enabling focus emulation makes Input events trusted AND effective WITHOUT activating any OS window.
        try:
            self.call("Emulation.setFocusEmulationEnabled", {"enabled": True})
        except Exception:
            pass

    def __enter__(self) -> "CdpSession":
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def _handle_event(self, resp: Dict[str, Any]) -> None:
        method = resp.get("method", "")
        params = resp.get("params") or {}
        if method == "Page.javascriptDialogOpening":
            dtype = params.get("type", "alert")
            msg = params.get("message", "")[:200]
            self.pending_dialogs.append({"type": dtype, "message": msg})
            # Auto-dismiss (accept alerts, dismiss confirm/prompt with default false/cancel so pages don't think user clicked OK)
            accept = (dtype == "alert")
            try:
                self._raw_send("Page.handleJavaScriptDialog", {"accept": accept}, session_id=self.session_id)
            except Exception:
                pass

    def _pump_events(self, seconds: float = 0.05) -> None:
        """Read non-blocking/pending websocket messages for `seconds` to process JavaScript dialogs & events."""
        if seconds <= 0:
            return
        end = time.time() + seconds
        while time.time() < end:
            try:
                raw = self._ws.recv(timeout=max(0.01, end - time.time()))
                if raw is None:
                    break
                msg = json.loads(raw)
                if "method" in msg:
                    self._handle_event(msg)
                else:
                    # unsolicited response to our _raw_send handleJavaScriptDialog — ignore (already consumed id)
                    continue
            except Exception:
                break

    def _raw_send(self, method: str, params: Optional[Dict[str, Any]], session_id: Optional[str]) -> None:
        msg: Dict[str, Any] = {"id": next(self._ids), "method": method, "params": params or {}}
        if session_id:
            msg["sessionId"] = session_id
        self._ws.send(json.dumps(msg))

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, attach: bool = True, timeout: Optional[float] = None) -> Dict[str, Any]:
        msg_id = next(self._ids)
        msg: Dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if attach:
            msg["sessionId"] = self.session_id
        deadline = time.time() + (timeout or self._timeout)
        self._ws.send(json.dumps(msg))
        while time.time() < deadline:
            remaining = max(0.05, deadline - time.time())
            try:
                raw = self._ws.recv(timeout=remaining)
            except Exception as e:
                raise TimeoutError(f"CDP {method} timed out after {round(timeout or self._timeout, 2)}s: {e}")
            resp = json.loads(raw)
            if "method" in resp and resp.get("id") is None:
                # Async CDP event — handle it (auto-close dialogs!) and KEEP WAITING for our response
                self._handle_event(resp)
                continue
            if resp.get("id") == msg_id:
                if "error" in resp:
                    raise RuntimeError(f"CDP {method} error: {resp['error']}")
                return resp.get("result", {})
        raise TimeoutError(f"CDP {method} timed out after {timeout or self._timeout}s")

    # --- basics ---

    def navigate(self, url: str, wait_until: str = "interactive", timeout_s: float = 15.0) -> Dict[str, Any]:
        self.call("Page.navigate", {"url": url}, timeout=timeout_s)
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            try:
                st = self.evaluate("document.readyState")
                if st == "complete" or (wait_until == "interactive" and st in ("interactive", "complete")):
                    break
            except Exception:
                pass
            time.sleep(0.15)
        info = self.get_info()
        info["ok"] = True
        return info

    def get_info(self) -> Dict[str, Any]:
        return self.evaluate("({url: location.href, title: document.title, readyState: document.readyState})")

    def evaluate(self, expression: str, await_promise: bool = True) -> Any:
        """Evaluate a JS expression OR statement block (with return ...). Suppresses alert/confirm/prompt popups."""
        def _wrap(inner: str) -> str:
            return (
                "(() => {"
                " const _a = window.alert, _c = window.confirm, _p = window.prompt;"
                " window.alert = function(){}; window.confirm = function(){ return true; }; window.prompt = function(){ return null; };"
                " try { " + inner + " }"
                " finally { window.alert = _a; window.confirm = _c; window.prompt = _p; }"
                "})()"
            )
        # 1) Try pure expression form: return (<expr>)
        res = self.call("Runtime.evaluate", {
            "expression": _wrap(f"return ({expression});"),
            "returnByValue": True, "awaitPromise": await_promise,
        })
        exc0 = res.get("exceptionDetails")
        is_syntax0 = bool(exc0 and (exc0.get("exception", {}).get("className") == "SyntaxError" or "SyntaxError" in str(exc0.get("text", ""))))
        if not exc0:
            return res.get("result", {}).get("value")
        if not is_syntax0:
            # Runtime error inside a valid expression -> do not retry as statements
            exc = exc0
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise RuntimeError(f"JS exception: {desc}")

        # 2) SyntaxError in expression mode -> caller passed statements; wrap as statements directly
        res = self.call("Runtime.evaluate", {
            "expression": _wrap(expression),
            "returnByValue": True, "awaitPromise": await_promise,
        })
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise RuntimeError(f"JS exception: {desc}")
        return res.get("result", {}).get("value")

    def snapshot(self, max_items: int = 300, text_chars: int = 1500) -> Dict[str, Any]:
        """Generate compact numbered snapshot of interactive elements (+ brief heading text context).
        Stores element refs in window.__bgwinRefs so subsequent ref='e5' actions resolve instantly."""
        data = self.evaluate(_SNAPSHOT_JS) or {"url": "", "title": "", "items": [], "count": 0}
        items = data.get("items", [])[:max_items]
        try:
            page_text = self.evaluate(
                "(() => { const t = (document.body && document.body.innerText) || ''; return t.replace(/\\n{3,}/g, '\\n\\n').slice(0, " + str(int(text_chars)) + "); })()"
            ) or ""
        except Exception:
            page_text = ""
        return {
            "url": data.get("url"),
            "title": data.get("title"),
            "element_count": data.get("count", 0),
            "returned": len(items),
            "truncated": data.get("count", 0) > len(items),
            "elements": items,
            "page_text_excerpt": page_text,
        }

    # --- element location with automatic wait ---

    def _locator_js(self, ref: Optional[str] = None, selector: Optional[str] = None, text_contains: Optional[str] = None, role: Optional[str] = None, index: int = 0) -> str:
        """Build a JS expression that returns a target Element or null (searches main doc + same-origin iframes if ref starts with fN-)."""
        if ref:
            # ref stored in window.__bgwinRefs on the main document (values may belong to child docs too)
            r_expr = f"(window.__bgwinRefs && window.__bgwinRefs.get({json.dumps(ref)}))"
            return f"(function(){{ let el = {r_expr}; if (el && el.isConnected) return el; return null; }})()"
        idx = int(index)
        cond = "true"
        if selector and text_contains:
            return f"(function(){{ const l = Array.from(document.querySelectorAll({json.dumps(selector)})).filter(e => ((e.innerText||e.value||e.getAttribute('aria-label')||'').includes({json.dumps(text_contains)}))); return l[{idx}] || null; }})()"
        if selector:
            return f"(function(){{ const l = document.querySelectorAll({json.dumps(selector)}); return l[{idx}] || null; }})()"
        if text_contains:
            return (
                f"(function(){{ const l = Array.from(document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button], summary'))"
                f".filter(e => ((e.innerText || e.value || e.getAttribute('aria-label') || '').includes({json.dumps(text_contains)}))); return l[{idx}] || null; }})()"
            )
        raise RuntimeError("Specify ref (e.g. 'e3' from browser_snapshot), selector (CSS), or text_contains.")

    def _get_element_box(self, locator_js: str, wait_timeout: float = 5.0) -> Dict[str, Any]:
        """Wait until element exists and is attached, then return center coords (in CSS viewport pixels), size, visibility, tag."""
        deadline = time.time() + max(0.0, wait_timeout)
        last_err = "element not found"
        while True:
            try:
                info = self.evaluate(
                    "(() => { const el = (" + locator_js + ");"
                    "if (!el) return null;"
                    "try { el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'}); } catch(e) {}"
                    "const r0 = el.getBoundingClientRect();"
                    "let r = {left: r0.left, top: r0.top, width: r0.width, height: r0.height};"
                    "try {"
                    "  const elWin = el.ownerDocument.defaultView;"
                    "  if (elWin && elWin !== elWin.top) {"
                    "    let w = elWin, xOff = 0, yOff = 0;"
                    "    while (w && w !== w.top && w.frameElement) {"
                    "      const fr = w.frameElement.getBoundingClientRect();"
                    "      const stf = w.getComputedStyle(w.frameElement);"
                    "      xOff += fr.left + (parseFloat(stf.borderLeftWidth) || 0);"
                    "      yOff += fr.top + (parseFloat(stf.borderTopWidth) || 0);"
                    "      w = w.parent;"
                    "    }"
                    "    r.left += xOff; r.top += yOff;"
                    "  }"
                    "} catch(e) {}"
                    "const st = window.getComputedStyle(el);"
                    "const vis = st.display !== 'none' && st.visibility !== 'hidden' && r.width > 0 && r.height > 0;"
                    "const isPwd = (el.type || '').toLowerCase() === 'password';"
                    "return {x: r.left + r.width/2, y: r.top + r.height/2, w: r.width, h: r.height, visible: vis,"
                    "       tag: el.tagName.toLowerCase(), type: el.type || '', disabled: !!el.disabled || !!el.getAttribute('aria-disabled') && el.getAttribute('aria-disabled')==='true', readOnly: !!el.readOnly, isPassword: isPwd,"
                    "       text: isPwd ? '<password field>' : String(el.innerText || el.value || '').slice(0, 60)};"
                    "})()"
                )
                if info:
                    return info
            except Exception as e:
                last_err = str(e)
            if time.time() >= deadline:
                break
            time.sleep(0.2)
        raise RuntimeError(f"Element not found within {wait_timeout}s ({locator_js[:80]}): {last_err}")

    # --- Trusted input via CDP Input domain (isTrusted=true, NO OS window activation) ---

    def _mouse_click_xy(self, x: float, y: float, button: str = "left", clicks: int = 1) -> None:
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y, "button": "none"})
        for i in range(max(1, clicks)):
            self.call("Input.dispatchMouseEvent", {
                "type": "mousePressed", "x": x, "y": y, "button": button, "clickCount": i + 1,
            })
            self.call("Input.dispatchMouseEvent", {
                "type": "mouseReleased", "x": x, "y": y, "button": button, "clickCount": i + 1,
            })

    def click(self, ref: Optional[str] = None, selector: Optional[str] = None, text_contains: Optional[str] = None,
              index: int = 0, button: str = "left", double: bool = False, trusted: bool = True, wait_timeout: float = 5.0) -> Dict[str, Any]:
        loc = self._locator_js(ref, selector, text_contains, index=index)
        box = self._get_element_box(loc, wait_timeout=wait_timeout)
        if box.get("disabled"):
            return {"ok": False, "verified": False, "error": f"Element is disabled (cannot click): {box['text']!r}"}
        if not box["visible"]:
            if trusted:
                return {"ok": False, "verified": False, "error": f"Element is not visible and trusted=True (refusing to use DOM el.click()); use trusted=False for JS click fallback. Target: {box['text']!r}"}
            self.evaluate(f"(() => {{ const el = ({loc}); if (el) el.click(); return true; }})()")
            time.sleep(0.25)
            return {"ok": True, "verified": False, "method": "dom_click_untrusted_hidden", "element": box["text"]}

        # Hit-target check: verify what element actually receives the click at (x,y) is the target (or its descendant) -> catches occluded/covered buttons
        cx, cy = round(box["x"], 1), round(box["y"], 1)
        hit_ok = self.evaluate(
            f"(() => {{ const target = ({loc}); if (!target) return false;"
            f"const hit = document.elementFromPoint({cx}, {cy});"
            f"if (!hit) return false;"
            f"if (hit === target || target.contains(hit) || hit.contains(target)) return true;"
            f"try {{ const fe = target.ownerDocument.defaultView.frameElement; if (fe && (hit === fe || fe.contains(hit))) return true; }} catch(e) {{}}"
            f"return false; }})()"
        )
        if trusted and not hit_ok:
            return {"ok": False, "verified": False, "error": f"Click point ({cx},{cy}) is covered by another element (occluded/sticky overlay). Refusing blind click to avoid wrong target. Target: {box['text']!r}"}

        before_sig = self.evaluate("({href: location.href, bodyLen: (document.body && document.body.innerText || '').length})")
        if trusted:
            self._mouse_click_xy(cx, cy, button=button, clicks=(2 if double else 1))
            method = "cdp_input_trusted_click"
        else:
            self.evaluate(f"(() => {{ const el = ({loc}); if (el) el.click(); return true; }})()")
            method = "dom_click_untrusted"
        self._pump_events(0.35)
        # Verify action had some observable effect (checkbox state, element state, URL change, or DOM mutation) unless it's an unknown custom div
        after = self.evaluate(f"(() => {{ const el = ({loc}); return {{url: location.href, checked: (el && typeof el.checked !== 'undefined') ? el.checked : null, expanded: el ? el.getAttribute('aria-expanded') : null}}; }})()") or {}
        changed = (after.get("url") != before_sig.get("href")) or (before_sig.get("bodyLen") != (self.evaluate("(document.body && document.body.innerText || '').length") or 0))
        return {"ok": True, "verified": bool(changed), "method": method, "element": box["text"], "coords": [cx, cy]}

    def fill(self, value: str, ref: Optional[str] = None, selector: Optional[str] = None, text_contains: Optional[str] = None,
             index: int = 0, trusted: bool = True, wait_timeout: float = 5.0) -> Dict[str, Any]:
        """Fill input/textarea/contenteditable. With trusted=True (default): trusted mouse click focuses the element
        in-page (NO OS window activation), then Input.insertText / Input.dispatchKeyEvent inserts text with isTrusted=true."""
        loc = self._locator_js(ref, selector, text_contains, index=index)
        box = self._get_element_box(loc, wait_timeout=wait_timeout)

        if box.get("readOnly") or box.get("disabled"):
            return {"ok": False, "verified": False, "error": f"Target field is readOnly/disabled (cannot fill): {box['text']!r}"}
        if trusted and not box["visible"]:
            return {"ok": False, "verified": False, "error": "Target field is not visible for trusted fill; use trusted=False (JS native setter) if intentional."}
        if trusted and box["visible"]:
            # 1) Click into element via trusted CDP mouse events (sets DOM focus inside page, never activates window)
            self._mouse_click_xy(box["x"], box["y"])
            # 2) Select all existing text in this element only (Ctrl+A via Input domain with modifiers=2 for Control)
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "Control", "code": "ControlLeft", "windowsVirtualKeyCode": 17, "modifiers": 2})
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "a", "code": "KeyA", "windowsVirtualKeyCode": 65, "modifiers": 2})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": "Control", "code": "ControlLeft", "windowsVirtualKeyCode": 17, "modifiers": 0})
            # 3) Insert text via Input.insertText (fires trusted input event, React-compatible)
            self.call("Input.insertText", {"text": str(value)})
            time.sleep(0.15)
            # 4) Ensure change/blur event if React listens on change
            self.evaluate(
                "(() => { const el = (" + loc + "); if (el) { el.dispatchEvent(new Event('change', {bubbles:true})); } return el ? (el.value !== undefined ? el.value : el.textContent) : null; })()"
            )
            cur_val = self.evaluate(f"(() => {{ const el = ({loc}); return el ? (el.value !== undefined ? el.value : el.textContent) : null; }})()")
            ok_val = (cur_val == str(value))
            return {"ok": ok_val, "verified": ok_val, "method": "cdp_trusted_insertText", "value": cur_val, "expected_value": str(value),
                    **({} if ok_val else {"error": f"Field value after fill is {cur_val!r}, expected {str(value)!r} (fill did not take effect)"})}

        # Native setter fallback (React-safe without focusing)
        expr = (
            "(() => { const el = (" + loc + ");"
            "if (!el) return {ok: false, error: 'input element not found'};"
            "const tag = el.tagName.toLowerCase();"
            "if (el.isContentEditable) { el.textContent = " + json.dumps(value) + "; }"
            "else {"
            "  const proto = tag === 'textarea' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;"
            "  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;"
            "  setter.call(el, " + json.dumps(value) + ");"
            "}"
            "el.dispatchEvent(new Event('input', {bubbles: true}));"
            "el.dispatchEvent(new Event('change', {bubbles: true}));"
            "return {ok: true, method: 'native_setter_events', value: (el.value !== undefined ? el.value : el.textContent)};"
            "})()"
        )
        res = self.evaluate(expr) or {}
        time.sleep(0.2)
        ok_val = bool(res.get("ok")) and (res.get("value") == str(value))
        res["ok"] = ok_val
        res["verified"] = ok_val
        if not ok_val:
            res["error"] = f"Field value after fill is {res.get('value')!r}, expected {str(value)!r}"
        return res

    def press_key(self, key: str, ref: Optional[str] = None, selector: Optional[str] = None,
                  modifiers: int = 0, text: Optional[str] = None) -> Dict[str, Any]:
        """Press a key (Enter, Tab, Escape, Backspace, ArrowDown, 'a', etc.) via CDP Input.dispatchKeyEvent (trusted events).
        modifiers bitmask (CDP): Alt=1, Ctrl=2, Meta/Win=4, Shift=8."""
        if ref or selector:
            loc = self._locator_js(ref=ref, selector=selector)
            box = self._get_element_box(loc, wait_timeout=3.0)
            if box["visible"]:
                self._mouse_click_xy(box["x"], box["y"])

        key_map = {
            "Enter": ("Enter", "Enter", 13, "\r"), "Escape": ("Escape", "Escape", 27, None),
            "Tab": ("Tab", "Tab", 9, None), "Backspace": ("Backspace", "Backspace", 8, None),
            "Delete": ("Delete", "Delete", 46, None), "ArrowDown": ("ArrowDown", "ArrowDown", 40, None),
            "ArrowUp": ("ArrowUp", "ArrowUp", 38, None), "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37, None),
            "ArrowRight": ("ArrowRight", "ArrowRight", 39, None), "Home": ("Home", "Home", 36, None),
            "End": ("End", "End", 35, None), "PageDown": ("PageDown", "PageDown", 34, None), "PageUp": ("PageUp", "PageUp", 33, None),
            " ": (" ", "Space", 32, " "), "Space": (" ", "Space", 32, " "),
        }
        if key in key_map:
            k, code, vk, txt = key_map[key]
            params: Dict[str, Any] = {"type": "keyDown", "key": k, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers}
            if txt and modifiers in (0, 8):
                params["text"] = txt
            self.call("Input.dispatchKeyEvent", params)
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": k, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers})
        else:
            # Single printable character or chord letter (e.g. 'a' with Ctrl)
            ch = key[0]
            vk = ord(ch.upper())
            code = ("Key" + ch.upper()) if ch.isalpha() else ("Digit" + ch if ch.isdigit() else "")
            down: Dict[str, Any] = {"type": "keyDown", "key": ch, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers}
            if not (modifiers & 2):
                down["text"] = text if text is not None else ch
            self.call("Input.dispatchKeyEvent", down)
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": ch, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk, "modifiers": modifiers})
        self._pump_events(0.25)
        return {"ok": True, "method": "cdp_dispatchKeyEvent", "key": key, "modifiers": modifiers}

    def press_enter(self, ref: Optional[str] = None, selector: Optional[str] = None, text_contains: Optional[str] = None) -> Dict[str, Any]:
        # Prefer trusted key press (with optional target element click first if ref/selector given)
        if ref or selector:
            return self.press_key("Enter", ref=ref, selector=selector)
        if text_contains:
            # Focus element in page without OS focus then dispatch keyboard event via CDP
            loc = self._locator_js(text_contains=text_contains)
            self.evaluate(f"(() => {{ const el = ({loc}); if (el) el.click(); return !!el; }})()")
            time.sleep(0.2)
        return self.press_key("Enter")

    def select_option(self, value: Optional[str] = None, label: Optional[str] = None, index: Optional[int] = None,
                      ref: Optional[str] = None, selector: Optional[str] = None) -> Dict[str, Any]:
        """Select <select> option via CDP Input.dispatchKeyEvent (trusted input & change events, isTrusted=true),
        without clicking open a native dropdown popup window."""
        loc = self._locator_js(ref=ref, selector=selector)
        self._get_element_box(loc, wait_timeout=5.0)
        # Inspect options in page first (read-only)
        info = self.evaluate(
            "(() => { const el = (" + loc + ");"
            "if (!el || el.tagName.toLowerCase() !== 'select') return {ok: false, error: 'target element is not a <select>'};"
            "return {cur: el.selectedIndex, opts: Array.from(el.options).map(o => ({value: o.value, text: (o.textContent || '').trim()}))};"
            "})()"
        )
        if not info.get("ok", True):
            return info
        opts = info.get("opts", [])
        target_idx = None
        if value is not None:
            target_idx = next((i for i, o in enumerate(opts) if o["value"] == str(value)), None)
        if target_idx is None and label is not None:
            target_idx = next((i for i, o in enumerate(opts) if o["text"] == str(label)), None)
            if target_idx is None:
                target_idx = next((i for i, o in enumerate(opts) if str(label) in o["text"]), None)
        if target_idx is None and index is not None:
            if 0 <= int(index) < len(opts):
                target_idx = int(index)
        if target_idx is None:
            return {"ok": False, "error": f"option not found (value={value!r}, label={label!r}, index={index!r})", "options": opts}

        # Focus the <select> element in the page via DOM focus() (does NOT activate OS window, does NOT open popup),
        # then send Home + ArrowDown*N via CDP Input domain to select with isTrusted=true events.
        self.evaluate(f"(() => {{ const el = ({loc}); if (el) el.focus(); return !!el; }})()")
        def _press(vk, key, code):
            self.call("Input.dispatchKeyEvent", {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})
            self.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": vk, "nativeVirtualKeyCode": vk})

        _press(36, "Home", "Home")
        for _ in range(target_idx):
            _press(40, "ArrowDown", "ArrowDown")
        time.sleep(0.25)
        cur = self.evaluate(f"(() => {{ const el = ({loc}); return {{value: el.value, text: (el.selectedOptions[0] && el.selectedOptions[0].textContent || '').trim()}}; }})()")
        return {"ok": cur.get("value") == opts[target_idx]["value"], "method": "cdp_trusted_keys_select",
                "selected_value": cur.get("value"), "selected_text": cur.get("text")}

    def hover(self, ref: Optional[str] = None, selector: Optional[str] = None, text_contains: Optional[str] = None) -> Dict[str, Any]:
        loc = self._locator_js(ref, selector, text_contains)
        box = self._get_element_box(loc, wait_timeout=5.0)
        self.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": box["x"], "y": box["y"], "button": "none"})
        time.sleep(0.2)
        return {"ok": True, "method": "cdp_mouseMoved", "coords": [round(box["x"], 1), round(box["y"], 1)]}

    def upload_files(self, files: List[str], ref: Optional[str] = None, selector: Optional[str] = None) -> Dict[str, Any]:
        """Attach local files to an <input type='file'> via DOM.setFileInputFiles — NEVER opens a native file dialog."""
        abs_files = [os.path.abspath(f) for f in files]
        for f in abs_files:
            if not os.path.exists(f):
                raise RuntimeError(f"File does not exist on disk: {f}")
        loc = self._locator_js(ref=ref, selector=selector)
        # Use Runtime.evaluate (without returnByValue) to get objectId of the input element
        wrapped = (
            "(() => { const _a = window.alert; window.alert = function(){}; try { return ("
            + loc +
            "); } finally { window.alert = _a; } })()"
        )
        res = self.call("Runtime.evaluate", {"expression": wrapped, "returnByValue": False})
        remote = res.get("result", {})
        if remote.get("subtype") == "null" or not remote.get("objectId"):
            raise RuntimeError(f"File input element not found ({ref or selector})")
        try:
            self.call("DOM.setFileInputFiles", {"files": abs_files, "objectId": remote["objectId"]})
        finally:
            try:
                self.call("Runtime.releaseObject", {"objectId": remote["objectId"]})
            except Exception:
                pass
        time.sleep(0.3)
        cnt = self.evaluate(f"(() => {{ const el = ({loc}); return el && el.files ? el.files.length : -1; }})()")
        return {"ok": True, "method": "DOM.setFileInputFiles_no_dialog", "files": abs_files, "files_attached": cnt}


def _find_browser_hwnds_for_url(cdp_url: str) -> List[int]:
    """Find top-level browser HWNDs belonging to the browser instance hosting cdp_url."""
    try:
        from urllib.parse import urlparse
        import win32process
        u = urlparse(cdp_url if cdp_url.startswith("http") else "http://" + cdp_url)
        port = u.port
        if not port:
            return []
        # Find msedge.exe/chrome.exe processes whose command line has --remote-debugging-port=<port> (or child of them)
        ps = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             f"Get-CimInstance Win32_Process | Where-Object {{ ($_.Name -eq 'msedge.exe' -or $_.Name -eq 'chrome.exe') -and $_.CommandLine -like '*--remote-debugging-port={port}*' }} | Select-Object -ExpandProperty ProcessId"],
            capture_output=True, text=True, timeout=6, creationflags=0x08000000
        )
        parent_pids = {int(x) for x in ps.stdout.split() if x.strip().isdigit()}
        # collect children too
        if parent_pids:
            ps2 = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'msedge.exe' -or $_.Name -eq 'chrome.exe' } | Select-Object ProcessId,ParentProcessId | ConvertTo-Json -Compress"],
                capture_output=True, text=True, timeout=6, creationflags=0x08000000
            )
            try:
                arr = json.loads(ps2.stdout or "[]")
                if isinstance(arr, dict):
                    arr = [arr]
                for row in arr:
                    if row.get("ParentProcessId") in parent_pids:
                        parent_pids.add(row["ProcessId"])
            except Exception:
                pass
        hwnds = []
        def cb(h, _):
            _, p = win32process.GetWindowThreadProcessId(h)
            if p in parent_pids and win32gui.GetClassName(h) == "Chrome_WidgetWin_1" and win32gui.GetWindowText(h):
                hwnds.append(h)
            return True
        win32gui.EnumWindows(cb, None)
        return hwnds
    except Exception:
        return []


def push_window_minimized_no_activate(hwnd: int) -> bool:
    """Put window into minimized state WITHOUT activating it (SW_SHOWMINNOACTIVE=7)."""
    import win32con
    try:
        if win32gui.IsIconic(hwnd):
            return False
        # If currently foreground, use SW_MINIMIZE; if not foreground, SW_SHOWMINNOACTIVE never activates it
        win32gui.ShowWindow(hwnd, 7)
        return bool(win32gui.IsIconic(hwnd))
    except Exception:
        return False


def create_background_tab(url: str, cdp_url: Optional[str] = None) -> Dict[str, Any]:
    """Create a new tab via Target.createTarget(background=True) — never focuses or activates any window."""
    browsers = discover_cdp_browsers(cdp_url)
    if not browsers:
        raise RuntimeError(f"No CDP debugging endpoint reachable at {cdp_url or DEFAULT_CDP_URLS}.")
    b = browsers[0]
    ws_url = b["webSocketDebuggerUrl"] or requests.get(b["cdp_url"] + "/json/version", timeout=5).json()["webSocketDebuggerUrl"]
    with connect(ws_url, max_size=None, open_timeout=10) as ws:
        msg_id = 1
        ws.send(json.dumps({
            "id": msg_id,
            "method": "Target.createTarget",
            "params": {"url": url, "background": True, "newWindow": False},
        }))
        deadline = time.time() + 10
        while time.time() < deadline:
            resp = json.loads(ws.recv(timeout=10))
            if resp.get("id") == msg_id:
                if "error" in resp:
                    raise RuntimeError(f"Target.createTarget failed: {resp['error']}")
                tid = resp["result"]["targetId"]
                break
    time.sleep(0.5)
    return {"ok": True, "target_id": tid, "background": True, "url": url, "cdp_url": b["cdp_url"]}


def _get_descendant_pids_fast(root_pid: int) -> set:
    """Enumerate process tree descendant PIDs in-process via Toolhelp snapshot (<2ms, no PowerShell)."""
    import ctypes.wintypes as wt
    class _PE(ctypes.Structure):
        _fields_ = [("dwSize", wt.DWORD), ("cntUsage", wt.DWORD), ("th32ProcessID", wt.DWORD),
                    ("th32DefaultHeapID", ctypes.c_void_p), ("th32ModuleID", wt.DWORD),
                    ("cntThreads", wt.DWORD), ("th32ParentProcessID", wt.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", wt.DWORD), ("szExeFile", wt.WCHAR * 260)]
    k32 = ctypes.windll.kernel32
    pids = {root_pid}
    entries = []
    snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)
    if not snap or snap == ctypes.c_void_p(-1).value:
        return pids
    try:
        pe = _PE()
        pe.dwSize = ctypes.sizeof(_PE)
        if k32.Process32FirstW(snap, ctypes.byref(pe)):
            while True:
                entries.append((pe.th32ProcessID, pe.th32ParentProcessID))
                if not k32.Process32NextW(snap, ctypes.byref(pe)):
                    break
    finally:
        k32.CloseHandle(snap)
    changed = True
    while changed:
        changed = False
        for pid, ppid in entries:
            if ppid in pids and pid not in pids:
                pids.add(pid)
                changed = True
    return pids


def _kill_proc_tree(proc) -> None:
    """Kill a browser process and all its child processes (used on launch failure to prevent orphan Edge/Chrome)."""
    try:
        import subprocess as _sp
        _sp.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, timeout=10, creationflags=0x08000000)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def launch_controlled_browser(port: Optional[int] = None, url: str = "about:blank", headless: bool = True, user_data_dir: Optional[str] = None, minimized: bool = True) -> Dict[str, Any]:
    """Start an Edge/Chrome instance with a CDP debugging port.

    headless=True (DEFAULT, recommended for true background): uses Chromium's new headless engine which creates
    NO desktop window at all — guaranteed 0% chance of touching foreground focus at any point.

    headless=False (visible window): Windows always briefly assigns foreground focus to newly created top-level
    windows during process creation (cannot be prevented externally even with STARTUPINFO). We pass
    STARTUPINFO wShowWindow=SW_SHOWMINNOACTIVE and actively push all descendant windows to SW_SHOWMINNOACTIVE
    to suppress them, AND report `startup_foreground_touched` truthfully via high-frequency sampling.
    """
    import subprocess
    import socket

    if port:
        # Check whether the TCP port is already bound by an existing process (prevents accidentally attaching to another browser)
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 0)
            try:
                s.bind(("127.0.0.1", int(port)))
            except OSError as e:
                raise RuntimeError(
                    f"Requested CDP port {port} is ALREADY IN USE (another browser or service is listening on it). "
                    f"Refusing to launch — pick another port or pass port=0 to auto-select a free port. ({e})"
                )
    else:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]

    if not user_data_dir:
        user_data_dir = os.path.join(os.path.expanduser("~"), ".bgwin-mcp", "browser-profile" + ("-headless" if headless else ""))
    os.makedirs(user_data_dir, exist_ok=True)

    exe = None
    for c in [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    ]:
        if os.path.exists(c):
            exe = c
            break
    if not exe:
        raise RuntimeError("Edge or Chrome executable not found on this machine.")

    args = [exe, f"--remote-debugging-port={port}", f"--user-data-dir={user_data_dir}", "--no-first-run", "--no-default-browser-check"]
    if headless:
        args += ["--headless=new", "--disable-gpu"]
    args.append(url or "about:blank")

    si = subprocess.STARTUPINFO()
    if minimized and not headless:
        si.dwFlags = subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 7  # SW_SHOWMINNOACTIVE

    fg_start = win32gui.GetForegroundWindow()
    fg_during = {fg_start} if fg_start else set()
    proc = subprocess.Popen(args, startupinfo=si, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=0x08000000)
    cdp_url = f"http://127.0.0.1:{port}"

    try:
        deadline = time.time() + 10
        ready_at = None
        while time.time() < deadline:
            fg = win32gui.GetForegroundWindow()
            if fg:
                fg_during.add(fg)
            if not headless and minimized:
                # Suppress any window belonging to root process or its descendants (even empty-title first-frame windows)
                pids = _get_descendant_pids_fast(proc.pid)
                def cb(h, _):
                    _, p = __import__("win32process").GetWindowThreadProcessId(h)
                    if p in pids and win32gui.GetClassName(h) == "Chrome_WidgetWin_1":
                        if not win32gui.IsIconic(h):
                            win32gui.ShowWindow(h, 7)  # SW_SHOWMINNOACTIVE (never activates)
                    return True
                win32gui.EnumWindows(cb, None)
            try:
                if requests.get(cdp_url + "/json/version", timeout=1).status_code == 200:
                    ready_at = time.time()
                    break
            except Exception:
                pass
            time.sleep(0.03)

        if ready_at is not None:
            # Verify our launched process is still the one serving CDP (or belongs to its process tree)
            try:
                proc.poll()
                alive = (proc.returncode is None)
            except Exception:
                alive = True
            # If proc exited early and port is alive, an existing browser owned that port (race condition) -> do NOT claim it
            if not alive:
                _kill_proc_tree(proc)
                return {"ok": False, "error": f"Launched browser process exited early while port {port} still responds — port was taken by another browser. Use port=0 for auto port.", "pid": proc.pid}
        if ready_at is None:
            _kill_proc_tree(proc)
            return {"ok": False, "error": "browser launched but CDP endpoint did not respond within 10s (process tree cleaned up)", "pid": proc.pid}

        minimized_hwnds = set()
        # Continue watching for 3s after ready to catch delayed first-run/profile windows
        while time.time() - ready_at < 3.0:
            fg = win32gui.GetForegroundWindow()
            if fg:
                fg_during.add(fg)
            if not headless and minimized:
                pids = _get_descendant_pids_fast(proc.pid)
                import win32process as _wp
                hwnds = []
                def cb(h, _):
                    _, p = _wp.GetWindowThreadProcessId(h)
                    if p in pids and win32gui.GetClassName(h) == "Chrome_WidgetWin_1":
                        hwnds.append(h)
                    return True
                win32gui.EnumWindows(cb, None)
                for h in hwnds:
                    if not win32gui.IsIconic(h):
                        win32gui.ShowWindow(h, 7)
                    if win32gui.IsIconic(h):
                        minimized_hwnds.add(h)
            time.sleep(0.03)

        touched = any(h != fg_start for h in fg_during)
        return {
            "ok": True, "cdp_url": cdp_url, "port": port, "pid": proc.pid, "user_data_dir": user_data_dir,
            "headless": headless,
            "minimized": bool(minimized_hwnds) if (minimized and not headless) else False,
            "minimized_hwnds": sorted(minimized_hwnds),
            "startup_foreground_touched": touched,
            "note": (
                "Headless mode creates no window — guaranteed zero foreground impact."
                if headless else
                ("Visible window suppressed to minimized (SW_SHOWMINNOACTIVE), but Windows briefly assigned it foreground during creation." if touched
                 else "Visible window started minimized without foreground change.")
            ),
        }
    except Exception:
        _kill_proc_tree(proc)
        raise
