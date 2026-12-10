"""Qwen Code 的非交互派发和模型选项。"""
from __future__ import annotations

import sys
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "Qwen Code"

# 安全模式隔离自定义扩展，受限档额外禁用通用 shell 和内建子代理。
_BLOCKED_EXECUTION_TOOLS = (
    "shell", "run_shell_command",
    "agent", "workflow", "exec", "tool_call", "tool_search", "exit_plan_mode",
)
_BLOCKED_EDIT_TOOLS = ("write_file", "edit", "replace", "notebook_edit", "apply_patch")
_READ_ARGS = (
    "--safe-mode", "--approval-mode", "plan", "--exclude-tools",
    ",".join((*_BLOCKED_EXECUTION_TOOLS, *_BLOCKED_EDIT_TOOLS)),
)
CATALOG_ARGS = (*_READ_ARGS, "--acp")


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.effort is not None:
        raise AdapterError("Qwen Code 的无头命令未公开逐次推理强度参数，请从 CLI 配置模型的默认强度")
    argv = [executable("qwen", "QWEN_BIN"), "--input-format", "text", "--output-format", "stream-json"]
    env = {}
    if request.mode == "read":
        argv.extend(_READ_ARGS)
    elif request.mode == "write":
        argv.extend(("--safe-mode", "--approval-mode", "auto-edit", "--exclude-tools",
                     ",".join(_BLOCKED_EXECUTION_TOOLS), "--sandbox"))
        # 环境值优先于 CLI 标志，明确选用 macOS 原生沙箱并固定内置配置。
        if sys.platform == "darwin":
            env.update(QWEN_SANDBOX="sandbox-exec", SEATBELT_PROFILE="permissive-open")
    else:
        argv.extend(("--safe-mode", "--approval-mode", "yolo"))
        env["QWEN_SANDBOX"] = "false"
    if request.model is not None:
        argv += ["--model", request.model]
    if request.session is not None:
        argv += ["--resume", request.session]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("qwen"), env)


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name)
