# -*- coding: utf-8 -*-
"""Security guard tests: sensitive window filter, save_path containment, evidence pruning, MCP foreground lock."""
import asyncio
import json
import os
import time

import pytest

from bgwin_mcp import BackgroundDesktop
from bgwin_mcp.core import (
    capture_window,
    is_sensitive_window,
    prune_evidence_dir,
    safe_evidence_path,
    uia_list_controls,
)


def test_sensitive_window_filter_blocks_capture_and_uia(fixture_window, monkeypatch):
    import win32gui
    monkeypatch.delenv("BGWIN_ALLOW_SENSITIVE_CAPTURE", raising=False)
    orig_title = win32gui.GetWindowText(fixture_window)
    win32gui.SetWindowText(fixture_window, "网银U盾密码输入 - 安全登录")
    try:
        assert is_sensitive_window(fixture_window) is True
        with pytest.raises(PermissionError):
            capture_window(fixture_window)
        ctrls = uia_list_controls(fixture_window)
        assert ctrls and ctrls[0].get("blocked") is True
    finally:
        win32gui.SetWindowText(fixture_window, orig_title)
    assert is_sensitive_window(fixture_window) is False


def test_save_path_cannot_escape_evidence_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("BGWIN_EVIDENCE_DIR", str(tmp_path / "ev"))
    import bgwin_mcp.core as core
    monkeypatch.setattr(core, "DEFAULT_EVIDENCE_DIR", str(tmp_path / "ev"))
    # path inside evidence dir is allowed
    p = safe_evidence_path(str(tmp_path / "ev" / "ok.png"))
    assert p.endswith("ok.png")
    # path outside evidence dir (arbitrary overwrite attempt) is rejected
    with pytest.raises(PermissionError):
        safe_evidence_path(str(tmp_path / "important_doc.txt"))
    with pytest.raises(PermissionError):
        safe_evidence_path("C:\\Windows\\System32\\drivers\\etc\\hosts")


def test_evidence_prune_deletes_old_files(tmp_path):
    import bgwin_mcp.core as core
    old_dir = core.DEFAULT_EVIDENCE_DIR
    ev = tmp_path / "ev"
    ev.mkdir()
    core.DEFAULT_EVIDENCE_DIR = str(ev)
    try:
        # create 30 recent + 5 old files
        old_ts = time.time() - 7200
        for i in range(30):
            (ev / f"recent_{i:03d}.png").write_bytes(b"png")
        for i in range(5):
            f = ev / f"old_{i:03d}.png"
            f.write_bytes(b"png")
            os.utime(f, (old_ts, old_ts))
        prune_evidence_dir(max_files=20, max_age_seconds=3600)
        left = sorted(os.listdir(ev))
        assert len(left) <= 20
        assert not any(f.startswith("old_") for f in left)
    finally:
        core.DEFAULT_EVIDENCE_DIR = old_dir


def test_mcp_rejects_save_path_escape(fixture_window):
    from bgwin_mcp.server import get_screenshot
    from mcp.server.fastmcp import Image
    # FastMCP decorated functions expose underlying via .fn if FunctionTool, or direct call
    fn = getattr(get_screenshot, "fn", get_screenshot)
    with pytest.raises(PermissionError):
        asyncio.run(fn(fixture_window, save_path="C:\\temp_escape_test_should_never_exist.png")) if asyncio.iscoroutinefunction(fn) else fn(fixture_window, save_path="C:\\temp_escape_test_should_never_exist.png")
