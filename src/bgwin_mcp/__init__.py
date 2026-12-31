# -*- coding: utf-8 -*-
"""bgwin-mcp — Background-first Windows GUI automation MCP server for AI agents."""
from .core import BackgroundDesktop, list_windows, capture_window, som_screenshot, uia_list_controls

__version__ = "0.2.0"
__all__ = ["BackgroundDesktop", "list_windows", "capture_window", "som_screenshot", "uia_list_controls", "__version__"]
