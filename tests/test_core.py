# -*- coding: utf-8 -*-
import json
import os
import tempfile

import pytest

from bgwin_mcp import BackgroundDesktop, list_windows, som_screenshot, uia_list_controls
from bgwin_mcp.core import capture_window, uia_find


def test_list_windows_returns_dicts():
    ws = list_windows(limit=20)
    assert isinstance(ws, list)
    if ws:
        assert "hwnd" in ws[0] and "rect" in ws[0]


def test_capture_occluded_window(fixture_window):
    img = capture_window(fixture_window)
    assert img.size[0] >= 500 and img.size[1] >= 290


def test_uia_controls_list(fixture_window):
    ctrls = uia_list_controls(fixture_window)
    names = [c.get("name") for c in ctrls if "name" in c]
    assert "ClickMe" in names


def test_uiclick_invoke_verified(fixture_window):
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(tempfile.gettempdir(), "bgwin_test_ev"))
    try:
        res = d.run(
            fixture_window, "invoke",
            target={"name": "ClickMe", "type": "Button"},
            expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "clicked-1"},
        )
        assert res["ok"] is True, json.dumps(res, ensure_ascii=False)
        assert res["strategy_used"] in ("parent_wm_command", "uia_invoke", "own_hwnd_bmclick")
        assert res["fg_changed"] is False, f"foreground changed to {res.get('fg_after')}"
    finally:
        _cleanup_ev(d)


def test_set_text_value_pattern_verified(fixture_window):
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(tempfile.gettempdir(), "bgwin_test_ev"))
    try:
        res = d.run(
            fixture_window, "set_text",
            target={"type": "Edit"},
            value="后台填入测试-OK",
            expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "后台填入测试-OK"},
            strategies=["uia_valuepattern"],
        )
        assert res["ok"] is True, json.dumps(res, ensure_ascii=False)
        assert res["strategy_used"] == "uia_valuepattern"
    finally:
        _cleanup_ev(d)


def test_failed_expect_stops_without_refiring_and_denies_physical(fixture_window):
    d = BackgroundDesktop(allow_foreground=False, evidence_dir=os.path.join(tempfile.gettempdir(), "bgwin_test_ev"))
    try:
        # 1) Default poll mode stops after first side-effecting strategy; physical_key is never even attempted
        res = d.run(
            fixture_window, "key", vk=0x0D,
            expect={"kind": "title_contains", "value": "__NEVER_MATCH__"},
            settle=0.05, verify_timeout=0.2,
        )
        assert res["ok"] is False
        assert all(a["strategy"] != "physical_key" for a in res["attempts"])

        # 2) Explicit physical strategy is still refused by foreground lock
        res2 = d.run(fixture_window, "key", vk=0x0D, strategies=["physical_key"], strict_background=False,
                     expect={"kind": "title_contains", "value": "__NEVER_MATCH__"}, settle=0.05)
        phys = [a for a in res2["attempts"] if a["strategy"] == "physical_key"]
        assert res2["ok"] is False and len(phys) == 1 and "disabled" in phys[0]["error"].lower()
    finally:
        _cleanup_ev(d)


def test_som_screenshot_marks(fixture_window):
    out = os.path.join(tempfile.gettempdir(), "bgwin_som_test.png")
    try:
        path, marks = som_screenshot(fixture_window, out)
        assert os.path.exists(path)
        assert any(m["name"] == "ClickMe" for m in marks)
    finally:
        if os.path.exists(out):
            os.remove(out)


def test_recipe_unknown_lists_available(fixture_window):
    d = BackgroundDesktop()
    assert any(r["name"] == "wechat_send_current" for r in d.list_recipes())
    with pytest.raises(KeyError):
        d.recipe("nonexistent_recipe_xyz", fixture_window)


def _cleanup_ev(d):
    import shutil
    shutil.rmtree(d.evidence_dir, ignore_errors=True)
