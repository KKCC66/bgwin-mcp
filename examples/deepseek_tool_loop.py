# -*- coding: utf-8 -*-
"""
Minimal example: drive DeepSeek (or any OpenAI-compatible model) with bgwin-mcp tools directly.

Requirements:
    pip install openai mcp
    set DEEPSEEK_API_KEY=sk-your-key

Usage:
    python examples/deepseek_tool_loop.py "List all visible windows on this PC and tell me if WeChat is open."
"""
import asyncio
import json
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import OpenAI

SYSTEM_PROMPT = (
    "You are a Windows desktop assistant. Use the bgwin-mcp tools to control Windows applications in the background "
    "without stealing the user's mouse or focus. First call get_agent_guide() to learn the tool workflow. "
    "Never use allow_foreground=True unless the user explicitly asks to take over their mouse."
)


async def main(task: str):
    client = OpenAI(
        api_key=os.environ["DEEPSEEK_API_KEY"],
        base_url=os.environ.get("LLM_BASE_URL", "https://api.deepseek.com"),
    )
    model = os.environ.get("LLM_MODEL", "deepseek-chat")

    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "bgwin_mcp"],
        env={**os.environ, "BGWIN_ALLOW_FOREGROUND": "0"},
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            openai_tools = [
                {
                    "type": "function",
                    "function": {
                        "name": t.name,
                        "description": t.description or "",
                        "parameters": t.inputSchema,
                    },
                }
                for t in tools.tools
            ]

            messages = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": task},
            ]
            for _ in range(12):  # max tool-calling turns
                resp = client.chat.completions.create(model=model, messages=messages, tools=openai_tools)
                msg = resp.choices[0].message
                if not msg.tool_calls:
                    print(msg.content)
                    return
                messages.append(msg.model_dump(exclude_none=True))
                for tc in msg.tool_calls:
                    args = json.loads(tc.function.arguments or "{}")
                    print(f"-> calling {tc.function.name}({args})")
                    result = await session.call_tool(tc.function.name, args)
                    text_parts = [c.text for c in result.content if getattr(c, "type", "") == "text"]
                    content = "\n".join(text_parts) or "(image result returned; use inspect_controls for text data)"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": content[:12000]})


if __name__ == "__main__":
    prompt = sys.argv[1] if len(sys.argv) > 1 else "List visible windows on this PC."
    asyncio.run(main(prompt))
