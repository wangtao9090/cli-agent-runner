"""豆包 CLI 的非交互结果及权限选择。"""
from __future__ import annotations

import sys
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "豆包"


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.mode == "write":
        raise AdapterError("豆包的 write 档暂不可用：CLI 的写入权限模式无法限制工作目录外的写入")
    binary = executable("doubao", "DOUBAO_BIN")
    if request.mode == "read":
        worker = Path(__file__).with_name("doubao_acp.py").resolve()
        argv = [sys.executable, str(worker), binary]
    else:
        argv = [binary, "-C", str(request.cwd), "--output-format", "json",
                "--dangerously-bypass-approvals-and-sandbox"]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--session" if request.mode == "read" else "--resume", request.session]
    if request.mode == "full":
        argv += ["-p", "-"]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("doubao"), {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name, nested_text=True)
