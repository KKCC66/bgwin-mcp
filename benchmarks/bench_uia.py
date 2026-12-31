# -*- coding: utf-8 -*-
"""
Reproducible benchmark for UIA lookup performance (native FindAll vs pywinauto descendants()).

Benchmarks BOTH query patterns honestly:
  A) By automation_id (`aid`) — the main source of speedup, because pywinauto's descendants()
     cannot filter by automation_id in COM and materializes EVERY node in Python first.
  B) By control type (`type: 'Edit'`) — pywinauto CAN filter by control type in COM, so both are fast.

Usage (Windows only):
    python benchmarks/bench_uia.py
    python benchmarks/bench_uia.py --title "Claude" --rounds 5
"""
import argparse
import statistics
import sys
import time

sys.path.insert(0, __file__.rsplit("benchmarks", 1)[0] + "src")

import win32gui

from bgwin_mcp.core import list_windows, uia_find, uia_window


def pick_target_window(explicit_hwnd=None, title_substr=None):
    if explicit_hwnd:
        return int(explicit_hwnd)
    wins = list_windows(limit=200)
    if title_substr:
        for w in wins:
            if title_substr.lower() in w["title"].lower():
                return w["hwnd"]
    cb_wins = [w for w in wins if w["class"] == "Chrome_WidgetWin_1" and w["title"]]
    if cb_wins:
        cb_wins.sort(key=lambda w: (w["rect"][2] - w["rect"][0]) * (w["rect"][3] - w["rect"][1]), reverse=True)
        return cb_wins[0]["hwnd"]
    if wins:
        return wins[0]["hwnd"]
    raise RuntimeError("No suitable window found to benchmark.")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hwnd", type=int, default=None)
    ap.add_argument("--title", type=str, default=None)
    ap.add_argument("--rounds", type=int, default=5)
    a = ap.parse_args()

    hwnd = pick_target_window(a.hwnd, a.title)
    title = win32gui.GetWindowText(hwnd)
    print(f"Target window: hwnd={hwnd}, title={title!r}, UIA tree nodes={len(uia_window(hwnd).descendants())}")
    uia_window(hwnd)  # warm up connection

    def bench_native(spec):
        vals = []
        for _ in range(a.rounds):
            t0 = time.perf_counter()
            t_run0 = time.perf_counter()
            el = uia_find(hwnd, spec)
            if el is None:
                raise RuntimeError(f"Benchmark native lookup failed: uia_find returned None for {spec} — refusing to time a failed query.")
            vals.append((time.perf_counter() - t_run0) * 1000)
        return statistics.median(vals), vals

    def bench_legacy_all(aid=None, ctype=None):
        vals = []
        for _ in range(a.rounds):
            t0 = time.perf_counter()
            win = uia_window(hwnd)
            kw = {"control_type": ctype} if ctype else {}
            allm = win.descendants(**kw)
            if aid is not None:
                _ = [e for e in allm if e.element_info.automation_id == aid]
            vals.append((time.perf_counter() - t0) * 1000)
        return statistics.median(vals), vals

    # Find a real aid in this window if present
    aid_target = None
    try:
        for el in uia_window(hwnd).descendants()[:300]:
            aid = el.element_info.automation_id
            if aid and len(aid) >= 5:
                aid_target = aid
                break
    except Exception:
        pass

    print("\n[A] Lookup by automation_id (aid):")
    if aid_target:
        m_n, n_list = bench_native({"aid": aid_target})
        m_l, l_list = bench_legacy_all(aid=aid_target)
        print(f"  native FindAll:         median={m_n:.1f} ms  { [round(x,1) for x in n_list] }")
        print(f"  pywinauto descendants():median={m_l:.1f} ms  { [round(x,1) for x in l_list] }")
        print(f"  speedup: ~{m_l/max(m_n,0.01):.1f}x (because pywinauto materializes all nodes before filtering aid)")
    else:
        print("  (window has no automation_id attributes to benchmark)")

    print("\n[B] Lookup by control_type ('Edit'):")
    m_n, n_list = bench_native({"type": "Edit"})
    m_l, l_list = bench_legacy_all(ctype="Edit")
    print(f"  native FindAll:         median={m_n:.1f} ms  { [round(x,1) for x in n_list] }")
    print(f"  pywinauto descendants():median={m_l:.1f} ms  { [round(x,1) for x in l_list] }")
    print(f"  speedup: ~{m_l/max(m_n,0.01):.2f}x (comparable — pywinauto already filters by control_type in COM)")


if __name__ == "__main__":
    main()
