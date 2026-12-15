"""OpenCode 2 的独立配置进程及逐行 JSON 结果。"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from .common import error_message, executable, exit_error, nonempty, output_events, read_output, token_usage, validate

display_name = "OpenCode"
_AGENTS = {
    "read": "cli-agent-runner-reader",
    "write": "cli-agent-runner-writer",
    "full": "cli-agent-runner-full",
}


def _rule(action: str, resource: str, effect: str) -> dict[str, str]:
    return {"action": action, "resource": resource, "effect": effect}


def read_environment(config_home: Path) -> dict[str, str]:
    return _environment(config_home, "read")


def _environment(config_home: Path, mode: str) -> dict[str, str]:
    config = config_home / "opencode" / "opencode.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    agent = _AGENTS[mode]
    allowed = ["read", "glob", "grep"]
    denied = ["subagent", "execute"]
    if mode != "read":
        allowed.append("edit")
    else:
        denied.append("edit")
    host_actions = ("shell", "external_directory", "webfetch", "websearch")
    if mode == "full":
        allowed.extend(host_actions)
    else:
        denied.extend(host_actions)
    permissions = [
        _rule("*", "*", "deny"),
        *(_rule(tool, "*", "allow") for tool in allowed),
    ]
    policies = [
        _rule("mcp.use", "*", "deny"),
        _rule("plugin.use", "*", "deny"),
        _rule("skill.use", "*", "deny"),
        *(_rule("tool.use", f"{tool}:*", "deny") for tool in denied),
    ]
    if mode != "full":
        permissions.append(_rule("external_directory", "*", "deny"))
        policies.append(_rule("websearch.use", "*", "deny"))
    settings = {
        "default_agent": agent,
        "agents": {agent: {"mode": "primary", "permissions": permissions}},
        "permissions": permissions,
        "policies": policies,
        "snapshots": False,
        "automations": False,
        "formatter": False,
        "share": "disabled",
        "update": "disable",
    }
    if mode != "read":
        # Worktree Remove 也使用 edit 授权，保留对原生会话和工作树管理工具的限制。
        settings["plugins"] = ["-opencode.tools"]
    config.write_text(json.dumps(settings), encoding="utf-8")
    # 单独的配置根目录不替换本机认证和会话所在的数据目录。
    return {
        "XDG_CONFIG_HOME": str(config_home),
        "OPENCODE_CONFIG": str(config),
        "OPENCODE_DISABLE_PROJECT_CONFIG": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE": "1",
        "OPENCODE_DISABLE_CLAUDE_CODE_PROMPT": "1",
        "OPENCODE_DISABLE_AUTOUPDATE": "1",
    }


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if "\0" in request.prompt:
        raise AdapterError("OpenCode 的任务书参数不能包含 NUL")
    if request.model is not None and not request.model.partition("/")[2]:
        raise AdapterError("OpenCode 的模型需使用 provider/model 格式")
    if request.effort is not None and request.model is None:
        raise AdapterError("OpenCode 的推理变体需要同时指定 provider/model")

    binary = executable("opencode", "OPENCODE_BIN")
    argv = [binary, "run", "--standalone", "--format", "json", "--agent", _AGENTS[request.mode]]
    if request.model is not None:
        selector = request.model
        if request.effort is not None:
            selector += f"#{request.effort}"
        argv += ["--model", selector]
    if request.session is not None:
        argv += ["--session", request.session]
    argv += ["--", request.prompt]
    if request.session is not None:
        worker = Path(__file__).with_name("opencode_resume.py").resolve()
        argv = [sys.executable, str(worker), request.session, *argv]
    return LaunchSpec(argv, None, provider_env_keys("opencode"), _environment(job_dir / "opencode-config", request.mode))


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    raw = read_output(job_dir / "events.jsonl")
    session = None
    error = None
    answer_parts: list[str] = []
    last_message = None
    counts: dict[str, int] = {}
    reason = None
    for event in output_events(raw):
        event_type = event.get("type")
        if event_type not in ("step_start", "step_finish", "text", "error", "tool_use"):
            continue
        part = event.get("part")
        if not isinstance(part, dict):
            part = {}
        event_session = nonempty(event.get("sessionID")) or nonempty(part.get("sessionID"))
        if event_session is not None and session is not None and event_session != session:
            return CliResult(error="OpenCode 输出混入多个会话")
        session = event_session or session
        if event_type == "error":
            detail = event.get("error")
            if isinstance(detail, dict):
                nested = detail.get("data")
                error = error_message(nested) or error_message(detail) or nonempty(detail.get("name"))
            else:
                error = error_message(detail)
            error = error or "OpenCode 报告任务失败"
        elif event_type == "text" and isinstance(part.get("text"), str):
            message = nonempty(part.get("messageID"))
            if message is not None and last_message is not None and message != last_message:
                answer_parts.clear()
            last_message = message or last_message
            answer_parts.append(part["text"])
        elif event_type == "step_finish":
            reason = nonempty(part.get("reason"))
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                for k, v in (token_usage(tokens.get("cache")) or {}).items():
                    if k in ("read", "write"):
                        counts["cache_" + k] = counts.get("cache_" + k, 0) + v
            for name, count in (token_usage(tokens) or {}).items():
                counts[name] = counts.get(name, 0) + count
    if exit_code:
        error = exit_error(job_dir, exit_code, error)
    elif error is None and reason in ("length", "content-filter", "error", "refusal", "cancelled", "canceled"):
        error = f"OpenCode 未完成回合（{reason}）"
    answer = nonempty("\n".join(answer_parts))
    if error is None and (answer is None or session is None):
        error = nonempty(read_output(job_dir / "stderr.log")) or "OpenCode 没有返回答复或会话号"
    return CliResult(answer if not error else None, session, counts or None, error)
