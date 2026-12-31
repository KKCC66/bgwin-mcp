# -*- coding: utf-8 -*-
"""Regression tests for DeepSeek's third review round."""
import asyncio
import json
from unittest import mock

import pytest


def test_screen_grab_fallback_message_is_honest(tmp_path, monkeypatch):
    from bgwin_mcp import server
    from PIL import Image as PILImage

    ev = tmp_path / "ev"
    ev.mkdir()
    monkeypatch.setattr(server, "DEFAULT_EVIDENCE_DIR", str(ev))
    monkeypatch.setattr("bgwin_mcp.core.DEFAULT_EVIDENCE_DIR", str(ev))

    # Mock capture_window to simulate a screen-grab fallback (img.info has 'source' set)
    fake_img = PILImage.new("RGB", (20, 20), (10, 20, 30))
    fake_img.info["source"] = "screen_grab_fallback_may_contain_other_windows"

    def fake_capture(hwnd, path):
        fake_img.save(path)
        return fake_img

    get_shot = getattr(server.get_screenshot, "fn", server.get_screenshot)
    with mock.patch("bgwin_mcp.server.capture_window", side_effect=fake_capture), \
         mock.patch("win32gui.IsWindow", return_value=True):
        out = get_shot(12345)
    text = "".join(c if isinstance(c, str) else getattr(c, "text", "") for c in out)
    assert "SCREEN GRAB" in text and "other windows" in text, f"fallback warning missing: {text}"
    assert "Captured cleanly via PrintWindow" not in text


def test_truncated_true_when_over_5000_nodes_below_max_items():
    from bgwin_mcp import core
    # Simulate a UIA tree with 6000 descendants (> 5000 scan cap), most unnamed Panes, so output < max_items
    fake_nodes = []
    for i in range(6000):
        n = mock.MagicMock()
        n.CurrentName = ""  # unnamed Panes get skipped -> len(out) stays small (< max_items)
        n.CurrentControlType = 50033  # Pane
        n.CurrentAutomationId = ""
        n.CurrentBoundingRectangle = mock.MagicMock(left=0, top=0, right=10, bottom=10)
        fake_nodes.append(n)

    fake_arr = mock.MagicMock()
    fake_arr.Length = 6000
    fake_arr.GetElement.side_effect = lambda i: fake_nodes[i]
    root = mock.MagicMock()
    root.FindAll.return_value = fake_arr
    fake_win = mock.MagicMock()
    fake_win.element_info.element = root

    with mock.patch.object(core, "is_sensitive_window", return_value=False), \
         mock.patch.object(core, "uia_window", return_value=fake_win):
        out, trunc = core.uia_list_controls(12345, max_items=300, include_truncation_flag=True)
    assert len(out) < 300, f"expected few named items, got {len(out)}"
    assert trunc is True, f"truncated must be True when n_total(6000) > scanned(5000) even if output<{300}"


def test_run_recipe_allow_foreground_kwarg_never_causes_typeerror():
    from bgwin_mcp import server
    from bgwin_mcp.recipes.notepad import notepad_set_content

    # Patch d.run so recipe doesn't touch a real window (since recipe calls d.run internally)
    fake_d = mock.MagicMock()
    fake_d._recipes = {"notepad_set_content": notepad_set_content}
    fake_d.run.return_value = {"ok": True, "verified": True}
    fake_d.recipe.side_effect = lambda name, hwnd, **kw: notepad_set_content(fake_d, hwnd, **kw)
    fake_d.allow_foreground = False

    run_recipe = getattr(server.run_recipe, "fn", server.run_recipe)
    with mock.patch.object(server, "_desktop", fake_d), \
         mock.patch.object(server, "_allow_fg_default", True):
        # Case 1: allow_foreground=True with env True — must not TypeError and must propagate True
        out1 = json.loads(run_recipe("notepad_set_content", 12345, args={"text": "hi"}, allow_foreground=True))
        assert out1["ok"] is True, out1
        assert fake_d.run.call_args[1].get("allow_foreground") is True

        # Case 2: allow_foreground=True when master env False — master lock still blocks it, still no TypeError
        with mock.patch.object(server, "_allow_fg_default", False):
            out2 = json.loads(run_recipe("notepad_set_content", 12345, args={"text": "hi"}, allow_foreground=True))
            assert out2["ok"] is True, out2
            assert fake_d.run.call_args[1].get("allow_foreground") is False
