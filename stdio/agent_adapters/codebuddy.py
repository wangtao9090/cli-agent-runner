"""CodeBuddy 的非交互启动、权限及最后一条结果事件。"""
from __future__ import annotations

from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "CodeBuddy"
_ENV_OVERRIDES = {"DISABLE_AUTOUPDATER": "1", "CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS": "1"}


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.mode == "write":
        raise AdapterError("CodeBuddy 的 write 档暂不可用：CLI 的编辑工具可写入工作目录之外，命令沙箱也尚未通过验收")
    argv = [
        executable("codebuddy", "CODEBUDDY_BIN"), "-p", "--output-format", "stream-json", "--verbose",
        "--setting-sources", "", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
    ]
    if request.mode == "read":
        argv += ["--permission-mode", "default", "--tools", "Read,Glob,Grep",
                 "--disallowedTools", "Bash,PowerShell,Write,Edit,NotebookEdit"]
    else:
        argv += ["--permission-mode", "bypassPermissions"]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--resume", request.session]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("codebuddy"), dict(_ENV_OVERRIDES))


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name)
