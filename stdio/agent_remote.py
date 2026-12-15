"""远端一次性标准输入入口。仅开本机任务，不转发到下一个 SSH 节点。"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import agent_runner as jobs
import agent_runtime as io
import agent_probes
from agent_adapters import CLI_NAMES
from agent_catalog import Catalog
from agent_job_io import Redactor
from cli_env import resolve_data_dir, DATA_DIR_ENV, directory_policy, find_bin, normalized_path

VERSION = 1
REQUEST_KEY = re.compile(r"[a-zA-Z0-9_-]{1,96}")
MAX_REQUEST = 4 * 1024 * 1024


def identity(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "node-id"
    with jobs._guard(root / "node-id.lock"):
        if not path.exists():
            io._write_text_atomic(path, uuid.uuid4().hex)
        value = path.read_text(encoding="ascii")
    if not re.fullmatch("[0-9a-f]{32}", value):
        raise ValueError("远端节点身份文件损坏")
    return value


def policy(root):
    path = root / "remote-policy.json"
    config = {}
    if path.exists():
        config = io._read_json(path)
        if not isinstance(config, dict) or config.keys() - {
            "modes", "clis", "roots", "allow_manage", "windows_sandbox", "windows_shell", "max_jobs"
        }:
            raise ValueError("远端策略格式无效")
    for key, choices, default in (("modes", ("read", "write", "full"), ["read"]),
                                  ("clis", CLI_NAMES, list(CLI_NAMES))):
        values = config.setdefault(key, default)
        if not isinstance(values, list) or any(v not in choices for v in values):
            raise ValueError("远端策略权限或 CLI 无效")
    roots = config.setdefault("roots", [])
    if not isinstance(roots, list) or not all(isinstance(p, str) and Path(p).is_absolute() for p in roots):
        raise ValueError("远端 roots 必须是绝对路径列表")
    if type(config.get("max_jobs", 1)) is not int or config.get("max_jobs", 1) < 1:
        raise ValueError("max_jobs 必须是正整数")
    if os.name == "nt":
        for key, allowed in (("windows_shell", ("cmd", "powershell")),
                             ("windows_sandbox", ("mxc", "elevated", "unelevated"))):
            if key in config:
                if config[key] not in allowed:
                    raise ValueError("远端 Windows 策略无效")
                os.environ["CLI_AGENT_RUNNER_" + key.upper()] = config[key]
    return config


def _check_access(cfg, cli, mode, cwd):
    if mode not in cfg["modes"] or cli not in cfg["clis"]:
        raise ValueError("远端策略禁止此 CLI 或权限档位")
    if os.name == "nt" and str(cwd).replace("/", "\\").startswith("\\\\"):
        raise ValueError("Windows 远程任务仅支持本地盘符目录")


def authorize(cfg, cli, mode, cwd):
    _check_access(cfg, cli, mode, cwd)
    if cfg["roots"] and not any(Path(cwd).expanduser().resolve().is_relative_to(Path(p).resolve()) for p in cfg["roots"]):
        raise ValueError("工作目录不在远端允许范围内")


def prepare(catalog, args, cfg=None):
    if missing := [k for k in ("cli", "prompt", "cwd") if not args.get(k)]:
        raise ValueError("新任务缺少参数：" + ", ".join(missing))
    worktree = args.get("worktree", False)
    if type(worktree) is not bool:
        raise ValueError("worktree 必须为布尔值")
    if cfg is not None:
        _check_access(cfg, args["cli"], args.get("mode"), args["cwd"])
        if not args.get("session"):
            authorize(cfg, args["cli"], args.get("mode"), args["cwd"])
    request = jobs.resolve_request(args["cli"], args["prompt"], args["cwd"], args.get("mode"),
                                   args.get("model"), args.get("effort"), args.get("session"),
                                   worktree=worktree)
    if cfg is not None:
        # resolve_request 已匹配原目录或登记的工作树，授权始终按发起任务的原仓库检查。
        bound = jobs._binding(request.cli, request.session) if request.session else {}
        authorize(cfg, request.cli, request.mode, bound.get("original_cwd") or request.cwd)
    return catalog.prepare(request)


def launch(catalog, args, cfg=None, on_reserved=None):
    request, notices = prepare(catalog, args, cfg)
    return jobs.start(request, worktree=args.get("worktree", False), notices=tuple(notices),
                      on_reserved=on_reserved)


def _running(root):
    count = 0
    for path in (root / "jobs").glob("ag-*/job.json"):
        if not (path.parent / "result.json").exists() and jobs._lease_alive(path.parent):
            count += 1
    return count


def _receipt(root, request_id):
    if not isinstance(request_id, str) or not REQUEST_KEY.fullmatch(request_id):
        raise ValueError("request_id 应为 1–96 个字母、数字、下划线或连字符")
    folder = root / "dispatch"
    folder.mkdir(mode=0o700, exist_ok=True)
    return folder / (hashlib.sha256(request_id.encode()).hexdigest() + ".json")


def dispatch_once(catalog, args, cfg, lookup=False):
    """先写回执再启动。崩溃窗口可能只剩预留记录，必须对账，禁止静默重派。"""
    path = _receipt(catalog.root, args.get("request_id"))
    data = {k: v for k, v in args.items() if k not in ("wait_sec", "request_id")}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    with jobs._guard(path.with_suffix(".lock")):
        if path.exists():
            item = io._read_json(path)
            if not isinstance(item, dict) or not item.get("job"):
                raise ValueError("派发记录损坏，无法确认任务状态")
            if not lookup and item.get("digest") != digest:
                raise ValueError("相同 request_id 的任务参数不同")
            if item.get("rejected"):
                raise ValueError("此前派发在启动前已失败，请解决错误后使用新 request_id")
            return item["job"]
        if lookup:
            raise ValueError("未找到派发回执，请核对节点和 request_id")
        def reserve(job):
            io._write_json_atomic(path, {"job": job, "digest": digest, "created_at": time.time()})
        with jobs._guard(catalog.root / "dispatch.lock"):
            if cfg.get("max_jobs") and _running(catalog.root) >= cfg["max_jobs"]:
                raise ValueError("远端已达到配置的并发上限")
            try:
                return launch(catalog, data, cfg, reserve)
            except Exception:
                item = io._read_json(path)
                if item and not jobs.job_dir(item["job"]).exists():
                    io._write_json_atomic(path, {**item, "rejected": True})
                raise


def _memory():
    try:
        if os.name == "nt":
            import ctypes
            memory = (ctypes.c_ulonglong * 8)()
            memory[0] = ctypes.sizeof(memory)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(memory)):
                return memory[2]
        elif "SC_AVPHYS_PAGES" in os.sysconf_names:
            return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")
    except (OSError, AttributeError, ValueError):
        pass
    return None


def hello(root, cfg, args):
    import tomllib
    version = tomllib.loads(Path(__file__).with_name("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    result = dict(system=platform.system(), python=platform.python_version(), version=version,
                  hostname=socket.gethostname(), git=bool(find_bin("git")),
                  running=_running(root), max_jobs=cfg.get("max_jobs"),
                  load=list(os.getloadavg()) if hasattr(os, "getloadavg") else None,
                  cpu_count=os.cpu_count(), memory_available=_memory())
    cli = args.get("cli")
    if not cli:
        rows = agent_probes.inventory(cfg["clis"])
        result.update(inventory=rows, clis=[name for name, row in rows.items() if row["installed"]])
        return result
    # 单项预检只对指定 CLI 执行版本和登录命令，其余名称仅检查本地路径。
    result["clis"] = [name for name in cfg["clis"] if agent_probes.cli_binary(name)]
    mode, cwd = args.get("mode") or "read", args.get("cwd")
    info = dict(cli=cli, installed=cli in result["clis"], mode=mode, cwd=cwd, ready=None, auth="unknown")
    result["preflight"] = info
    try:
        if not info["installed"] or mode not in cfg["modes"]:
            raise ValueError("CLI 未安装或策略禁止")
        if cwd:
            authorize(cfg, cli, mode, cwd)
            req = jobs.resolve_request(cli, "检查", cwd, mode)
            if mode != "write":
                io._git_toplevel(req.cwd)
        info.update(agent_probes.inventory([cli])[cli])
        if info["runnable"] is False:
            raise ValueError("CLI 版本命令执行失败")
        if info["supported"] is False:
            raise ValueError("CLI 版本不受当前适配器支持")
        if info["auth"] == "unavailable":
            raise ValueError("所选 CLI 尚未登录")
        import agent_usage
        agent_usage.check_policy(root, cli, mode)
        if cfg.get("max_jobs") and result["running"] >= cfg["max_jobs"]:
            raise ValueError("远端并发数已满")
        if info["runnable"] and info["auth"] == "logged_in" and cwd:
            info["ready"] = True
    except (ValueError, subprocess.TimeoutExpired, OSError) as exc:
        info.update(ready=False, reason=str(exc) if isinstance(exc, ValueError) else "检查 CLI 超时或失败")
    return result


def page(status, offset, limit):
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 65536:
        raise ValueError("offset 不能为负，limit 范围为 1–65536")
    answer = (status["result"] or {}).get("answer") or ""
    end = offset + limit
    return {"offset": offset, "text": answer[offset:end], "total": len(answer),
            "next_offset": end if end < len(answer) else None}


def handle(root, action, args):
    if directory_policy() is not None:
        raise ValueError("目录版不能执行远端操作")
    cfg = policy(root)
    if action == "hello":
        return hello(root, cfg, args)
    catalog = Catalog(root, enabled_clis=cfg["clis"])
    if action == "models":
        return {"models": catalog.list(args.get("cli"), args.get("refresh", False))}
    if action in ("usage", "manage", "refresh"):
        import agent_usage
        if args.get("cli") and args["cli"] not in cfg["clis"]:
            raise ValueError("未授权的远端 CLI")
        if action == "usage":
            return agent_usage.report(root, enabled_clis=cfg["clis"], **args)
        if action == "manage":
            if cfg.get("allow_manage") is not True:
                raise ValueError("执行节点未允许远程修改策略")
            return agent_usage.manage(root, **args)
        agent_usage.refresh_due(root, enabled_clis=cfg["clis"])
        return hello(root, cfg, {})
    if action not in ("start", "status", "cancel", "result", "lookup"):
        raise ValueError("不支持的远端请求")
    if action in ("start", "lookup"):
        job = dispatch_once(catalog, args, cfg, lookup=action == "lookup")
    else:
        job = args.get("job")
    record = io._read_json(jobs.job_dir(job) / "job.json")
    if not record:
        raise ValueError("任务尚未确认，禁止自动重投")
    authorize(cfg, record["cli"], record["mode"], record["original_cwd"])
    if record["mode"] not in args.get("_allowed_modes", cfg["modes"]):
        raise ValueError("节点登记权限不允许访问此任务")
    status = jobs.cancel_job(job) if action == "cancel" else jobs.wait_job(job, args.get("wait_sec", 0))
    status["directory"] = str(jobs.job_dir(job))
    if action == "result":
        status["page"] = page(status, args["offset"], args.get("limit", 16384))
    result = status["result"]
    if result and result.get("answer") and len(result["answer"]) > 65536:
        result["answer"] = result["answer"][:65536] + "\n……请传 offset=0 分页取回完整答复。"
    return status


def main():
    root = resolve_data_dir()
    os.environ[DATA_DIR_ENV] = str(root)
    # 非交互 SSH 经常省略用户安装目录。Git、CLI 及其解释器沿用同一条绝对路径列表。
    os.environ["PATH"] = normalized_path()
    node_id = None
    try:
        raw = sys.stdin.buffer.read(MAX_REQUEST + 1)
        if len(raw) > MAX_REQUEST:
            raise ValueError("请求过大")
        message = json.loads(raw)
        if not isinstance(message, dict) or message.get("version") != VERSION or not isinstance(message.get("payload"), dict):
            raise ValueError("请求协议不匹配")
        node_id = identity(root)
        if message.get("expected_node_id") != node_id and not (
            message.get("action") == "hello" and message.get("expected_node_id") is None
        ):
            raise ValueError("执行节点身份不符")
        if message.get("action") == "usage" and "scope_nonce" in message:
            message["payload"]["_scope_nonce"] = message["scope_nonce"]
        result = handle(root, message.get("action"), message["payload"])
        response = dict(ok=True, result=result)
    except Exception as exc:
        safe = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else type(exc).__name__
        response = dict(ok=False, error=Redactor.for_runner().text(safe)[:1024])
    response.update(version=VERSION, node_id=node_id)
    sys.stdout.buffer.write(json.dumps(response, allow_nan=False).encode("utf-8") + b"\n")


if __name__ == "__main__":
    main()
