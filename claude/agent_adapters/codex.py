"""Codex 非交互任务和续聊。"""
from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path

from agent_types import CliResult, LaunchSpec, Request
from cli_env import directory_policy, provider_env_keys

from .common import error_message, executable, exit_error, model_name, nonempty, output_events, read_output, token_usage, validate

display_name = "Codex"
_SANDBOX = {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"}


def default_model() -> str | None:
    """仅读取 Codex 配置最前面的顶层 model。"""
    home = os.environ.get("CODEX_HOME", "").strip()
    root = Path(home).expanduser() if home else Path.home() / ".codex"
    try:
        with (root / "config.toml").open(encoding="utf-8") as config:
            top = []
            for line in config:
                if line.lstrip().startswith("["):
                    break
                top.append(line)
        value = nonempty(tomllib.loads("".join(top)).get("model"))
        return model_name(value) if value is not None else None
    except (OSError, UnicodeError, ValueError):
        return None


def _directory_config(cwd: Path) -> list[str]:
    # 包含父目录，避免子目录任务继承 Git 项目根保存的信任状态。
    projects = ", ".join(
        f'{json.dumps(str(path), ensure_ascii=False)} = {{ trust_level = "untrusted" }}'
        for path in (cwd, *cwd.parents)
    )
    return [
        "--strict-config", "-c", "projects={" + projects + "}", "-c", "mcp_servers={}",
        "-c", "project_doc_max_bytes=0", "-c", "allow_login_shell=false", "-c", 'web_search="disabled"',
        "--disable", "hooks", "--disable", "plugins", "--disable", "remote_plugin",
        "--disable", "shell_snapshot", "--disable", "apps",
        "--disable", "mcp_connection_sharing", "--disable", "skill_mcp_dependency_install",
    ]


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    argv = [executable("codex", "CODEX_BIN"), "exec"]
    if request.session is not None:
        argv.append("resume")
    argv += ["--ignore-user-config", "--json", "-o", str(job_dir / "last_message.txt")]
    policy = directory_policy()
    if policy:
        argv += _directory_config(request.cwd)
    if request.mode != "write":
        argv.append("--skip-git-repo-check")
    model = request.model
    if model is None and policy is None:
        model = default_model()
    if model is not None:
        argv += ["-m", model]
    if request.effort is not None:
        argv += ["-c", f'model_reasoning_effort="{request.effort}"']
    argv += ["-c", 'approval_policy="never"']
    if os.name == "nt" and not policy:
        implementation = os.environ.get("CLI_AGENT_RUNNER_WINDOWS_SANDBOX", "elevated")
        if implementation not in ("elevated", "unelevated", "mxc"):
            raise ValueError("不支持的 Windows 沙箱选项")
        argv.extend(["-c", "windows.sandbox=" + implementation, "--disable", "hooks",
                     "--disable", "plugins", "--disable", "remote_plugin"])
    sandbox = _SANDBOX[request.mode]
    if request.session is None:
        argv += ["-s", sandbox]
    else:
        argv += ["-c", f'sandbox_mode="{sandbox}"']
    env_overrides = {}
    if request.mode == "write":
        argv += ["-c", "sandbox_workspace_write.exclude_slash_tmp=true"]
        env_overrides["TMPDIR"] = str(job_dir / "tmp")
    if request.session is not None:
        argv.append(request.session)
    argv.append("-")
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("codex"), env_overrides)


def parse_result(job_dir: Path, exit_code: int, *, client: str = display_name) -> CliResult:
    events = output_events(read_output(job_dir / "events.jsonl"))
    session = answer = usage = error = None
    outcome = None
    for event in events:
        match event.get("type"):
            case "thread.started":
                session = nonempty(event.get("thread_id")) or session
            case "turn.started":
                answer = usage = error = outcome = None
            case "turn.completed" if outcome is None:
                usage = token_usage(event.get("usage"))
                outcome = "completed"
                error = None
            case "turn.failed":
                outcome = "failed"
                usage = None
                error = error_message(event.get("error")) or error or f"{client} 报告本轮失败"
            case "error":
                error = error_message(event) or error
            case "item.completed" if outcome is None:
                item = event.get("item")
                if isinstance(item, dict) and item.get("type") == "agent_message":
                    answer = nonempty(item.get("text")) or answer
    if exit_code:
        error = exit_error(job_dir, exit_code, error)
    elif outcome is None:
        error = error or nonempty(read_output(job_dir / "stderr.log")) or f"{client} 没有确认本轮完成"
    elif answer is None:
        error = error or nonempty(read_output(job_dir / "stderr.log")) or f"{client} 没有返回最终答复"
    if error:
        return CliResult(usage=usage, error=error)
    # 只在当前回合已有原生答复时使用同次执行写入的 -o 正文。
    answer = nonempty(read_output(job_dir / "last_message.txt")) or answer
    return CliResult(answer, session, usage)
