"""豆包 CLI 的非交互结果及权限选择。"""
from __future__ import annotations

from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request

from .common import executable, parse_result_event, validate

display_name = "豆包"


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.mode == "read":
        raise AdapterError("豆包的 read 档暂不可用：CLI 的 ask_always 仍允许在工作目录内写文件和运行写入命令")
    if request.mode == "write":
        raise AdapterError("豆包的 write 档暂不可用：CLI 的写入权限模式无法限制工作目录外的写入")
    argv = [
        executable("doubao", "DOUBAO_BIN"), "-C", str(request.cwd),
        "--output-format", "json", "--dangerously-bypass-approvals-and-sandbox",
    ]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--resume", request.session]
    argv += ["-p", "-"]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), (), {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name, nested_text=True)
