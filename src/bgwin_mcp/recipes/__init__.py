# -*- coding: utf-8 -*-
"""Built-in verified app recipes for bgwin-mcp.

Recipes are Python callables with signature `fn(desktop, hwnd, **kwargs) -> dict`.
Third-party apps can be supported by registering extra recipe modules via entry points or config.
"""
from .wechat import wechat_send_current
from .notepad import notepad_set_content, notepad_save_to


def load_builtin_recipes():
    return {
        "wechat_send_current": wechat_send_current,
        "notepad_set_content": notepad_set_content,
        "notepad_save_to": notepad_save_to,
    }
