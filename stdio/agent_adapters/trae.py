"""TRAE CLI 2.0 的非交互任务与续聊。"""
from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

from agent_types import CliResult, LaunchSpec, Request
from cli_env import provider_env_keys

from . import codex
from .common import executable, validate

display_name = "TRAE CLI"


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    argv = [executable("traecli", "TRAE_BIN"), "exec"]
    if request.session is not None:
        argv.append("resume")
    # 禁用项目级配置与扩展，避免子目录继承已保存的父项目目录信任。
    projects = ", ".join(
        f'{json.dumps(str(path), ensure_ascii=False)} = {{ trust_level = "untrusted" }}'
        for path in (request.cwd, *request.cwd.parents)
    )
    argv += [
        "--json", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check",
        "-c", "projects={" + projects + "}",
        "-c", "mcp_servers={}", "--disable", "hooks", "--disable", "plugins",
    ]
    if request.mode == "full":
        argv.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        sandbox, preset = ("workspace-write", ":workspace") if request.mode == "write" else ("read-only", ":read-only")
        argv += ["-c", 'approval_policy="never"', "-c", f'default_permissions="{preset}"',
                 "-c", f'sandbox_mode="{sandbox}"']
        if request.session is None:
            argv += ["--sandbox", sandbox]
    if request.session is None:
        argv += ["--color", "never"]
    if request.model is not None:
        argv += ["-c", f"model={json.dumps(request.model, ensure_ascii=False)}"]
    if request.effort is not None:
        argv += ["-c", f"model_reasoning_effort={json.dumps(request.effort)}"]
    if request.session is not None:
        argv.append(request.session)
    argv.append("-")
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("trae"), {"NO_COLOR": "1"})


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    # 2.0 使用同一套 thread / turn / item JSONL 事件。
    result = codex.parse_result(job_dir, exit_code, client=display_name)
    if result.error is None and result.session_id is None:
        return replace(result, answer=None, error="TRAE CLI 没有返回可续聊的会话号")
    return result
