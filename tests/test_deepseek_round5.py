# -*- coding: utf-8 -*-
"""Regression tests for DeepSeek's fifth review round."""
import json
import os
from unittest import mock

import pytest

from bgwin_mcp import BackgroundDesktop, server


def test_verbose_true_does_not_nameerror_success_and_failure(fixture_window):
    d = BackgroundDesktop(allow_foreground=False, verbose=True, evidence_dir=os.path.join(os.environ["TEMP"], "bgwin_v_ev"))
    try:
        # Success path with expect -> hits verbose print with `action`
        r1 = d.run(fixture_window, "set_text", target={"type": "Edit"}, value="verbose-ok",
                   expect={"kind": "value_equals", "target": {"type": "Edit"}, "value": "verbose-ok"}, settle=0.1)
        assert r1["ok"] is True and r1["verified"] is True
        # Failure path for a strategy -> hits verbose print for failed strategy with `action`
        r2 = d.run(fixture_window, "invoke", target={"name": "NoSuchButtonXYZ"}, strategies=["uia_invoke"], settle=0.05)
        assert r2["ok"] is False
    finally:
        import shutil
        shutil.rmtree(d.evidence_dir, ignore_errors=True)


def test_run_recipe_explicit_false_blocks_physical_when_master_true():
    seen = []

    def rec(d, hwnd, allow_foreground=None):
        # Simulate a custom recipe passing allow_foreground straight to _assert_physical_allowed
        try:
            d._assert_physical_allowed({"allow_foreground": allow_foreground})
            seen.append(("allowed", allow_foreground))
            return {"ok": True}
        except RuntimeError:
            seen.append(("blocked", allow_foreground))
            return {"ok": False, "blocked": True}

    real_d = BackgroundDesktop(allow_foreground=True)
    real_d.register_recipe("custom_phys", rec)
    real_d._recipes["custom_phys"] = rec

    with mock.patch.object(server, "_desktop", real_d), \
         mock.patch.object(server, "_allow_fg_default", True):
        r1 = json.loads(server.run_recipe("custom_phys", 1, allow_foreground=False))
        assert r1.get("blocked") is True and seen[-1][0] == "blocked" and seen[-1][1] is False, (r1, seen)
        r2 = json.loads(server.run_recipe("custom_phys", 1, allow_foreground=True))
        assert r2["ok"] is True and seen[-1][0] == "allowed", seen
