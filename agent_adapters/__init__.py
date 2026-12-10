"""固定的 CLI 适配器注册表。"""
from __future__ import annotations

from importlib import import_module
from typing import cast

from agent_types import Adapter, AdapterError

# 这些适配器尚待真实账号验收，支持显式 read 或 write。
ACCOUNT_UNTESTED = {
    "qwen": "Qwen Code",
    "kimi": "Kimi Code",
    "trae": "TRAE CLI",
    "opencode": "OpenCode",
    "kiro": "Kiro CLI",
    "grok": "Grok Build",
    "deepseek": "DeepSeek Harness",
}

DISPLAY_NAMES = {
    "codex": "Codex",
    "copilot": "Copilot",
    "antigravity": "Antigravity",
    "doubao": "豆包",
    "claude": "Claude Code",
    "codebuddy": "CodeBuddy",
    **ACCOUNT_UNTESTED,
}
CLI_NAMES = tuple(DISPLAY_NAMES)


def get_adapter(cli: str) -> Adapter:
    if cli not in DISPLAY_NAMES:
        raise AdapterError(f"不支持 CLI {cli!r}，可选：{', '.join(CLI_NAMES)}")
    return cast(Adapter, import_module(f".{cli}", __name__))
