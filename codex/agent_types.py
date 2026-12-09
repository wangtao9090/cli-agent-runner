"""派发请求、启动参数和 CLI 结果的共用契约。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol


class AdapterError(ValueError):
    """无法为指定 CLI 安全构造本次调用。"""


@dataclass(frozen=True)
class Request:
    cli: str
    prompt: str
    cwd: Path
    mode: str
    model: str | None = None
    effort: str | None = None
    session: str | None = None


@dataclass(frozen=True)
class LaunchSpec:
    argv: list[str]
    stdin: bytes | None
    env_keys: tuple[str, ...]
    env_overrides: dict[str, str]


@dataclass(frozen=True)
class CliResult:
    answer: str | None = None
    session_id: str | None = None
    usage: dict[str, int] | None = None
    error: str | None = None
    retry_reason: str | None = None


class Adapter(Protocol):
    display_name: str

    def build_launch(self, request: Request, job_dir: Path) -> LaunchSpec: ...

    def parse_result(self, job_dir: Path, exit_code: int) -> CliResult: ...
