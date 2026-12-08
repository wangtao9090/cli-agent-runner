"""GitHub Copilot CLI 的非交互 JSONL 协议。"""
from __future__ import annotations

from pathlib import Path

from agent_types import CliResult, LaunchSpec, Request

from .common import error_message, executable, exit_error, nonempty, output_events, read_output, token_usage, validate

display_name = "Copilot"
_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "COPILOT_GITHUB_TOKEN")


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    argv = [
        executable("copilot", "COPILOT_BIN"), "-C", str(request.cwd),
        "--output-format", "json", "--no-custom-instructions", "--disable-builtin-mcps",
        "--no-auto-update", "--no-ask-user",
    ]
    if request.mode == "read":
        argv += ["--available-tools", "view", "grep", "glob", "--allow-tool", "read"]
    elif request.mode == "write":
        argv += ["--allow-all-tools", "--disallow-temp-dir", "--sandbox"]
    else:
        argv.append("--allow-all")
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--reasoning-effort", request.effort]
    if request.session is not None:
        argv.append(f"--resume={request.session}")
    return LaunchSpec(argv, request.prompt.encode("utf-8"), _ENV_KEYS, {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    raw = read_output(job_dir / "events.jsonl")
    events = output_events(raw)
    session = answer = error = None
    terminal = None
    for event in events:
        data = event.get("data")
        data = data if isinstance(data, dict) else {}
        kind = event.get("type")
        if kind in ("session.start", "session.resume"):
            session = nonempty(data.get("sessionId")) or session
        elif kind == "assistant.message":
            if not data.get("toolRequests"):
                answer = nonempty(data.get("content")) or answer
        elif kind in ("session.error", "error"):
            error = error_message(data.get("error")) or error_message(data) or error_message(event) or error
        elif kind == "result":
            terminal = event

    usage = None
    if terminal is not None:
        session = nonempty(terminal.get("sessionId")) or session
        usage = token_usage(terminal.get("usage"))
        code = terminal.get("exitCode")
        if type(code) is int and code != 0:
            error = error_message(terminal.get("error")) or error or f"Copilot 报告任务退出码 {code}"
        elif type(code) is not int:
            error = error or "Copilot 的结束事件缺少有效退出码"
    else:
        error = error or (raw if not events and raw else None)
    if exit_code:
        error = exit_error(job_dir, exit_code, error)
    elif error is None and (terminal is None or answer is None):
        error = nonempty(read_output(job_dir / "stderr.log")) or "Copilot 没有返回完整的最终答复"
    return CliResult(answer, session, usage, error)
