"""普通版的 SSH 节点登记、身份绑定和最近一次探测结果。"""
from __future__ import annotations

import json
import re
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath

import agent_locks
import agent_runtime
from agent_job_io import Redactor
from cli_env import directory_policy

_NODE = re.compile(r"[a-zA-Z0-9_-]{1,48}")
_HOST = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,252}")
_ID = re.compile(r"[a-zA-Z0-9_.-]{1,128}")
_MODES = ("read", "write", "full")
_SETTINGS = ("node", "host", "runtime", "runner", "python", "distro", "modes", "allow_manage")
_HEALTH_TTL = 300


def _ordinary():
    if directory_policy() is not None:
        raise ValueError("目录版不支持 SSH 节点")


def _name(node):
    if not isinstance(node, str) or not _NODE.fullmatch(node) or node.lower() in ("local", "all"):
        raise ValueError("请指定合法节点名，不能使用 local 或 all")
    return node


def _program(path, runtime, *, script):
    windows = runtime == "windows"
    default = (r".cli-agent-runner\agent_remote.py" if windows else ".cli-agent-runner/agent_remote.py")
    if path is None or (script and path == default):
        return default if script else ("python" if windows else "python3")
    if not isinstance(path, str) or not path or len(path) > 2048:
        raise ValueError("远程命令路径无效")
    # SSH 服务端会经登录 shell 解析。仅接受解释器或固定脚本的安全路径，不接受命令串。
    if windows:
        path = path.replace("/", "\\")
        value = PureWindowsPath(path)
        valid = not path.startswith("\\") and bool(re.fullmatch(r"(?:[A-Za-z]:\\)?[\w.\\+ -]+", path))
    else:
        value = PurePosixPath(path)
        valid = bool(re.fullmatch(r"[\w./+ -]+", path))
    if not valid or ".." in value.parts or path != path.strip():
        raise ValueError("远程路径不能带命令、选项或上级目录")
    if script:
        if not value.is_absolute():
            raise ValueError("runner 必须是远端绝对路径")
        if value.name != "agent_remote.py":
            if value.suffix == ".py":
                raise ValueError("远端脚本必须为 agent_remote.py")
            value /= "agent_remote.py"
    else:
        name = value.name.lower() if windows else value.name
        if windows:
            name = name.removesuffix(".exe")
        if (not value.is_absolute() and path != value.name) or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", name):
            raise ValueError("python 必须是远端 Python 命令名或绝对路径")
    return str(value)


def _config(node, host, runtime, runner, python, distro, modes, allow_manage):
    _name(node)
    if not isinstance(host, str) or not _HOST.fullmatch(host):
        raise ValueError("host 必须是 SSH 别名或主机名，用户名和端口请在 SSH 配置中指定")
    if runtime not in ("posix", "windows", "wsl"):
        raise ValueError("runtime 可选 posix、windows 或 wsl")
    if runtime == "wsl":
        if not isinstance(distro, str) or not _HOST.fullmatch(distro):
            raise ValueError("WSL 节点需指定合法的发行版名称 distro")
    elif distro is not None:
        raise ValueError("仅 WSL 节点可指定 distro")
    if not isinstance(modes, list) or not modes or any(m not in _MODES for m in modes):
        raise ValueError("modes 需列出允许的权限，支持 read、write、full")
    if type(allow_manage) is not bool:
        raise ValueError("allow_manage 必须是布尔值")
    return {"node": node, "host": host, "runtime": runtime,
            "runner": _program(runner, runtime, script=True), "python": _program(python, runtime, script=False),
            "distro": distro, "modes": [m for m in _MODES if m in modes], "allow_manage": allow_manage}


def _read(root):
    _ordinary()
    try:
        records = json.loads((root / "nodes.json").read_text(encoding="utf-8"))
        if not isinstance(records, dict):
            raise ValueError
        for name, item in records.items():
            if not isinstance(item, dict) or item["node"] != name or type(item["enabled"]) is not bool:
                raise ValueError
            # 文件也可能被手动修改，因此每次使用前都重新验证主机名、命令和授权。
            config = {k: item[k] for k in _SETTINGS}
            if _config(**config) != config or not isinstance(item["health"], dict):
                raise ValueError
            if type(item["health"].get("checked_at", 0)) not in (int, float):
                raise ValueError
            if item["node_id"] is not None and not _ID.fullmatch(item["node_id"]):
                raise ValueError
        return records
    except FileNotFoundError:
        return {}
    except (ValueError, TypeError, KeyError, OSError, RecursionError) as exc:
        raise ValueError("节点配置 nodes.json 无法读取或校验失败") from exc


@contextmanager
def _edit(root):
    _ordinary()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "nodes.lock").open("a+b") as lock:
        agent_locks.acquire(lock)
        records = _read(root)
        yield records
        agent_runtime._write_json_atomic(root / "nodes.json", records)


def _find(records, node):
    if _name(node) not in records:
        raise ValueError(f"未登记的节点 {node}")
    return records[node]


def _view(item):
    health = item["health"]
    age = time.time() - health.get("checked_at", 0)
    return {**item, "health": {**health, "stale": not 0 <= age < _HEALTH_TTL}}


def get(root: Path, node: str) -> dict:
    item = _find(_read(root), node)
    if not item["enabled"]:
        raise ValueError(f"节点 {node} 已停用")
    return _view(item)


def enabled(root: Path) -> list[str]:
    return sorted(name for name, item in _read(root).items() if item["enabled"])


def remember(root, snapshot, *, node_id=None, hello=None, error=None):
    """不持锁等待网络。拒绝使用探测期间被替换的登记记录。"""
    with _edit(root) as records:
        item = _find(records, snapshot["node"])
        if not item["enabled"] or any(snapshot[k] != item[k] for k in _SETTINGS):
            raise ValueError("节点已停用或配置已更改，请重新检查")
        if item["node_id"] not in (None, node_id):
            raise ValueError("节点身份与之前登记的不符，拒绝连接")
        if error:
            health = {"status": "unreachable", "error": error}
        else:
            if not isinstance(node_id, str) or not _ID.fullmatch(node_id):
                raise ValueError("远端没有提供有效的节点身份")
            item["node_id"] = node_id
            health = {k: hello[k] for k in ("system", "version", "clis", "running", "python", "hostname",
                                             "load", "cpu_count", "memory_available", "max_jobs", "git") if k in hello}
            preflight = hello.get("preflight")
            if isinstance(preflight, dict):
                health["preflight"] = {k: preflight[k] for k in ("cli", "mode", "cwd", "installed", "version",
                                                                  "auth", "ready", "reason") if k in preflight}
                if preflight.get("mode", "read") not in item["modes"]:
                    health["preflight"].update(ready=False, reason="本机登记的节点权限不允许此档位")
            health = Redactor.for_runner().clean(health)
            health["status"] = "online"
        item["health"] = {**health, "checked_at": time.time()}


def _candidates():
    # 只解析当前用户配置里的字面 Host，跳过通配规则及 Match，不执行配置中的命令。
    try:
        lines = (Path.home() / ".ssh" / "config").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return []
    except (OSError, UnicodeError) as exc:
        raise ValueError("读取 SSH 配置失败") from exc
    names = set()
    for line in lines:
        if m := re.match(r"^\s*host(?:\s*=\s*|\s+)(.+)", line, re.I):
            try:
                names.update(name for name in shlex.split(m[1], comments=True) if _HOST.fullmatch(name))
            except ValueError:
                continue
    return sorted(names)


def manage(root: Path, *, action="list", node=None, host=None, runtime="posix", runner=None,
           python=None, distro=None, modes=None, allow_manage=False, refresh=False, timeout=10,
           cli=None, cwd=None, mode=None) -> dict:
    _ordinary()
    if action == "discover":
        return {"candidates": _candidates()}
    if action in ("list", "check"):
        import agent_ssh

        def check(name):
            try:
                fields = {k: v for k, v in (("cli", cli), ("cwd", cwd), ("mode", mode)) if v is not None}
                agent_ssh.call(root, name, "hello", fields, timeout)
            except ValueError as exc:
                return {**get(root, name), "health": {"status": "unreachable", "error": str(exc),
                                                      "checked_at": time.time(), "stale": False}}
            return get(root, name)

        records = _read(root)
        if action == "check":
            return check(_name(node))
        items = [_find(records, node)] if node is not None else [records[n] for n in sorted(records)]
        if refresh:
            with ThreadPoolExecutor(max_workers=4) as pool:
                return {"nodes": list(pool.map(lambda i: check(i["node"]) if i["enabled"] else _view(i), items))}
        return {"nodes": [_view(i) for i in items]}
    if action not in ("register", "enable", "disable", "remove"):
        raise ValueError("节点操作可选 list、discover、register、enable、disable、remove、check")
    _name(node)
    with _edit(root) as records:
        if action == "register":
            if node in records:
                raise ValueError("节点已登记，请先移除原登记或使用其他名称")
            item = _config(node, host if host is not None else node, runtime, runner, python,
                           distro, ["read"] if modes is None else modes, allow_manage)
            records[node] = item
            item.update(enabled=True, node_id=None, health={"status": "unknown"})
        else:
            item = _find(records, node)
            if action == "remove":
                del records[node]
                return {"node": node, "removed": True}
            item["enabled"] = action == "enable"
        return _view(item)
