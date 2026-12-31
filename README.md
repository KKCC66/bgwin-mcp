# bgwin-mcp

**Background-first Windows GUI automation MCP server — let AI agents control desktop apps without stealing your mouse or keyboard focus.**

English | [简体中文](README.zh-CN.md)

[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11-blue)](#)
[![Protocol](https://img.shields.io/badge/protocol-MCP%20(stdio)-purple)](#)
[![License](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![PyPI version](https://img.shields.io/pypi/v/bgwin-mcp.svg)](https://pypi.org/project/bgwin-mcp/)
[![CI](https://github.com/KKCC66/bgwin-mcp/actions/workflows/tests.yml/badge.svg)](https://github.com/KKCC66/bgwin-mcp/actions/workflows/tests.yml)

`bgwin-mcp` is a lightweight [Model Context Protocol](https://modelcontextprotocol.io/) server that exposes **background** Windows desktop control to any MCP-compatible AI agent (Claude Code, Claude Desktop, Codex CLI, Cursor, Cline/Roo Code, Cherry Studio with DeepSeek, and more).

Unlike screenshot-and-click "computer use" tools that take over your screen:

- **🖱️ Never moves your physical mouse by default.** Actions run via UI Automation (UIA) patterns and Win32 window messages (`PostMessage` / `SendMessage`). Physical mouse clicks and `SetForegroundWindow` are hard-locked off unless `BGWIN_ALLOW_FOREGROUND=1` and `allow_foreground=True`.
- **🛡️ Strict background mode by default (`strict_background=True`).** Native `act()` refuses `uia_invoke`, `BM_CLICK`, and physical input that can activate windows, and reports `strict_background_violation` if focus moved anyway.
- **🌐 True background browser tools via CDP (`browser_list_tabs`, `browser_new_tab`, `browser_act`, `browser_eval`).** Browser automation never sends Win32 mouse/key messages to browser HWNDs (which trigger Chromium activation). Instead it speaks the Chrome DevTools Protocol over WebSocket — works while the browser is minimized, never focuses tabs, uses React-safe native value setters, suppresses JS `alert`/`confirm` popups, and opens new tabs with `Target.createTarget(background: true)`.
- **🪟 Background capture & focus tracking.** Window messages never need foreground focus, and screenshots use `PrintWindow` so covered windows can be captured. *Honesty note:* "no physical mouse" is distinct from "guaranteed zero focus changes" — some apps' UIA Invoke handlers activate their own window when invoked. Every result reports `fg_changed` across the entire action, and built-in recipes avoid UIA `set_focus()`.
- **🔁 Optional self-verifying action loop (`expect`).** Pass an `expect` condition to actions to get real verification (`verified: true` only when the condition passes). Without `expect`, `ok: true` only means the message was dispatched without error (`verified: false`). To avoid duplicate side effects (double-sends, repeated deletes), once a strategy executes without raising an error, expect failure triggers read-only polling rather than re-firing clicks/keys (`on_expect_failure='poll'`).
- **🧠 Works with text-only AND vision models.**
  - Text-only models (e.g. DeepSeek-V3 / R1) inspect a compact numbered UIA control tree (`inspect_controls`) and act by control name / `automation_id`.
  - Vision models (Claude, GPT/Codex, Gemini) can also call `get_annotated_screenshot` to receive a **Set-of-Marks** image with numbered colored boxes over interactive controls.
- **🔌 Built-in verified recipes.** App-specific recipes (currently WeChat 4.x and Windows Notepad) encapsulate real-world quirks — e.g. WeChat refuses to type if the currently open chat doesn't match `expected_chat`.

---

## How it compares

| | `bgwin-mcp` | Screenshot + mouse "Computer Use" | Microsoft UFO |
|---|---|---|---|
| Uses your physical mouse / foreground focus | **No** (opt-in only) | Yes (requires exclusive screen control) | Often (focuses app window to act) |
| Screenshot of an occluded / background window | **Yes** via `PrintWindow` (refuses silent screen-grab fallback; GPU-rendered Chromium may return blank, reported honestly) | No (sees whatever is on top) | Partially |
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

From PyPI:

```bash
pip install bgwin-mcp
```

From GitHub:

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
| `inspect_controls` | Dict `{controls, count, truncated}` of UIA controls (works while minimized/occluded). Each item has `name`, `aid`, `type`, `value`, `rect`, and `tree_order` (dump position — **do not** pass `tree_order` as `target.index`; use `aid`/`name` or the 0-based match index). |
| `get_screenshot` | Window capture via `PrintWindow` (works even when covered by other windows). |
| `get_annotated_screenshot` | Set-of-Marks image with numbered boxes on interactive controls + legend JSON for vision models. |
| `browser_list_tabs` | List tabs exposed over CDP (`target_id`, title, url) via pure HTTP — never focuses any window. |
| `browser_new_tab` | Open a background tab via CDP `Target.createTarget(background=True)` — never brings the browser to front. |
| `browser_launch_browser` | Launch a dedicated Edge/Chrome instance with CDP enabled (own profile dir). **`headless=True` (default)** creates NO window — guaranteed zero foreground impact; `headless=False, minimized=True` suppresses the real window to minimized via `SW_SHOWMINNOACTIVE` and reports `startup_foreground_touched` honestly. |
| `browser_snapshot` | Playwright-style compact list of interactive elements with short `ref` IDs (`e1`, `e2`, ...) + brief page text. Never exposes password values. Pass `ref` to `browser_act`. |
| `browser_act` | Full browser actions via CDP in true background: `navigate`, `snapshot`, `click` (single/double/right, **trusted `isTrusted=true` events**), `fill` (trusted input or React-safe setter), `key` (incl. chords), `press_enter`, `select` (trusted keyboard selection — `input`/`change` also `isTrusted=true`), `hover`, `upload` (never opens file dialogs), `get_info`. Preserves minimized state of browser windows (`minimized_kept`). Supports `expect_text` / `expect_url_contains` verification. |
| `browser_eval` | Evaluate JS in a tab via CDP (`returnByValue=True`, `alert`/`confirm` suppressed). Never focuses the browser. |
| `act` | Verified action runner: `invoke`, `set_text`, `type_text`, `click` (screenshot coords), `key` (VK codes). Automatic strategy fallback + `expect` verification. |
| `list_recipes` / `run_recipe` | Discover and run verified app-specific recipes. |

### Built-in recipes

| Recipe | Args | Notes |
|---|---|---|
| `wechat_send_current` | `text`, optional `expected_chat` | For WeChat (Weixin) 4.x. **Exact-match** check on `expected_chat` (ignores trailing group member count like `(8)`; `'张三'` will NOT match `'张三丰'`). Never calls `set_focus()`; sends via UIA ValuePattern + background `WM_KEYDOWN(VK_RETURN)` and never retries Enter on timeout. |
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
| `BGWIN_ALLOW_FOREGROUND` | `0` (hard-locked off) | Master switch for physical mouse / SetForegroundWindow. When `0`, even `allow_foreground=True` in tool args is refused. When `1`, a per-call `allow_foreground=False` still forbids physical input for that specific call. |
| `BGWIN_EVIDENCE_DIR` | `%TEMP%\bgwin-mcp\evidence` | Directory where before/after screenshots of actions are stored for debugging. |
| `BGWIN_ALLOW_SCREEN_GRAB` | `0` (disabled) | If `1`, `capture_window` may fall back to grabbing screen pixels when `PrintWindow` fails. **Privacy warning:** the grabbed region may contain other windows covering the target. Even when enabled, screenshot tool output explicitly warns `SCREEN GRAB` instead of claiming `PrintWindow` success. |
| `BGWIN_STRICT_BACKGROUND` | `1` (on) | Native `act()`/`run()` only uses strategies that do not call UIA Invoke, BM_CLICK, or physical input, and blocks window-message actions on browser HWNDs (guiding to CDP tools instead). Set `0` to restore legacy strategy routing. |
| `BGWIN_CDP_URLS` | `http://127.0.0.1:9222,http://127.0.0.1:9223` | Comma-separated CDP debugging endpoints probed by the `browser_*` tools. Start Edge/Chrome with `--remote-debugging-port=9222` (Chromium 136+ requires a non-default `--user-data-dir`). |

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

## Known limitations & when NOT to use this

Being explicit so you pick the right tool for your job:

- **Apps where background automation is weak or fails:**
  - **Browser HWND messages / GPU PrintWindow**: sending window messages or UIA Invoke to browser HWNDs activates them. Use the CDP `browser_*` tools for web pages (they replace a Playwright bridge whenever a CDP debugging port is available, and never focus windows); `get_screenshot` on GPU-composited windows may return blank/black (flagged in output). For desktop apps' native chrome, UIA `inspect_controls` works cleanly.
  - **Some UWP / WinUI3 builds** (e.g. newer Microsoft Store Notepad): may ignore unfocused chords like Ctrl+Shift+S sent via `PostMessage`. `notepad_save_to` reports a clear error rather than guessing.
  - **DirectX/OpenGL games, full custom canvases, and anti-automation software**: `PostMessage` and synthetic clicks are often ignored or filtered.
  - **Admin-elevated apps** when `bgwin-mcp` is running non-elevated (Windows UIPI).
- **Recipe maintenance & coverage:** Built-in recipes currently cover WeChat 4.x (Qt-based client, relying on `chat_input_field` / `chat_message_list` `automation_id`s) and Windows Notepad. A WeChat client update that renames these IDs would require updating the recipe. We encourage community recipes for other apps.
- **Non-idempotent actions:** With `expect` omitted, `ok: true` is `verified: false`. Even with `expect`, default `on_expect_failure='poll'` avoids re-firing clicks/keys, but you should always confirm target chats (`expected_chat`) and never automate high-stakes irreversible flows unattended.
- **Performance:** UIA lookups (`uia_find`) use native UIA `FindAll` property conditions instead of materializing Python wrappers for entire UI trees (faster for lookups by `automation_id` (pywinauto's `descendants()` materializes all nodes into Python first, whereas native `FindAll` filters in UIA). Reproduce exact numbers on your machine with `python benchmarks/bench_uia.py` on large Chromium/IDE trees), and `inspect_controls` returns a consistent dict `{controls: [...], count, truncated}`; `truncated` is `true` whenever either `max_items` or the 5000-node scan cap is hit. (Note: in 0.1.0–0.1.2 `inspect_controls` returned a raw list — updated to a stable dict in 0.2.0 for explicit truncation metadata.) Very deep custom UIA trees can still take hundreds of milliseconds on first query.

## Changelog

### 0.3.1
Fixes from third-party real-browser review of v0.3.0:
- Fix password plaintext leak in `browser_snapshot` `text` label when `<input type=password>` has no label (now always `<password field>`, `value` omitted).
- Fix iframe ref click coordinates: sub-frame rects are now translated to top-level viewport coordinates; hit-test understands iframe frameElement.
- Add actionability checks: refuse disabled/occluded clicks and readOnly/disabled fills; `fill` verifies the actual field value matches requested value (`verified`).
- Auto-handle JS `alert`/`confirm`/`prompt` dialogs via CDP event dispatch (`Page.javascriptDialogOpening` -> `Page.handleJavaScriptDialog`), preventing session hangs; `Page.setInterceptFileChooserDialog(True)` so native OS file pickers never pop.
- Multi-CDP endpoint routing: `target_id` searches all reachable endpoints automatically; `launch_controlled_browser` refuses an already-occupied port instead of attaching to someone else's browser.
- Fix `subprocess` import in `_find_browser_hwnds_for_url` so minimized-window tracking actually works.
- `strict_background` now blocks windows only by real browser executable names (`msedge.exe`, `chrome.exe`, ...), no longer blocking Electron apps like Claude/DeepSeek Harness that also use `Chrome_WidgetWin_1`.

### 0.3.0

### 0.3.0
- **Complete built-in CDP browser stack (replaces Playwright extension bridges when CDP is reachable):** 6 browser tools (`browser_list_tabs`, `browser_new_tab`, `browser_launch_browser`, `browser_snapshot`, `browser_act`, `browser_eval`).
  - Snapshot refs (`e1`, `e2`, ...) with password redaction; trusted `isTrusted=true` mouse/keyboard/text input via CDP `Input` domain + focus emulation (works in hidden tabs AND truly minimized browser windows without un-minimizing or focusing them).
  - React-safe fill, `<select>` selection with trusted `input`/`change`, keyboard chords, hover, file upload via `DOM.setFileInputFiles` (never opens OS file dialogs), `expect_text` / `expect_url_contains` checks.
  - `browser_launch_browser` defaults to `headless=True` (no window, zero focus impact); exception/timeout cleanup kills the entire browser process tree.
- **Strict background mode (`strict_background=True` by default)** on native `act()`/`run()`: blocks `uia_invoke`/`BM_CLICK`/physical input; blocks window-message actions on browser HWNDs and routes to CDP tools; focus tracking normalized by top-level window root (`GetAncestor GA_ROOT`).
- **Native UIA text reader fixed for pywinauto 0.6.9:** `read_uia_control_text` (ValuePattern → TextPattern → WM_GETTEXT) fixes Win11 Notepad `Document` reads that previously returned `None` via non-existent `get_value()`. `set_text` prefers `WM_SETTEXT` for native-HWND controls (zero focus transfer).
- Fixes `cls_filter` `NameError` in `uia_find` fallback; 57 automated tests passing.

### 0.2.3

### 0.2.3
- First release published to PyPI (`pip install bgwin-mcp`), via GitHub Actions OIDC Trusted Publishing.
- Includes all fixes from 0.2.2.

### 0.2.2

### 0.2.2
- Fix `NameError` when `BackgroundDesktop(verbose=True)` is used (`action`/`label` now passed into `_run_loop`).
- Fix `run_recipe(allow_foreground=False)` not explicitly forbidding physical input when `BGWIN_ALLOW_FOREGROUND=1` (outer parameter is tri-state, default `None`).
- Restore Win11 Notepad `RichEditD2DPT` class-name priority (native `cls` condition in `uia_find`) before falling back to generic Edit.
- Fix `inspect_controls` docstring (`index` → `tree_order`), deduplicate README changelog headings, make `bench_uia.py` fail loudly on lookup errors instead of timing exceptions.

### 0.2.1

### 0.2.1
- `run_recipe` only injects `allow_foreground` when the target recipe signature accepts it (user-defined recipes with simple args never raise `TypeError`), and respects explicit `args['allow_foreground']`.
- Privacy: foreground window titles in `fg_after` / `fg_windows_seen` are redacted to `<sensitive window redacted>` when they match sensitive keywords (password managers, banking).
- Reliability: focus sampler thread always cleaned up in `finally`, and started AFTER validating action parameters.
- `inspect_controls` field `index` renamed to `tree_order` (0.2.0 used `index` which collided semantically with `target.index`) and documented clearly in `get_agent_guide`.
- Consistent tuple return for `uia_list_controls(..., include_truncation_flag=True)` on sensitive windows; built-in WeChat/Notepad recipes use native `uia_find`; removed duplicate README changelog heading.

### 0.2.0
- Fix `run_recipe(..., allow_foreground=True)` raising `TypeError` (recipes now accept optional `allow_foreground`; master env lock still caps it).
- Fix `get_screenshot` success text falsely claiming PrintWindow when a screen-grab fallback ran.
- Fix `inspect_controls` `truncated` false-negative when UIA tree exceeds 5000 nodes but `out < max_items`.
- `inspect_controls` now always returns a consistent `{controls, count, truncated}` dict.
- Replace weak tests (`or True`, presence-only assertions) with strict behavioral tests; add `benchmarks/bench_uia.py` and GitHub Release/PyPI publish workflows.
- Document `BGWIN_ALLOW_SCREEN_GRAB`.

### 0.1.2

- Fix `QueryFullProcessImageNameW` DLL: it lives in `kernel32.dll` (was mistakenly on `user32`, silently falling back every time).
- Fix `list_windows(limit=...)` crash: `EnumWindows` callbacks returning `False` raised `pywintypes.error(127)` in pywin32; callbacks now always return `True` and skip appending once at limit.
- Fix MCP `allow_foreground=False` override when `BGWIN_ALLOW_FOREGROUND=1`: `False` now reaches `run` unchanged, and the server never mutates shared `_desktop.allow_foreground` state (no race conditions).
- Security: `_read_control_value` password check now fails closed; `act` and `evaluate_expect` refuse to operate on or probe values of sensitive-titled windows.
- Focus change detection: `fg_changed` now includes a background sampler that catches transient focus switches during an action and lists `fg_windows_seen`.
- `WM_COMMAND` for buttons is sent to the button's direct parent (`GetParent`) so buttons nested in GroupBox/Tab containers work.
- Full VK-to-pyautogui mapping (letters, digits, F1-F24, modifiers, navigation).
- Expose `settle`, `verify_timeout`, `on_expect_failure` on the MCP `act` tool.
- Performance: native UIA `FindAll` property-condition queries for `uia_find` / `inspect_controls`; `inspect_controls` returns `{controls, count, truncated}`.

### 0.1.1
- Fix `process_name` using non-existent `win32api.GetModuleFileNameEx` (now uses `QueryFullProcessImageNameW` + `win32process.GetModuleFileNameEx`, closes handles properly) — `exe` and `exe_contains` now work.
- Fix critical `run()` bug where failed `expect` could still return `ok: true`.
- Add `verified` field: without `expect`, `ok` only means dispatched.
- Non-idempotent safety: `on_expect_failure='poll'` (default) never re-fires side-effect messages on expect failure.
- `allow_foreground` is now tri-state (`False` explicitly overrides instance True).
- `notepad_save_to(overwrite=False)` refuses upfront if file exists.
- `capture_window` never silently grabs screen pixels (and detects/flags blank GPU captures).
- Password check fails closed (`CurrentIsPassword` error → redact value).
- WeChat `expected_chat` is exact match (member count suffix tolerated); removed `set_focus()`.
- Added 13 regression tests (26 total).

## License

MIT — see [LICENSE](LICENSE).
