"""复制各客户端安装包共用的 MCP 服务与锁定依赖。"""
from pathlib import Path
import shutil
import sys

ROOT = Path(__file__).resolve().parent
SERVER_FILES = (
    "LICENSE", "pyproject.toml", "uv.lock", "requirements.txt",
    "agent_locks.py", "agent_nodes.py", "agent_remote.py", "agent_service.py",
    "agent_ssh.py", "agent_usage.py", "usage_store.py", "usage_probes.py", "agent_windows.py",
    "server.py", "cli_env.py", "agent_types.py", "agent_runner.py",
    "agent_job_io.py", "agent_catalog.py", "agent_probes.py", "agent_runtime.py",
)
ADAPTERS = (
    "__init__", "acp", "antigravity", "claude", "codebuddy", "codex", "common",
    "copilot", "deepseek", "doubao", "doubao_acp", "grok", "kimi", "kimi_acp",
    "kiro", "kiro_acp", "native_profile", "opencode", "opencode_resume", "qwen", "trae",
)


def stage_server(destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    for name in SERVER_FILES:
        shutil.copy2(ROOT / name, destination / name)
    adapters = destination / "agent_adapters"
    adapters.mkdir(exist_ok=True)
    for name in ADAPTERS:
        module = f"{name}.py"
        shutil.copy2(ROOT / "agent_adapters" / module, adapters / module)


if __name__ == "__main__":
    stage_server(Path(sys.argv[1]))
