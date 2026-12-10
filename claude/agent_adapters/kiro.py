"""Kiro CLI 3.9+ 的独立原生权限配置和 ACP 启动。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys, resolve_data_dir

from .common import executable, parse_result_event, validate
from .native_profile import ensure_policy

display_name = "Kiro CLI"

_PROFILES = {"read": "kiro", "write": "kiro-write", "full": "kiro-full"}
_DENIED = (
    "shell", "web_fetch", "web_search", "mcp", "subagent",
    "skill", "power", "context", "diagnostics", "sandbox_network",
)


def profile_home(mode: str = "read") -> Path:
    return resolve_data_dir() / "profiles" / _PROFILES[mode]


def read_environment(mode: str = "read") -> dict[str, str]:
    home = profile_home(mode)
    if home.is_symlink() or home.parent.is_symlink():
        raise AdapterError("Kiro CLI 的 Runner 专用配置目录不能使用符号链接")
    # JSON 是 YAML 的子集。full 的 allow-all 来自当次 ACP 会话。
    rules = []
    if mode != "full":
        write_boundary = {"capability": "fs_write", "effect": "deny"}
        rules = [write_boundary, *({"capability": capability, "effect": "deny"} for capability in _DENIED)]
        if mode == "write":
            write_boundary["exclude"] = ["./**"]
            rules.append({"capability": "fs_write", "effect": "allow", "match": ["./**"]})
    else:
        # 对应独立 profile 的原生默认。项目或组织策略仍能启用沙箱。
        ensure_policy(home, "settings/sandbox.json", b'{"enabled": false}\n', display_name)
    ensure_policy(home, "settings/permissions.yaml", json.dumps({"rules": rules}, indent=2).encode() + b"\n", display_name)
    ensure_policy(home, "settings/cli.json", b'{"chat.enableAutoAgentUpgrade": false}\n', display_name)
    # 工作区标为不可信；另外拒绝专用配置中的全局 MCP 启动入口。
    mcp_file = home / "settings" / "mcp.json"
    if mcp_file.is_symlink():
        raise AdapterError("Kiro CLI 的 Runner 专用配置不能链接全局 MCP 设置")
    if mcp_file.exists():
        try:
            config = json.loads(mcp_file.read_text())
        except (OSError, ValueError):
            raise AdapterError("无法验证 Kiro CLI 的全局 MCP 设置为空") from None
        if config not in ({}, {"mcpServers": {}}):
            raise AdapterError("Kiro CLI 的 Runner 专用配置不能启用全局 MCP 服务")
    return {"KIRO_HOME": str(home)}


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    binary = executable("kiro-cli", "KIRO_BIN")
    worker = Path(__file__).with_name("kiro_acp.py").resolve()
    argv = [sys.executable, str(worker), binary]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--session", request.session]
    if request.mode != "read":
        argv += ["--mode", request.mode]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("kiro"), read_environment(request.mode))


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name)
