"""解析共享数据目录、查找命令行工具、补全 PATH。

桌面应用启动的 MCP 服务拿到的 PATH 往往只有系统目录，
按名字去找 codex、agy 这类装在用户目录或 Homebrew 下的命令会找不到。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

DATA_DIR_ENV = "CLI_AGENT_RUNNER_DATA_DIR"

# 常见的命令安装目录。家目录在导入时现算，不写死。
EXTRA_PATH_DIRS: tuple[str, ...] = (
    str(Path.home() / ".local" / "bin"),
    "/opt/homebrew/bin",
    "/usr/local/bin",
    "/usr/bin",
    "/bin",
    "/usr/sbin",
    "/sbin",
)


# 派发和目录探测必须使用同一套提供方身份。Claude Code 只读本机登录。
_PROVIDER_ENV_KEYS = {
    "codex": ("CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"),
    "copilot": ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_HOME"),
    "codebuddy": (
        "CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
        "CODEBUDDY_INTERNET_ENVIRONMENT", "CODEBUDDY_CONFIG_DIR",
    ),
}


def resolve_data_dir(data_dir: str | Path | None = None) -> Path:
    """返回任务和模型目录共享的绝对路径，兼容旧变量及尚未迁移的默认目录。"""
    configured = data_dir or os.environ.get(DATA_DIR_ENV) or os.environ.get("AI_CREW_DATA_DIR")
    if configured:
        return Path(configured).expanduser().resolve()

    parent = Path.home() / ".claude"
    current = parent / "cli-agent-runner"
    legacy = parent / "ai-crew"
    if not current.exists() and legacy.is_dir():
        return legacy.resolve()
    return current.resolve()


def provider_env_keys(cli: str) -> tuple[str, ...]:
    return _PROVIDER_ENV_KEYS.get(cli, ())


def normalized_path(path: str | None = None) -> str:
    """返回补全后的 PATH：保持原有顺序，把缺的常见目录追加到末尾，去重、去空项。"""
    if path is None:
        path = os.environ.get("PATH", "")
    seen: set[str] = set()
    parts: list[str] = []
    for item in [*path.split(os.pathsep), *EXTRA_PATH_DIRS]:
        if item and item not in seen:
            seen.add(item)
            parts.append(item)
    return os.pathsep.join(parts)


def find_bin(name: str, env_var: str | None = None) -> str | None:
    """找到命令的完整路径，找不到返回 None。

    env_var 对应的环境变量非空时只认它：值是存在的可执行文件就返回；
    值不含路径分隔符就当命令名去找；其余情况返回 None。
    """
    override = os.environ.get(env_var, "").strip() if env_var else ""
    if override:
        expanded = os.path.expanduser(override)
        if os.sep in expanded:
            if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
                return expanded
            return None
        return shutil.which(expanded, path=normalized_path())
    return shutil.which(name, path=normalized_path())
