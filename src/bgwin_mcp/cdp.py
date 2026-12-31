# -*- coding: utf-8 -*-
"""
bgwin_mcp.cdp — True background browser control via Chrome DevTools Protocol (CDP).

Why this exists:
  Sending Win32 mouse/key messages (PostMessage WM_LBUTTONDOWN, VK_RETURN) or calling UIA Invoke /
  SetFocus on Edge/Chrome causes Chromium to activate its window via WM_MOUSEACTIVATE — popping a
  minimized browser to the foreground. CDP commands run inside the browser's rendering pipeline
  and NEVER touch Windows window activation.

Rules enforced in this module:
  * NEVER call Target.activateTarget or Page.bringToFront.
  * New tabs (when explicitly requested) are created with Target.createTarget({"background": True}).
  * React-safe form filling uses the native HTMLInputElement / HTMLTextAreaElement value setter plus
    bubbling 'input' and 'change' events (works without DOM focus or OS focus).
  * JS dialogs (alert/confirm/prompt) are suppressed during background evaluations so a page script
    can never pop a native blocking dialog window on the user's desktop.
"""
from __future__ import annotations

import itertools
import json
import os
import time
from typing import Any, Dict, List, Optional

import requests
from websockets.sync.client import connect

DEFAULT_CDP_URLS = os.environ.get("BGWIN_CDP_URLS", "http://127.0.0.1:9222,http://127.0.0.1:9223").split(",")


def normalize_cdp_url(url: str) -> str:
    u = url.strip().rstrip("/")
    if not u.startswith(("http://", "https://")):
        u = "http://" + u
    return u


def discover_cdp_browsers(cdp_url: Optional[str] = None, timeout: float = 2.0) -> List[Dict[str, Any]]:
    """Find reachable CDP debugging endpoints (HTTP probe only — never focuses any window)."""
    urls = [cdp_url] if cdp_url else DEFAULT_CDP_URLS
    found = []
    for raw in urls:
        base = normalize_cdp_url(raw)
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
    """List open page tabs across all reachable CDP endpoints via HTTP /json/list (zero focus side effects)."""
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


class CdpSession:
    """Short-lived CDP session bound to a single page target (via browser-level flat session)."""

    def __init__(self, target_id: Optional[str] = None, cdp_url: Optional[str] = None, match_url: Optional[str] = None, match_title: Optional[str] = None, timeout: float = 15.0):
        browsers = discover_cdp_browsers(cdp_url)
        if not browsers:
            raise RuntimeError(
                f"No CDP debugging endpoint reachable (checked {cdp_url or DEFAULT_CDP_URLS}). "
                "Start Edge/Chrome with --remote-debugging-port=9222 (on Chromium 136+ with a non-default --user-data-dir), "
                "or set BGWIN_CDP_URLS to your endpoint."
            )
        self.cdp_url = browsers[0]["cdp_url"]
        ws_browser_url = browsers[0]["webSocketDebuggerUrl"]
        if not ws_browser_url:
            r = requests.get(self.cdp_url + "/json/version", timeout=timeout).json()
            ws_browser_url = r["webSocketDebuggerUrl"]

        # Resolve target_id
        pages = [t for t in requests.get(self.cdp_url + "/json/list", timeout=timeout).json() if t.get("type") == "page"]
        chosen = None
        if target_id:
            chosen = next((t for t in pages if t.get("id") == target_id), None)
            if not chosen:
                raise RuntimeError(f"target_id {target_id!r} not found on {self.cdp_url}")
        elif match_url or match_title:
            for t in pages:
                if match_url and match_url.lower() in t.get("url", "").lower():
                    chosen = t
                    break
                if match_title and match_title.lower() in t.get("title", "").lower():
                    chosen = t
                    break
            if not chosen:
                raise RuntimeError(f"No tab matched url~{match_url!r} or title~{match_title!r} on {self.cdp_url}")
        else:
            raise RuntimeError("Specify target_id, match_url, or match_title to select a tab (call browser_list_tabs to see them).")

        self.target_id = chosen["id"]
        self._ws = connect(ws_browser_url, max_size=None, open_timeout=timeout)
        self._ids = itertools.count(1)
        self._timeout = timeout
        # Attach to the page (flatten mode). Attaching does NOT focus or activate the tab.
        self.session_id = self.call("Target.attachToTarget", {"targetId": self.target_id, "flatten": True}, attach=False)["sessionId"]
        self.call("Page.enable")
        self.call("Runtime.enable")

    def __enter__(self) -> "CdpSession":
        return self

    def __exit__(self, *exc):
        self.close()

    def close(self) -> None:
        try:
            self._ws.close()
        except Exception:
            pass

    def call(self, method: str, params: Optional[Dict[str, Any]] = None, attach: bool = True, timeout: Optional[float] = None) -> Dict[str, Any]:
        msg_id = next(self._ids)
        msg: Dict[str, Any] = {"id": msg_id, "method": method, "params": params or {}}
        if attach:
            msg["sessionId"] = self.session_id
        deadline = time.time() + (timeout or self._timeout)
        self._ws.send(json.dumps(msg))
        while time.time() < deadline:
            raw = self._ws.recv(timeout=max(0.1, deadline - time.time()))
            resp = json.loads(raw)
            if resp.get("id") == msg_id:
                if "error" in resp:
                    raise RuntimeError(f"CDP {method} error: {resp['error']}")
                return resp.get("result", {})
            # ignore events and unrelated responses
        raise TimeoutError(f"CDP {method} timed out after {timeout or self._timeout}s")

    def navigate(self, url: str) -> Dict[str, Any]:
        """Navigate this page via Page.navigate — never calls Target.activateTarget or Page.bringToFront."""
        res = self.call("Page.navigate", {"url": url})
        # Poll readinessState briefly via Runtime.evaluate
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                st = self.evaluate("document.readyState")
                if st in ("interactive", "complete"):
                    break
            except Exception:
                pass
            time.sleep(0.2)
        cur = self.evaluate("({url: location.href, title: document.title})")
        return {"ok": True, "navigated_to": url, "frameId": res.get("frameId"), "current": cur}

    def evaluate(self, expression: str) -> Any:
        """Evaluate JS in page context. Suppresses modal JS dialogs so they can never block or pop windows."""
        wrapped = (
            "(() => {"
            " const _a = window.alert, _c = window.confirm, _p = window.prompt;"
            " window.alert = function(){}; window.confirm = function(){ return true; }; window.prompt = function(){ return null; };"
            " try { return ( " + expression + " ); }"
            " finally { window.alert = _a; window.confirm = _c; window.prompt = _p; }"
            "})()"
        )
        res = self.call("Runtime.evaluate", {
            "expression": wrapped,
            "returnByValue": True,
            "awaitPromise": True,
        })
        if "exceptionDetails" in res:
            exc = res["exceptionDetails"]
            desc = (exc.get("exception") or {}).get("description") or exc.get("text") or str(exc)
            raise RuntimeError(f"JS exception: {desc}")
        return res.get("result", {}).get("value")

    def _find_js(self, selector: Optional[str], text_contains: Optional[str]) -> str:
        """JS snippet returning a target DOM Element into variable `el`."""
        if selector and text_contains:
            return (
                f"let el = document.querySelector({json.dumps(selector)});"
            )
        if selector:
            return f"let el = document.querySelector({json.dumps(selector)});"
        if text_contains:
            needle = json.dumps(text_contains)
            return (
                "let el = Array.from(document.querySelectorAll('button, a, input[type=button], input[type=submit], [role=button]'))"
                f".find(e => ((e.innerText || e.value || '').includes({needle})));"
            )
        raise RuntimeError("Provide selector (CSS selector) or text_contains (button/link text)")

    def click(self, selector: Optional[str] = None, text_contains: Optional[str] = None) -> Dict[str, Any]:
        js_find = self._find_js(selector, text_contains)
        expr = (
            "(() => { " + js_find + " ;"
            "if (!el) return {ok: false, error: 'element not found'};"
            # dispatch click directly via DOM — does NOT focus OS window or browser window
            "const tag = el.tagName.toLowerCase();"
            "if (tag === 'a' && el.href) { el.click(); } else { el.click(); }"
            "return {ok: true, tag: tag, text: (el.innerText || el.value || '').slice(0, 80)};"
            "})()"
        )
        res = self.evaluate(expr)
        time.sleep(0.4)
        return res if isinstance(res, dict) else {"ok": False, "raw": res}

    def fill(self, value: str, selector: Optional[str] = None, text_contains: Optional[str] = None) -> Dict[str, Any]:
        """Set input/textarea/contenteditable value with native setter + input/change events (React-safe, no focus)."""
        js_find = self._find_js(selector, text_contains)
        expr = (
            "(() => { " + js_find + " ;"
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
            "return {ok: true, tag: tag, value: (el.value !== undefined ? el.value : el.textContent).slice(0, 120)};"
            "})()"
        )
        res = self.evaluate(expr)
        time.sleep(0.2)
        return res if isinstance(res, dict) else {"ok": False, "raw": res}

    def press_enter(self, selector: Optional[str] = None, text_contains: Optional[str] = None) -> Dict[str, Any]:
        """Trigger Enter key / form requestSubmit in page without OS focus."""
        if selector:
            expr = (
                "(() => { const el = document.querySelector(" + json.dumps(selector) + ");"
                "if (!el) return {ok: false, error: 'element not found'};"
                "el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}));"
                "el.dispatchEvent(new KeyboardEvent('keyup', {key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true}));"
                "const f = el.form;"
                "if (f) { try { f.requestSubmit ? f.requestSubmit() : f.submit(); } catch (e) {} }"
                "return {ok: true, method: 'KeyboardEvent+requestSubmit'};"
                "})()"
            )
        else:
            raise RuntimeError("press_enter requires selector")


def create_background_tab(url: str, cdp_url: Optional[str] = None) -> Dict[str, Any]:
    """Create a NEW browser tab that never steals focus: Target.createTarget with background=True."""
    browsers = discover_cdp_browsers(cdp_url)
    if not browsers:
        raise RuntimeError(f"No CDP debugging endpoint reachable at {cdp_url or DEFAULT_CDP_URLS}.")
    b = browsers[0]
    ws_url = b["webSocketDebuggerUrl"]
    if not ws_url:
        ws_url = requests.get(b["cdp_url"] + "/json/version", timeout=5).json()["webSocketDebuggerUrl"]
    with connect(ws_url, max_size=None, open_timeout=10) as ws:
        ids = itertools.count(1)
        msg_id = next(ids)
        ws.send(json.dumps({
            "id": msg_id,
            "method": "Target.createTarget",
            "params": {"url": url, "background": True, "newWindow": False},
        }))
        while True:
            resp = json.loads(ws.recv(timeout=10))
            if resp.get("id") == msg_id:
                if "error" in resp:
                    raise RuntimeError(f"Target.createTarget failed: {resp['error']}")
                tid = resp["result"]["targetId"]
                break
    time.sleep(0.5)
    return {"ok": True, "target_id": tid, "background": True, "url": url, "cdp_url": b["cdp_url"]}
