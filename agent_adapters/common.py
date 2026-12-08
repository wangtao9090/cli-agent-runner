"""适配器共用的参数校验和结果文件读取。"""
from __future__ import annotations

import json
import re
from pathlib import Path

import cli_env
from agent_types import AdapterError, Request

_SESSION_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
_EFFORT_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_MODEL_PATTERN = re.compile(r"[^\W_][\w .:/@+()\[\]-]{0,199}")


def executable(name: str, env_var: str) -> str:
    path = cli_env.find_bin(name, env_var)
    if path is None:
        raise AdapterError(f"找不到 {name} 命令，请安装 CLI 或用 {env_var} 指定路径")
    return str(Path(path).absolute())


def model_name(value: str) -> str:
    if not isinstance(value, str) or not _MODEL_PATTERN.fullmatch(value) or value != value.strip():
        raise AdapterError("模型名格式不合法，须以字母或数字开头且不超过 200 个字符")
    return value


def validate(request: Request) -> None:
    if request.mode not in ("read", "write", "full"):
        raise AdapterError(f"模式 {request.mode!r} 不合法，可选：read, write, full")
    if request.model is not None:
        model_name(request.model)
    if request.effort is not None and (
        not isinstance(request.effort, str) or not _EFFORT_PATTERN.fullmatch(request.effort)
    ):
        raise AdapterError("推理强度格式不合法")
    if request.session is not None and (
        not isinstance(request.session, str) or not _SESSION_PATTERN.fullmatch(request.session)
    ):
        raise AdapterError("会话号格式不合法")


def read_output(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def output_events(raw: str) -> list[dict]:
    """识别单个 JSON 对象、事件数组或逐行输出。"""
    try:
        decoded = json.loads(raw)
    except ValueError:
        decoded = None
    if isinstance(decoded, dict):
        return [decoded]
    if isinstance(decoded, list):
        return [item for item in decoded if isinstance(item, dict)]
    events = []
    for line in raw.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def nonempty(value: object) -> str | None:
    return value.strip() if isinstance(value, str) and value.strip() else None


def error_message(value: object) -> str | None:
    if isinstance(value, dict):
        return nonempty(value.get("message")) or nonempty(value.get("error"))
    return nonempty(value)


def token_usage(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    counts = {key: count for key, count in value.items() if type(count) is int and count >= 0}
    return counts or None


def exit_error(job_dir: Path, exit_code: int, detail: str | None = None) -> str:
    detail = detail or nonempty(read_output(job_dir / "stderr.log"))
    return f"CLI 退出码 {exit_code}，{detail}" if detail else f"CLI 退出码 {exit_code}"
