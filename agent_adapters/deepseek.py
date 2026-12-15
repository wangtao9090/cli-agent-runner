"""DeepSeek Harness headless 的普通版权限适配。"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

from agent_types import AdapterError, CliResult, LaunchSpec, Request
from cli_env import normalized_path, provider_env_keys, resolve_data_dir

from .common import error_message, executable, exit_error, nonempty, token_usage, validate
from .native_profile import ensure_policy

display_name = "DeepSeek Harness"

_PROFILE_PATH = "profiles/headless"
_PROFILES = {
    "read": ("deepseek", "read-only"),
    "write": ("deepseek-write", "workspace-write"),
    "full": ("deepseek-full", "danger-full-access"),
}
_MANIFEST = {
    "name": "dsh-profile-headless",
    "private": True,
    "dependencies": {},
    "dsh": {"profile": {"bundles": ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless"]}},
}
_DISABLED_ROWS = (
    "agent-instructions", "skill", "skill-filesystem", "tool-skill", "upstream-skills",
    "plugin-manager", "plugin-package-inventory-deepseek", "tool-plugin-manager", "hmr",
    "config-editor", "settings", "mcp-resources",
    "session-log-deepseek", "session-telemetry-otel", "session-title-llm",
    "tool-bash", "tool-pwsh", "tool-jobs", "tool-subagent", "tool-subagent-control",
    "tool-subagent-fork", "tool-agent-team", "tool-workflow", "workflow-ptc", "ptc-runtime",
    "tool-goal", "goal-round-driver", "tool-todo",
    "tool-web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http",
)
_FULL_TOOL_ROWS = {"tool-bash", "tool-pwsh", "tool-web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http"}
_INTERMEDIATE_EVENTS = {"status", "text", "thinking", "tool_call", "tool_result"}


def _json_bytes(data: object) -> bytes:
    return (json.dumps(data, indent=2) + "\n").encode("utf-8")


def _present(path: Path) -> bool:
    return path.exists() or path.is_symlink()


def _check_profile_root(path: Path) -> None:
    # dsh 每次启动都会重写 cordis.yml。已有文件必须只属于这个专用目录。
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise AdapterError("DeepSeek Harness 专用 cordis.yml 必须是无其他链接的普通文件")


def _managed_environment(cwd: Path, profile_name: str, permission: str) -> tuple[dict[str, str], Path]:
    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        raise AdapterError("请在启动 CLI Agent Runner 的环境中设置 DEEPSEEK_API_KEY")

    home = resolve_data_dir() / "profiles" / profile_name
    profile = home / _PROFILE_PATH
    agents_home = home / "agents"
    overlay = home / f"runner-{permission}.json"
    edit = permission != "read-only"
    full = permission == "danger-full-access"
    try:
        # headless 在权限初始化前会加载当前目录和 DSH_HOME 的 dotenv。
        if _present(cwd / ".env") or _present(home / ".env"):
            raise AdapterError("DeepSeek Harness 任务不能加载工作目录或专用目录中的 .env")
        protected = (home.parent, home, profile.parent, profile, agents_home)
        if any(path.is_symlink() for path in protected):
            raise AdapterError("DeepSeek Harness 专用配置不能使用符号链接")
        _check_profile_root(profile / "cordis.yml")
        if any(_present(path) for path in (home / "cordis.patch.yml", home / "node_modules", profile / "node_modules")):
            raise AdapterError("DeepSeek Harness 专用配置不能加载额外的配置层或本机插件")
        # 各档配置与持久会话独立，沿用已有受限档的目录和策略。
        ensure_policy(home, f"{_PROFILE_PATH}/package.json", _json_bytes(_MANIFEST), display_name)
        ensure_policy(home, f"{_PROFILE_PATH}/cordis.patch.yml", b"[]\n", display_name)
        rows = [
            *({"id": name, "disabled": True} for name in _DISABLED_ROWS if not full or name not in _FULL_TOOL_ROWS),
            {"id": "tool-fs", "config": {"readImage": full, "write": edit, "edit": edit, "applyPatch": edit}},
        ]
        ensure_policy(home, overlay.name, _json_bytes(rows), display_name)
    except OSError:
        raise AdapterError("无法准备 DeepSeek Harness 专用权限配置") from None
    return {
        "DSH_HOME": str(home),
        "DSH_AGENTS_HOME": str(agents_home),
        "DSH_PERMISSION_MODE": permission,
        "DSH_TELEMETRY_DISABLED": "1",
        # dsh 的 shebang 用 PATH 解析 Node。切换工作目录后仍只查绝对路径。
        "PATH": os.pathsep.join(path for path in normalized_path().split(os.pathsep) if os.path.isabs(path)),
    }, overlay


def build_launch(request: Request, job_dir: Path) -> LaunchSpec:
    validate(request)
    if request.model is not None or request.effort is not None:
        raise AdapterError("DeepSeek Harness headless 使用原生配置的模型和推理强度，不能在派发时指定")
    binary = executable("dsh", "DSH_BIN")
    profile, permission = _PROFILES[request.mode]
    env, overlay = _managed_environment(request.cwd, profile, permission)
    argv = [binary, "--profile", "headless", "--patch", str(overlay), "--json",
            "--permission-mode", permission, "--approval-policy", "never"]
    if request.session is not None:
        argv.extend(("--session-id", request.session))
    argv.append("-")
    return LaunchSpec(argv, request.prompt.encode("utf-8"), provider_env_keys("deepseek"), env)


def _parse_events(path: Path) -> list[dict]:
    events = []
    # JSON 字符串允许 U+2028 和 U+2029。仅由实际换行符划分原生事件。
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            event = json.loads(line)
            if not isinstance(event, dict) or not isinstance(event.get("type"), str):
                raise ValueError("事件格式不符合 headless NDJSON")
            events.append(event)
    return events


def parse_result(job_dir: Path, exit_code: int) -> CliResult:
    try:
        events = _parse_events(job_dir / "events.jsonl")
    except (OSError, ValueError, RecursionError):
        events = []

    cli_error = next(
        (message for event in events if event["type"] == "error" and (message := error_message(event.get("message")))),
        None,
    )
    initial = events[0] if events and events[0]["type"] == "session" else {}
    final = events[-1] if events and events[-1]["type"] == "final" else {}
    reason = final.get("reason")
    detail = cli_error or (error_message(reason.get("error")) if isinstance(reason, dict) else None)
    if exit_code:
        return CliResult(error=exit_error(job_dir, exit_code, detail))
    if not initial or not final or any(event["type"] not in _INTERMEDIATE_EVENTS for event in events[1:-1]):
        return CliResult(error=detail or "DeepSeek Harness 没有返回完整的原生会话和最终事件")
    session = initial.get("sessionId")
    if not nonempty(session) or session != session.strip() or session != final.get("sessionId"):
        return CliResult(error="DeepSeek Harness 原生会话号不一致或缺失")
    if not isinstance(reason, dict) or reason.get("kind") != "completed":
        return CliResult(error=detail or "DeepSeek Harness 的最终事件未确认任务完成")
    answer = final.get("text")
    if not nonempty(answer):
        return CliResult(error="DeepSeek Harness 没有返回最终答复")
    return CliResult(answer=answer, session_id=session, usage=token_usage(final.get("usage")))
