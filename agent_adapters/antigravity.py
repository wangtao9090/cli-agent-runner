"""Antigravity 的非交互结果和只读工具拒绝。"""
from __future__ import annotations

from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import error_message, executable, exit_error, nonempty, output_events, read_output, token_usage, validate

display_name = "Antigravity"


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    argv = [executable("agy", "AGY_BIN"), "--output-format", "json", "--disable-slash-commands"]
    if request.mode == "read":
        argv += ["--mode", "plan"]
    elif request.mode == "write":
        argv += ["--mode", "accept-edits", "--sandbox"]
    else:
        argv.append("--dangerously-skip-permissions")
    if request.model is not None:
        argv += ["--model", request.model]
    # 目录会将匹配的基础模型加档位解析为 CLI 实际公布的变体 ID。
    if request.effort is not None and not (request.model or "").endswith(f"-{request.effort}"):
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--conversation", request.session]
    if "\0" in request.prompt:
        raise AdapterError("Antigravity 的任务书参数不能包含 NUL")
    argv += ["-p", request.prompt]
    return LaunchSpec(argv, None, provider_env_keys("antigravity"), {})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    raw = read_output(job_dir / "events.jsonl")
    events = output_events(raw)
    payload = {}
    session = None
    for event in events:
        session = nonempty(event.get("conversation_id")) or session
        nested = event.get("result")
        if isinstance(nested, dict):
            payload = nested
        elif "status" in event or "response" in event or "denied_actions" in event:
            payload = event
    session = nonempty(payload.get("conversation_id")) or session
    answer = nonempty(payload.get("response"))
    usage = token_usage(payload.get("usage"))
    status = nonempty(payload.get("status"))
    denied = payload.get("denied_actions")
    detail = error_message(payload.get("error"))
    if exit_code:
        return CliResult(answer, session, usage, exit_error(job_dir, exit_code, detail or (raw if not events else None)))
    if status is not None and status != "SUCCESS":
        return CliResult(answer, session, usage, detail or f"Antigravity 状态为 {status}")
    if isinstance(denied, list) and denied:
        names = []
        for action in denied:
            if not isinstance(action, dict):
                continue
            name = nonempty(action.get("display_name")) or nonempty(action.get("action"))
            if name and name not in names:
                names.append(name)
        reason = f"工具权限拒绝（{'、'.join(names) or '未知工具'}）"
        return CliResult(answer, session, usage, reason, retry_reason=reason)
    if answer is None:
        detail = detail or nonempty(read_output(job_dir / "stderr.log"))
        return CliResult(None, session, usage, detail or "Antigravity 没有返回最终答复")
    return CliResult(answer, session, usage, detail)
