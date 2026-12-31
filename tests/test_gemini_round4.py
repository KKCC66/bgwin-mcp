# -*- coding: utf-8 -*-
"""Regression tests for Gemini's fourth review round (all 5 groups)."""
import json
import threading
from unittest import mock

import pytest

from bgwin_mcp import BackgroundDesktop, server
from bgwin_mcp.core import uia_list_controls


# 1. run_recipe must NOT inject allow_foreground into user custom recipes that don't accept it
def test_run_recipe_does_not_inject_into_custom_signature():
    def my_erp(d, hwnd, out_path):  # no allow_foreground, no **kwargs
        return {"ok": True, "path": out_path}

    server._desktop.register_recipe("_test_custom_erp_no_kw", my_erp)
    try:
        for outer in (False, True):
            out = json.loads(server.run_recipe("nonexistent" if False else "_test_custom_erp_no_kw", 123, args={"out_path": "report.csv"}, allow_foreground=outer))
            assert out == {"ok": True, "path": "report.csv"}, out
    finally:
        server._desktop._recipes.pop("_test_custom_erp_no_kw", None)


def test_run_recipe_merges_args_allow_foreground_and_master_lock():
    def rec_with_kw(d, hwnd, **kwargs):
        return {"ok": True, "allow_foreground": kwargs.get("allow_foreground")}

    server._desktop.register_recipe("_test_rec_kw", rec_with_kw)
    try:
        with mock.patch.object(server, "_allow_fg_default", True):
            # outer default None respects explicit args['allow_foreground']=True; explicit outer False overrides to False
            r1 = json.loads(server.run_recipe("_test_rec_kw", 1, args={"allow_foreground": True}, allow_foreground=None))
            assert r1["allow_foreground"] is True, r1
            r1b = json.loads(server.run_recipe("_test_rec_kw", 1, args={"allow_foreground": True}, allow_foreground=False))
            assert r1b["allow_foreground"] is False, r1b
            # outer True explicit wins
            r2 = json.loads(server.run_recipe("_test_rec_kw", 1, args={}, allow_foreground=True))
            assert r2["allow_foreground"] is True, r2
        with mock.patch.object(server, "_allow_fg_default", False):
            r3 = json.loads(server.run_recipe("_test_rec_kw", 1, args={"allow_foreground": True}, allow_foreground=False))
            assert r3["allow_foreground"] is False, r3  # master lock caps True to False
    finally:
        server._desktop._recipes.pop("_test_rec_kw", None)


# 2. fg_after / fg_windows_seen must redact sensitive window titles
def test_fg_titles_redact_sensitive_windows(fixture_window):
    d = BackgroundDesktop()
    other_fg = fixture_window + 999999

    # Only other_fg is classified as sensitive; target window is not sensitive.
    def sens_only_other(h, ignore_override=False):
        return h == other_fg

    with mock.patch("bgwin_mcp.core.is_sensitive_window", side_effect=sens_only_other), \
         mock.patch("win32gui.IsWindow", side_effect=lambda h: h in (fixture_window, other_fg)), \
         mock.patch("bgwin_mcp.core.win32gui.GetWindowText", side_effect=lambda h: "1Password Vault" if h == other_fg else "Target App"), \
         mock.patch("bgwin_mcp.core.win32gui.GetForegroundWindow", return_value=other_fg):
        res = d.run(fixture_window, "key", vk=13, strategies=["physical_key"], allow_foreground=False, settle=0.05)
    assert "fg_after" in res, f"unexpected early return: {res}"
    assert res["fg_after"] == "<sensitive window redacted>", res["fg_after"]


# 3. sampler thread cleaned up when action arguments are invalid (e.g. click without x/y)
def test_sampler_not_leaked_on_invalid_action_params(fixture_window):
    import sys
    from bgwin_mcp.core import BackgroundDesktop
    d = BackgroundDesktop()
    before_threads = threading.enumerate()
    with pytest.raises(Exception):
        d.run(fixture_window, "click", x=None, y=None, settle=0.05)  # x=None -> float(None) raises TypeError in builder
    after_threads = threading.enumerate()
    # no extra daemon sampler thread left behind
    assert len(after_threads) <= len(before_threads), f"threads leaked: {len(before_threads)} -> {len(after_threads)}"


# 4. inspect_controls uses tree_order and uia_find uses target.index
def test_inspect_controls_field_is_tree_order(fixture_window):
    ctrls = uia_list_controls(fixture_window)
    assert ctrls and "tree_order" in ctrls[0]
    assert "index" not in ctrls[0], "legacy ambiguous 'index' field must be removed to prevent confusion with target.index"


# 5a. uia_list_controls(include_truncation_flag=True) on sensitive window returns tuple
def test_sensitive_uia_list_controls_tuple_consistency():
    with mock.patch("bgwin_mcp.core.is_sensitive_window", return_value=True):
        out, trunc = uia_list_controls(12345, include_truncation_flag=True)
        assert isinstance(out, list) and out[0].get("blocked") is True
        assert trunc is False
