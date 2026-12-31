# bgwin-mcp

**Background-first Windows GUI automation MCP server — let AI agents control desktop apps without stealing your mouse or keyboard focus.**

English | [简体中文](README.zh-CN.md)

[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)](#)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20(stdio)-purple)](#)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![CI](https://github.com/KKCC66/bgwin-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/KKCC66/bgwin-mcp/actions/workflows/tests.yml)

`bgwin-mcp` is a lightweight [Model Context Protocol](https://modelcontextprotocol.io/) server that exposes **background** Windows desktop control to any MCP-compatible AI agent (Claude Code, Claude Desktop, Codex CLI, Cursor, Cline/Roo Code, Cherry Studio with DeepSeek, and more).

Unlike screenshot-and-click "computer use" tools that take over your screen:

- **🖱️ Never hijacks your mouse or cursor.** All default actions run via Windows UI Automation (UIA) patterns and window messages (`PostMessage` / `SendMessage`).
- **🪟 Works on covered, unfocused, and minimized windows.** Screenshots use `PrintWindow`, which captures a target window cleanly even while you're working on top of it.
- **🔁 Self-verifying action loop.** Every action tries multiple strategies in order (UIA Invoke / ValuePattern → Win32 messages → child windows) and verifies the outcome with an `expect` condition before reporting success.
- **🧠 Works with text-only AND vision models.**
  - Text-only models (e.g. DeepSeek-V3 / R1) inspect a compact numbered UIA control tree (`inspect_controls`) and act by control name / `automation_id`.
  - Vision models (Claude, GPT/Codex, Gemini) can also call `get_annotated_screenshot` to receive a **Set-of-Marks** image with numbered colored boxes over interactive controls.
- **🔌 Built-in verified recipes.** App-specific recipes (currently WeChat 4.x and Windows Notepad) encapsulate real-world quirks — e.g. WeChat refuses to type if the currently open chat doesn't match `expected_chat`.

---

## How it compares

| | `bgwin-mcp` | Screenshot + mouse "Computer Use" | Microsoft UFO |
|---|---|---|---|
| Uses your physical mouse / foreground focus | **No** (opt-in only) | Yes (requires exclusive screen control) | Often (focuses app window to act) |
| Screenshot of an occluded / background window | **Yes** (`PrintWindow`) | No (sees whatever is on top) | Partially |
| Works with text-only models (DeepSeek-V3, etc.) | **Yes** (UIA control tree) | Requires vision model | Mostly vision-enhanced |
| Standard MCP interface (drop into Codex / Cursor / Claude) | **Yes** | Via custom wrappers | Separate framework |
| Handles arbitrary unknown game canvases | Limited (coordinate PostMessage; vision fallback) | Yes | Limited |

`bgwin-mcp` is designed for **real-world desktop software** (messaging apps, Office dialogs, file dialogs, business/ERP software, classic Win32 apps, Qt apps exposing UIA) where reliability and non-interference matter more than artistic demos.

---

## Quick start

### Requirements
- Windows 10 or 11 (64-bit recommended)
- Python 3.10+ on PATH
- If controlling apps running **as Administrator**, run your MCP client as Administrator too (Windows UIPI blocks non-elevated apps from messaging elevated windows).

### Install

```bash
pip install git+https://github.com/KKCC66/bgwin-mcp.git
```

Or from a local clone:

```bash
git clone https://github.com/KKCC66/bgwin-mcp.git
cd bgwin-mcp
pip install -e .
```

You can now launch the server with `python -m bgwin_mcp` (or the `bgwin-mcp` console script).

---

## Configure your AI agent

> Always restart the host application after editing its MCP config.

### Claude Code / Claude Desktop / Cursor / Windsurf

Add to `mcpServers` (Claude Desktop: `claude_desktop_config.json`; Cursor: `~/.cursor/mcp.json`; Claude Code: `.mcp.json`):

```json
{
  "mcpServers": {
    "bgwin": {
      "command": "python",
      "args": ["-m", "bgwin_mcp"],
      "env": { "BGWIN_ALLOW_FOREGROUND": "0" }
    }
  }
}
```

Or with Claude Code CLI:

```powershell
claude mcp add bgwin -- python -m bgwin_mcp
```

### OpenAI Codex CLI / Codex IDE extension

Append to `~/.codex/config.toml` (see [`examples/codex-config.toml`](examples/codex-config.toml)):

```toml
[mcp_servers.bgwin]
command = "python"
args = ["-m", "bgwin_mcp"]
startup_timeout_sec = 20
tool_timeout_sec = 60
enabled = true

[mcp_servers.bgwin.env]
BGWIN_ALLOW_FOREGROUND = "0"
```

### DeepSeek (and other OpenAI-compatible models)

DeepSeek's models themselves don't "host" MCP — you connect them through an MCP-capable client/host and that host calls `bgwin-mcp` as tools:

- **Cherry Studio** (easiest GUI path for DeepSeek):
  1. Add your DeepSeek API key under Settings → Model Providers.
  2. Go to **MCP Servers → Add Server**: Type `stdio`, Command `python`, Args `-m bgwin_mcp`, Environment variable `BGWIN_ALLOW_FOREGROUND=0`.
  3. In a chat with a tool-calling-capable DeepSeek model, enable the `bgwin` server in the MCP toolbar and prompt normally.
- **VS Code (Cline / Roo Code / Continue)** or **Cursor using DeepSeek API**: add the same `mcpServers.bgwin` block shown above to the extension's MCP settings JSON.
- **Any Python script using DeepSeek's official SDK + `mcp` client**: connect via `mcp.client.stdio` to `python -m bgwin_mcp` and pass `session.list_tools()` schemas into DeepSeek's `tools` parameter (see [examples/deepseek_tool_loop.py](examples/deepseek_tool_loop.py)).

### Does it work with non-multimodal models?

Yes. By default tools return JSON text. Calling `get_agent_guide()` teaches models the loop:

1. `list_windows` → find `hwnd`
2. `inspect_controls(hwnd)` → text list of controls (`name`, `aid`, `type`)
3. `act(hwnd, action="set_text", ...)` or `act(hwnd, action="invoke", ...)` → verified action
4. `get_screenshot` / `get_annotated_screenshot` is only needed for visual inspection.

---

## Tools exposed over MCP

| Tool | What it does |
|---|---|
| `get_agent_guide` | Returns recommended workflow and rules (models should call this once per session). |
| `list_windows` | Lists visible top-level windows with `hwnd`, `pid`, `exe`, `class`, `rect`, `minimized`, `topmost`. Filterable by `title_contains` / `exe_contains`. |
| `inspect_controls` | Compact JSON list of UIA controls inside a window (works while minimized/occluded). |
| `get_screenshot` | Window capture via `PrintWindow` (works even when covered by other windows). |
| `get_annotated_screenshot` | Set-of-Marks image with numbered boxes on interactive controls + legend JSON for vision models. |
| `act` | Verified action runner: `invoke`, `set_text`, `type_text`, `click` (screenshot coords), `key` (VK codes). Automatic strategy fallback + `expect` verification. |
| `list_recipes` / `run_recipe` | Discover and run verified app-specific recipes. |

### Built-in recipes

| Recipe | Args | Notes |
|---|---|---|
| `wechat_send_current` | `text`, optional `expected_chat` | For WeChat (Weixin) 4.x. Refuses to type if the currently open chat title does not match `expected_chat`. Sends via UIA ValuePattern + background `WM_KEYDOWN(VK_RETURN)`. |
| `notepad_set_content` | `text`, optional `append` | Sets text of an open Notepad window via UIA ValuePattern. |
| `notepad_save_to` | `path`, optional `overwrite` | Attempts Save As via background chord; reports a clear error if a Notepad build ignores unfocused chords. |

### Adding your own recipes

Create a module exposing `fn(desktop, hwnd, **kwargs) -> dict` and register it:

```python
from bgwin_mcp.core import BackgroundDesktop

d = BackgroundDesktop()

def my_erp_export(desktop: BackgroundDesktop, hwnd: int, out_path: str) -> dict:
    r = desktop.run(hwnd, "invoke", target={"name": "导出", "type": "Button"},
                    expect={"kind": "title_contains", "value": "导出"})
    # ... more steps ...
    return r

d.register_recipe("my_erp_export", my_erp_export)
```

---

## Safety model & environment variables

| Variable | Default | Meaning |
|---|---|---|
| `BGWIN_ALLOW_FOREGROUND` | `0` (hard-locked off) | Hard switch for physical mouse / foreground-window control. When `0`, even `allow_foreground=True` inside a tool call is rejected. Only set `BGWIN_ALLOW_FOREGROUND=1` if you explicitly want the agent to be able to take over your physical mouse and focus. |
| `BGWIN_EVIDENCE_DIR` | `%TEMP%\bgwin-mcp\evidence` | Directory where before/after screenshots of actions are stored for debugging. |

- **UIPI boundary:** Non-elevated `bgwin-mcp` cannot send input to elevated (Administrator) apps. This is a Windows security feature, not a bug.
- **Sensitive window filter:** By default `bgwin-mcp` hides and blocks screenshots/inspection of windows whose titles contain password, credential, or online-banking keywords (and UIA password fields have `IsPassword` redacted). Extend your own blocked keywords via `BGWIN_EXTRA_SENSITIVE_TITLES` (semicolon-separated).
- **Ephemeral evidence & bounded paths:** Evidence screenshots (`BGWIN_EVIDENCE_DIR`, default `%TEMP%\bgwin-mcp\evidence`) auto-prune (older than 1 hour and capped at 50 files by default; tune with `BGWIN_EVIDENCE_TTL_SEC` and `BGWIN_EVIDENCE_MAX_FILES`). Custom `save_path` arguments are restricted to the evidence directory to prevent overwriting arbitrary files.
- **Your cloud LLM sees tool outputs:** `bgwin-mcp` itself never makes network connections (stdio only), but **whatever text or screenshots your AI agent retrieves from a window are sent to your LLM provider** (OpenAI, DeepSeek, Anthropic, etc.). Avoid running agents while private banking or personal windows are open, and review what you ask the agent to read.
- **Prompt injection is a model-level risk:** Text inside chat messages or web pages can contain malicious instructions trying to trick the model. Only let agents act on your explicit instructions, and use recipe safety checks (`expected_chat`).
- **No hidden persistence, no network server by default:** MCP uses `stdio` locally on your machine. Nothing listens on a TCP port.

## Contributing

Recipes, compatibility reports (which apps work/ignore PostMessage), and UIA selector improvements are especially welcome. Run tests with:

```bash
pip install -e .[dev]
pytest -q
```

## License

MIT — see [LICENSE](LICENSE).
