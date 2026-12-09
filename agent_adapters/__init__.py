"""固定的 CLI 适配器注册表。"""
from __future__ import annotations

from importlib import import_module
from typing import cast

from agent_types import Adapter, AdapterError

# 真实账号及写入边界验收后再调整这些 CLI 的档位。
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
