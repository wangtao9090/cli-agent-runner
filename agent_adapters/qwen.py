"""Qwen Code 的非交互只读派发和模型选项。"""
from __future__ import annotations

from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "Qwen Code"

# 安全模式隔离本机和项目的扩展配置；CLI Plan 模式和命令行工具排除项仍然生效。
_BLOCKED_TOOLS = (
    "shell", "run_shell_command", "write_file", "edit", "replace", "notebook_edit", "apply_patch",
    "agent", "workflow", "exec", "tool_call", "tool_search", "exit_plan_mode",
)
_SAFE_ARGS = ("--safe-mode", "--approval-mode", "plan", "--exclude-tools", ",".join(_BLOCKED_TOOLS))
CATALOG_ARGS = (*_SAFE_ARGS, "--acp")


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.mode != "read":
        raise AdapterError("Qwen Code 目前仅支持 read；写入权限还未实测")
    if request.effort is not None:
        raise AdapterError("Qwen Code 的无头命令未公开逐次推理强度参数，请从 CLI 配置模型的默认强度")
    argv = [executable("qwen", "QWEN_BIN"), *_SAFE_ARGS, "--input-format", "text", "--output-format", "stream-json"]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.session is not None:
        argv += ["--resume", request.session]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("qwen"), {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name)
