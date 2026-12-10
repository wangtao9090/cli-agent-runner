"""豆包 CLI 的非交互结果及权限选择。"""
from __future__ import annotations

import sys
from pathlib import Path

from agent_types import CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import executable, parse_result_event, validate

display_name = "豆包"


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    binary = executable("doubao", "DOUBAO_BIN")
    if request.mode in ("read", "write"):
        worker = Path(__file__).with_name("doubao_acp.py").resolve()
        argv = [sys.executable, str(worker), binary]
        if request.mode == "write":
            argv.append("--allow-edits")
    else:
        argv = [binary, "-C", str(request.cwd), "--output-format", "json",
                "--dangerously-bypass-approvals-and-sandbox"]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--resume" if request.mode == "full" else "--session", request.session]
    if request.mode == "full":
        argv += ["-p", "-"]
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("doubao"), {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    return parse_result_event(job_dir, exit_code, display_name, nested_text=True)
