"""Claude Code 的隔离启动及非交互结果。"""
from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from agent_types import CliResult, LaunchSpec, Request
from cli_env import directory_policy, provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "Claude Code"
_READ_TOOLS = "Read,Glob,Grep"
_EMPTY_MCP = '{"mcpServers":{}}'
_AUTH_ERROR = re.compile(
    r"oauth token|authentication (?:error|failed|required)|not logged in|please (?:log|sign) in|"
    r"(?:run|use) (?:claude auth login|/login)|invalid (?:api key|credentials)|"
    r"invalid_grant|unauthorized|未登录|登录失效",
    re.IGNORECASE,
)


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    argv = [
        executable("claude", "CLAUDE_BIN"), "-p", "--safe-mode", "--output-format", "json",
        "--strict-mcp-config", "--mcp-config", _EMPTY_MCP, "--permission-prompts", "none",
    ]
    if request.mode == "read":
        if directory_policy() is not None:
            argv.append("--restricted")
        argv += ["--permission-mode", "plan", "--tools", _READ_TOOLS]
    elif request.mode == "write":
        settings = {
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "autoAllowBashIfSandboxed": True,
                "allowUnsandboxedCommands": False,
            },
        }
        # Restricted 限制文件工具的工作目录，Bash 另由系统沙箱执行。
        argv += [
            "--restricted", "--permission-mode", "acceptEdits",
            "--tools", f"{_READ_TOOLS},Edit,Write,Bash", "--settings", json.dumps(settings),
        ]
    else:
        argv.append("--dangerously-skip-permissions")
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--resume", request.session]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("claude"), {"DISABLE_AUTOUPDATER": "1"})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    result = parse_result_event(job_dir, exit_code, display_name)
    if result.error and _AUTH_ERROR.search(result.error):
        return replace(
            result,
            error=f"claude 命令行登录失效，请在终端运行 `claude auth login`\n{result.error}",
        )
    return result
