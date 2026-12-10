"""Kimi Code 独立权限配置与 ACP 启动。"""
from __future__ import annotations

import os
import sys
import tempfile
import tomllib
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys, resolve_data_dir

from .common import executable, parse_result_event, validate

display_name = "Kimi Code"
CATALOG_ARGS = ("acp",)
_PROFILES = {"read": "kimi", "write": "kimi-write", "full": "kimi-full"}
_READ_TOOLS = ["Read"]
_WRITE_TOOLS = ["Read", "Write", "Edit"]
_WRITE_RULES = [{"decision": "ask", "pattern": tool} for tool in ("Write", "Edit")]
_MANAGED_ROOTS = {
    "darwin": Path("/Library/Application Support/Kimi/Code"),
    "linux": Path("/etc/kimi/code"),
}


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _initialize_config(config: Path, mode: str) -> None:
    # 用原子链接供同时启动的探测和任务读取，保留该 profile 已有登录配置。
    content = "auto_session_title = false\n"
    if mode != "full":
        tools = _WRITE_TOOLS if mode == "write" else _READ_TOOLS
        names = ", ".join(f'"{tool}"' for tool in tools)
        content += f'\n[tools]\nenabled = [{names}]\n'
    if mode == "write":
        for rule in _WRITE_RULES:
            content += f'\n[[permission.rules]]\ndecision = "ask"\npattern = "{rule["pattern"]}"\n'
    with tempfile.NamedTemporaryFile(dir=config.parent, prefix=".config-") as temp:
        temp.write(content.encode())
        temp.flush()
        try:
            os.link(temp.name, config)
        except FileExistsError:
            pass


def read_environment(cwd: Path, mode: str = "read") -> dict[str, str]:
    # Plan 只约束模型工具；本机钩子和 MCP 在模型回合之前就可能运行。
    profile = resolve_data_dir() / "profiles" / _PROFILES[mode]
    try:
        if profile.is_symlink() or profile.parent.is_symlink():
            raise AdapterError("Kimi Code 专用配置目录不能使用符号链接")
        profile.mkdir(parents=True, mode=0o700, exist_ok=True)
        config = profile / "config.toml"
        if not _present(config):
            _initialize_config(config, mode)
        if config.is_symlink() or not config.is_file():
            raise AdapterError("Kimi Code 专用配置必须是普通 TOML 文件")
        with config.open("rb") as stream:
            values = tomllib.load(stream)
        tools = values.get("tools")
        expected = _WRITE_TOOLS if mode == "write" else _READ_TOOLS
        if values.get("hooks"):
            raise AdapterError("Kimi Code 专用配置不能启用钩子")
        if mode != "full" and (not isinstance(tools, dict) or tools.get("enabled") != expected):
            raise AdapterError(f"Kimi Code 专用配置要求 [tools] enabled = {expected}")
        if mode in ("write", "full") and values.get("environments"):
            raise AdapterError("Kimi Code 专用配置不能启用远程环境")
        if mode == "write":
            permission = values.get("permission")
            if not isinstance(permission, dict) or permission.get("rules") != _WRITE_RULES:
                raise AdapterError("Kimi Code write 配置必须逐次审批 Write/Edit")
        if _present(profile / "mcp.json") or _present(profile / "plugins" / "installed.json"):
            raise AdapterError("Kimi Code 专用配置不能加载本机 MCP 或已安装插件")
        # 项目文件可位于实际 Git 根，在该根的子目录发起任务也会被加载。
        workspace = cwd.resolve()
        for directory in (workspace, *workspace.parents):
            if any(_present(directory / ".kimi-code" / name) for name in ("mcp.json", "local.toml")):
                raise AdapterError("Kimi Code 任务不能加载项目 MCP 或本地权限配置")
        managed = _MANAGED_ROOTS.get(sys.platform)
        if managed is not None and (
            any(_present(managed / name) for name in ("config.toml", "mcp.json"))
            or mode == "write" and _present(managed / "policy.toml")
            or any((managed / "plugins").glob("*"))
            or any((managed / "config.d").glob("*.toml"))
        ):
            raise AdapterError("Kimi Code 任务无法隔离本机组织级插件或配置")
    except (OSError, ValueError) as error:
        if isinstance(error, AdapterError):
            raise
        raise AdapterError("无法读取 Kimi Code 专用配置") from None
    return {"KIMI_CODE_HOME": str(profile), "KIMI_DISABLE_TELEMETRY": "1", "KIMI_CODE_WATCH": "false"}


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    binary = executable("kimi", "KIMI_BIN")
    worker = Path(__file__).with_name("kimi_acp.py").resolve()
    argv = [sys.executable, str(worker), binary]
    for flag, value in (("--model", request.model), ("--effort", request.effort), ("--session", request.session)):
        if value is not None:
            argv.extend((flag, value))
    if request.mode != "read":
        argv.extend(("--mode", request.mode))
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("kimi"), read_environment(request.cwd, request.mode))


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name)
