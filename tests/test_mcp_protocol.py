# -*- coding: utf-8 -*-
"""End-to-end test over real MCP stdio protocol: spawns `python -m bgwin_mcp` and calls tools."""
import asyncio
import json
import os
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


@pytest.mark.asyncio
async def test_mcp_stdio_tools_and_wechat_safety(fixture_window, monkeypatch):
    monkeypatch.setenv("BGWIN_ALLOW_FOREGROUND", "0")
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bgwin_mcp"],
        env={**os.environ, "BGWIN_ALLOW_FOREGROUND": "0"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            names = {t.name for t in tools.tools}
            expected = {
                "get_agent_guide", "list_windows", "inspect_controls", "get_screenshot",
                "get_annotated_screenshot", "act", "list_recipes", "run_recipe",
            }
            assert expected.issubset(names), f"missing tools: {expected - names}"

            r = await session.call_tool("get_agent_guide", {})
            assert r.content

            r = await session.call_tool("act", {
                "hwnd": fixture_window,
                "action": "set_text",
                "target": {"type": "Edit"},
                "value": "MCP-OK-123",
                "expect": {"kind": "value_equals", "target": {"type": "Edit"}, "value": "MCP-OK-123"},
            })
            txt = "".join(getattr(c, "text", "") for c in r.content)
            data = json.loads(txt)
            assert data["ok"] is True, txt

            # Test MCP boundary hard-lock: even with allow_foreground=True, explicit physical strategy is refused
            r = await session.call_tool("act", {
                "hwnd": fixture_window,
                "action": "key",
                "vk": 13,
                "strategies": ["physical_key"],
                "allow_foreground": True,
                "strict_background": False,
                "expect": {"kind": "title_contains", "value": "__IMPOSSIBLE__"},
            })
            txt = "".join(getattr(c, "text", "") for c in r.content)
            data = json.loads(txt)
            phys = [a for a in data["attempts"] if a["strategy"] == "physical_key"]
            assert len(phys) == 1 and "disabled" in phys[0]["error"].lower()
