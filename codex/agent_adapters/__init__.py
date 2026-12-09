"""固定的 CLI 适配器注册表。"""
from __future__ import annotations

from importlib import import_module
from typing import cast

from agent_types import Adapter, AdapterError

DISPLAY_NAMES = {
    "codex": "Codex",
    "copilot": "Copilot",
    "antigravity": "Antigravity",
    "doubao": "豆包",
    "claude": "Claude Code",
    "codebuddy": "CodeBuddy",
}
CLI_NAMES = tuple(DISPLAY_NAMES)


def get_adapter(cli: str) -> Adapter:
    if cli not in DISPLAY_NAMES:
        raise AdapterError(f"不支持 CLI {cli!r}，可选：{', '.join(CLI_NAMES)}")
    return cast(Adapter, import_module(f".{cli}", __name__))
