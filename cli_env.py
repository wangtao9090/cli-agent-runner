"""解析共享数据目录、查找命令行工具、补全 PATH。

桌面应用启动的 MCP 服务拿到的 PATH 往往只有系统目录，
按名字去找 codex、agy 这类装在用户目录或 Homebrew 下的命令会找不到。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DATA_DIR_ENV = "CLI_AGENT_RUNNER_DATA_DIR"
DIRECTORY_DATA_DIR_ENV = "CLI_AGENT_RUNNER_DIRECTORY_DATA_DIR"
DIRECTORY_CLIS_ENV = "CLI_AGENT_RUNNER_DIRECTORY_CLIS"
DIRECTORY_FLAG = "--directory-mode"
# 只列入已核对原生文件工具和扩展加载限制的 CLI。
DIRECTORY_CLIS = ("claude", "codex")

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


# 需要登录的目录探测和派发共用提供方身份。Claude Code 只读本机登录。
_PROVIDER_ENV_KEYS = {
    "codex": ("CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"),
    "copilot": ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_HOME"),
    "codebuddy": (
        "CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
        "CODEBUDDY_INTERNET_ENVIRONMENT", "CODEBUDDY_CONFIG_DIR",
    ),
    "opencode": ("XDG_DATA_HOME", "XDG_STATE_HOME"),
    "grok": ("XAI_API_KEY",),
    "deepseek": ("DEEPSEEK_API_KEY",),
}


@dataclass(frozen=True)
class DirectoryPolicy:
    root: Path
    clis: tuple[str, ...]

    def require_cli(self, cli: str) -> None:
        if cli not in self.clis:
            raise ValueError(f"目录版未启用 {cli}。请在目录版设置中选择要启用的 CLI")

    def check_job(self, cli: str, mode: str, *, worktree: bool = False) -> None:
        self.require_cli(cli)
        if mode != "read" or worktree:
            raise ValueError("目录版只接受只读任务，不能写入、全权运行或创建工作树")


_directory: DirectoryPolicy | None = None


def directory_policy() -> DirectoryPolicy | None:
    return _directory


def enable_directory_mode() -> DirectoryPolicy:
    """从本机启动配置启用目录策略，工具调用本身不接受策略参数。"""
    global _directory
    default = Path.home() / ".claude" / "cli-agent-runner-directory"
    root = Path(os.environ.get(DIRECTORY_DATA_DIR_ENV) or default).expanduser().resolve()
    normal_roots = {_normal_data_dir()}
    normal_roots.update((Path.home() / ".claude" / name).resolve()
                        for name in ("cli-agent-runner", "ai-crew"))
    if any(root.is_relative_to(normal) or normal.is_relative_to(root) for normal in normal_roots):
        raise ValueError("目录版数据目录不能与普通版数据目录重合或嵌套")

    selected = os.environ.get(DIRECTORY_CLIS_ENV)
    if selected is not None:
        clis = [cli.strip() for cli in selected.split(",") if cli.strip()]
    else:
        config = root / "settings.json"
        try:
            settings = json.loads(config.read_text())
        except FileNotFoundError:
            settings = {}
        except (OSError, ValueError) as exc:
            raise ValueError("无法读取目录版 settings.json") from exc
        if not isinstance(settings, dict):
            raise ValueError("目录版 settings.json 必须是一个 JSON 对象")
        clis = settings.get("clis", [])
    if not isinstance(clis, list) or any(not isinstance(cli, str) or cli not in DIRECTORY_CLIS for cli in clis):
        raise ValueError("目录版 clis 必须是支持的 CLI 名单，可选：" + "、".join(DIRECTORY_CLIS))

    _directory = DirectoryPolicy(root, tuple(dict.fromkeys(clis)))
    return _directory


def resolve_data_dir(data_dir: str | Path | None = None) -> Path:
    """返回任务和模型目录共享的绝对路径。"""
    if _directory is not None:
        return _directory.root
    return _normal_data_dir(data_dir)


def _normal_data_dir(data_dir: str | Path | None = None) -> Path:
    """兼容旧变量及尚未迁移的普通版数据目录。"""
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
    return () if _directory is not None else _PROVIDER_ENV_KEYS.get(cli, ())


def native_environment(common: tuple[str, ...], provider: tuple[str, ...] = ()) -> dict[str, str]:
    if _directory is not None:
        # 目录版只使用原生登录，不读取宿主令牌或带认证信息的代理环境。
        common = tuple(key for key in common if not key.lower().endswith("_proxy"))
        provider = ()
    if os.name == "nt":
        common += ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "USERNAME",
                   "APPDATA", "LOCALAPPDATA", "TEMP", "TMP", "PROGRAMDATA", "PROGRAMFILES",
                   "PROGRAMFILES(X86)", "HOMEDRIVE", "HOMEPATH", "SYSTEMDRIVE", "PUBLIC")
    return {key: os.environ[key] for key in (*common, *provider) if key in os.environ}


def normalized_path(path: str | None = None) -> str:
    """返回补全后的 PATH：沿用绝对目录的顺序，追加常见安装位置。探测和派发不搜索相对目录。"""
    if path is None:
        path = os.environ.get("PATH", "")
    seen: set[str] = set()
    parts: list[str] = []
    extra = EXTRA_PATH_DIRS if os.name != "nt" else (str(Path.home() / ".local" / "bin"),)
    for item in [*path.split(os.pathsep), *extra]:
        if item and item not in seen and _local_absolute(item):
            seen.add(item)
            parts.append(item)
    return os.pathsep.join(parts)


def _local_absolute(path: str) -> bool:
    if os.name == "nt":
        return bool(os.path.splitdrive(path)[0]) and not path.replace("/", "\\").startswith("\\\\") and os.path.isabs(path)
    return os.path.isabs(path)


def find_bin(name: str, env_var: str | None = None) -> str | None:
    """Windows 也逐个检查绝对路径，避免隐式搜索当前目录和运行批处理包装器。"""
    override = os.environ.get(env_var, "").strip() if env_var and _directory is None else ""
    binary = os.path.expanduser(override) if override else name
    if os.name == "nt":
        if not os.path.splitext(binary)[1]:
            binary += ".exe"
        if not binary.lower().endswith(".exe"):
            return None
    if os.path.dirname(binary):
        paths = [binary] if _local_absolute(binary) else []
    else:
        paths = [os.path.join(folder, binary) for folder in normalized_path().split(os.pathsep) if folder]
    return next((p for p in paths if os.path.isfile(p) and os.access(p, os.X_OK)), None)
