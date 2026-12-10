"""Grok Build 的非交互任务及 JSON 回执。"""
from __future__ import annotations

from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import provider_env_keys, resolve_data_dir

from .common import error_message, executable, exit_error, nonempty, output_events, read_output, token_usage, validate
from .native_profile import ensure_policy

display_name = "Grok Build"


def profile_home() -> Path:
    return resolve_data_dir() / "profiles" / "grok"


def read_environment() -> dict[str, str]:
    return _environment("read")


def _environment(mode: str) -> dict[str, str]:
    home = profile_home()
    # Grok 的 native policy 在启动 MCP 服务之前生效，也阻止普通 hook。
    ensure_policy(home, "managed_config.toml", (
        b"allow_managed_hooks_only = true\n"
        b"allow_managed_mcp_servers_only = true\n"
        b"allowed_mcp_servers = []\n"
        b"plugin_auto_update = false\n"
        b"strict_known_marketplaces = []\n"
    ), display_name)
    env = {
        "GROK_HOME": str(home),
        "GROK_MANAGED_MCPS_ENABLED": "0",
        "GROK_MANAGED_MCP_GATEWAY_TOOLS_ENABLED": "0",
        "GROK_MEMORY": "0",
        "GROK_DISABLE_AUTOUPDATER": "1",
        "GROK_SANDBOX_AUTO_ALLOW_BASH": "0",
        "GROK_WEB_FETCH": "1" if mode == "full" else "0",
        "GROK_WRITE_FILE": "0" if mode == "read" else "1",
        "GROK_LSP_TOOLS": "0",
        "GROK_GOAL": "0",
    }
    for family in ("CURSOR", "CLAUDE"):
        for kind in ("SKILLS", "RULES", "AGENTS", "MCPS", "HOOKS"):
            env[f"GROK_{family}_{kind}_ENABLED"] = "0"
    return env


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if "\0" in request.prompt:
        raise AdapterError("Grok Build 的任务书参数不能包含 NUL")
    argv = [
        executable("grok", "GROK_BIN"), "--no-auto-update",
        "--deny", "MCPTool", "--no-subagents", "--verbatim", "--output-format", "json",
    ]
    if request.mode == "full":
        argv += ["--sandbox", "off", "--always-approve"]
    else:
        write = request.mode == "write"
        sandbox = "workspace" if write else "read-only"
        # 原生 search_replace 可以修改已有文件，也可以创建新文件。
        tools = "read_file,grep,list_dir,search_replace" if write else "read_file,grep,list_dir"
        edit_policy = "--allow" if write else "--deny"
        argv += [
            "--sandbox", sandbox, "--tools", tools, "--disallowed-tools", "Agent,search_tool,use_tool",
            "--deny", "Bash", edit_policy, "Edit", edit_policy, "Write",
            "--deny", "WebFetch", "--deny", "WebSearch", "--disable-web-search",
        ]
    if request.model is not None:
        argv += ["--model", request.model]
    if request.effort is not None:
        argv += ["--effort", request.effort]
    if request.session is not None:
        argv += ["--resume", request.session]
    argv.append(f"--single={request.prompt}")
    return LaunchSpec(argv, None, provider_env_keys("grok"), _environment(request.mode))


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    payload: dict = {}
    for event in output_events(read_output(job_dir / "events.jsonl")):
        if event.get("type") == "error" or "stopReason" in event or "error" in event or "sessionId" in event:
            payload = event
    session = nonempty(payload.get("sessionId"))
    answer = nonempty(payload.get("text"))
    usage = token_usage(payload.get("usage"))
    error = error_message(payload.get("error"))
    if payload.get("type") == "error":
        error = error or nonempty(payload.get("message")) or "Grok Build 报告任务失败"
    if exit_code:
        error = exit_error(job_dir, exit_code, error or nonempty(payload.get("message")))
    elif not error:
        reason = nonempty(payload.get("stopReason"))
        if reason is not None and reason != "end_turn":
            error = f"Grok Build 未完成回合（{reason}）"
        elif reason is None or answer is None or session is None:
            error = nonempty(read_output(job_dir / "stderr.log")) or "Grok Build 没有返回完整答复或会话号"
    return CliResult(answer if not error else None, session, usage, error)
