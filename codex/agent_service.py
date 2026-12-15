"""MCP 的节点路由和用量刷新，保留普通本地任务的编号和调用方式。"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import logging
import re
import threading
import time
import uuid

import agent_nodes
import agent_probes
import agent_remote
import agent_runner as jobs
import agent_runtime as io
import agent_ssh
from cli_env import directory_policy

INTERVAL = 60
logger = logging.getLogger(__name__)
_HANDLE = re.compile(r"r([js]):([a-zA-Z0-9_-]{1,48}):([\w.-]{1,128}):(read|write|full):(.+)", re.ASCII)


def route(params):
    """原生会话名和远端句柄独立；即使节点被删后同名重建也不跨机发送。"""
    args = dict(params)
    name = args.pop("node", None)
    for key, kind in (("job", "j"), ("session", "s")):
        if key not in args:
            continue
        match = _HANDLE.fullmatch(args[key])
        if match and match[1] == kind:
            _, node, identity, mode, raw = match.groups()
            if name is not None and name != node:
                raise ValueError("不能跨节点查询或续聊")
            if "mode" in args and args["mode"] != mode:
                raise ValueError("续聊必须沿用原权限档位")
            if node in ("local", "all") or args.get("_bound_node_id", identity) != identity:
                raise ValueError("节点句柄无效")
            args[key], name = raw, node
            args["_bound_node_id"] = identity
            if kind == "s" and "prompt" in args:
                args["mode"] = mode
        elif name and name != "local":
            raise ValueError("请使用带节点身份的远程任务号或会话号")
    if name and name != "local" and directory_policy():
        raise ValueError("目录版不支持远程节点")
    return name or "local", args


def _intent(root, node, identity, request, data):
    # 首次 SSH 派发前持久化，不写入任务正文。断线和进程重启后仍能核对原请求。
    if not agent_remote.REQUEST_KEY.fullmatch(request):
        raise ValueError("request_id 格式无效")
    folder = root / "outbound"
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / (hashlib.sha256(f"{node}/{request}".encode()).hexdigest() + ".json")
    with jobs._guard(path.with_suffix(".lock")):
        if data is None:
            if path.exists() and (io._read_json(path) or {}).get("node_id") != identity:
                raise ValueError("请求号对应的节点绑定已变更")
            return
        digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
        if path.exists():
            previous = io._read_json(path)
            if not previous or previous.get("node_id") != identity or previous.get("digest") != digest:
                raise ValueError("请求号已绑定不同参数或节点，拒绝重复派发")
        else:
            io._write_json_atomic(path, dict(request_id=request, node=node, node_id=identity, digest=digest))


def remote_job(root, node, args):
    args = dict(args)
    wait = args.pop("wait_sec", 30)
    bound = args.pop("_bound_node_id", None)
    request = args.get("request_id")
    if "job" in args:
        if args.keys() - {"job", "cancel", "offset", "limit"} or "offset" in args and args.get("cancel"):
            raise ValueError("查询已有任务仅支持等待、取消或分页")
        action = "cancel" if args.pop("cancel", False) else "result" if "offset" in args else "status"
    elif args.get("cancel") or {"limit", "offset"} & args.keys():
        raise ValueError("取消或分页需要提供 job")
    elif request and set(args) == {"request_id"}:
        action = "lookup"
    else:
        action = "start"
        if not all(args.get(k) for k in ("cli", "cwd", "prompt", "mode")):
            raise ValueError("远端新任务需要 cli、cwd、prompt 和显式 mode")
        request = args.setdefault("request_id", uuid.uuid4().hex)
    record = agent_nodes.get(root, node)
    if not record["node_id"]:
        agent_ssh.call(root, node, "hello", {}, 15)
        record = agent_nodes.get(root, node)
    identity = record["node_id"]
    if not identity or bound is not None and identity != bound:
        raise ValueError("节点身份不符，请检查原任务所属的节点")
    if action == "start":
        if args["mode"] not in record["modes"]:
            raise ValueError("节点未授权此 mode")
        _intent(root, node, identity, request, args)
    elif action == "lookup":
        _intent(root, node, identity, request, None)
    args["_bound_node_id"] = identity
    if action != "start":
        args["wait_sec"] = wait
    try:
        status = agent_ssh.call(root, node, action, args, 120 if action == "start" else wait + 30)
    except ValueError as exc:
        if request:
            raise ValueError(f"{exc}（node={node}, request_id={request}）") from None
        raise
    if action == "start" and wait and status["state"] == "running":
        # 已获得回执；等待失败保留任务号，不把传输故障误报成任务失败。
        try:
            status = agent_ssh.call(root, node, "status", {
                "job": status["id"], "wait_sec": wait, "_bound_node_id": identity}, wait + 30)
        except ValueError as exc:
            status["connection_error"] = str(exc)
    mode = status["job"]["mode"]
    status["id"] = f"rj:{node}:{identity}:{mode}:" + status["id"]
    status.update(node=node, request_id=request)
    status["job"]["id"] = status["id"]
    if status["result"] and status["result"].get("session_id"):
        status["result"]["session_id"] = f"rs:{node}:{identity}:{mode}:" + status["result"]["session_id"]
    return status


def usage(root, params):
    import agent_usage
    node, args = route(params)
    args.pop("_scope_nonce", None)

    def query(name):
        if name == "local":
            return agent_usage.report(root, **args)
        return agent_ssh.call(root, name, "usage", args, 60)

    if node != "all":
        return query(node)
    if args.get("job") or args.get("session"):
        raise ValueError("按任务或会话过滤时请指定所属节点")
    args["_scope_nonce"] = uuid.uuid4().hex

    def fetch(name):
        try:
            return name, query(name)
        except Exception as exc:
            return name, {"error": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
    with ThreadPoolExecutor(max_workers=5) as pool:
        reports = dict(pool.map(fetch, ["local", *agent_nodes.enabled(root)]))
    return _group_accounts(reports)


def _group_accounts(reports):
    # 同组优先展示有效快照，再按时间选取最新一份。各节点的任务计数保持独立。
    def priority(quota):
        return (quota.get("status") in ("ok", "warning", "critical", "exhausted"),
                quota.get("observed_at") or 0)

    candidates = {}
    for name, report in reports.items():
        for entry in report.get("entries", []):
            match = entry.pop("_scope_match", None)
            manual = entry.get("account_group")
            if manual:
                key = (entry["cli"], "manual", manual)
            elif (entry.get("cli") == "codex" and isinstance(match, str) and re.fullmatch("[0-9a-f]{64}", match)
                  and priority(entry.get("quota") or {})[0]):
                key = (entry["cli"], "identity", match)
            else:
                continue
            candidates.setdefault(key, []).append((name, entry))

    groups = {}
    for (cli, method, label), members in candidates.items():
        if method == "identity":
            if len({node for node, _ in members}) < 2:
                continue
            # 编号仅在本次响应内有效。冒号不在手动别名字符集中。
            label = f"auto:{len(groups) + 1}"
        key = f"{cli}/{label}"
        source, best = max(members, key=lambda member: priority(member[1].get("quota") or {}))
        groups[key] = {"node": source, "quota": best.get("quota") or {},
                       "nodes": [n for n, _ in members], "grouped_by": method}
        for _, entry in members:
            entry.pop("quota", None)
            entry["quota_ref"] = key
    return {"nodes": reports, "accounts": groups}


def _local_inventory(root, refresh, stop=None):
    """定时刷新和按需查询共享快照。锁内再次检查，合并多个 MCP 客户端的并发探测。"""
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = root / "inventory.json"
    requested = time.time()
    with jobs._guard(root / "inventory.lock"):
        cached = io._read_json(path)
        if isinstance(cached, dict) and isinstance(cached.get("inventory"), dict):
            checked = cached.get("checked_at")
            if (type(checked) in (float, int) and 0 <= time.time() - checked < INTERVAL
                    and (not refresh or checked >= requested)):
                return checked, agent_nodes.clean_inventory(cached["inventory"], agent_probes.CLIS)
        raw = agent_probes.inventory(stop=stop)
        data = agent_nodes.clean_inventory(raw, agent_probes.CLIS)
        checked = time.time()
        if stop is None or not stop.is_set():
            io._write_json_atomic(path, {"checked_at": checked, "inventory": data})
        return checked, data


def inventory(root, *, node="local", refresh=False, cli=None, timeout=20):
    """只列出已安装且允许公开的适配器。旧版远端只有名称，其他字段保持未知。"""
    if directory_policy() is not None:
        raise ValueError("目录版不提供节点清单")
    if cli is not None and cli not in agent_probes.CLIS:
        raise ValueError("不支持的 CLI")

    def fetch(name):
        if name == "local":
            checked, data = _local_inventory(root, refresh)
            status = "online"
        else:
            item = agent_nodes.get(root, name)
            health = item["health"]
            if refresh or health.get("status") == "unknown":
                health = agent_nodes.manage(root, action="check", node=name, timeout=timeout)["health"]
            status = health.get("status", "unknown")
            if status != "online":
                return {"node": name, "status": status, "error": health.get("error"),
                        "checked_at": health.get("checked_at"), "stale": True, "clis": [], "inventory": {}}
            checked = health.get("inventory_checked_at")
            names = health.get("clis", [])
            data = agent_nodes.clean_inventory(health.get("inventory", {}), names)
            for key in agent_probes.CLIS:
                if key in names and key not in data:
                    data[key] = dict(installed=True, runnable=None, supported=None, auth="unknown", version=None)
        if cli is not None:
            data = {cli: data[cli]} if cli in data else {}
        return {"node": name, "status": status, "checked_at": checked,
                "stale": type(checked) not in (float, int) or not 0 <= time.time() - checked < INTERVAL,
                "clis": list(data), "inventory": data}

    if node != "all":
        return {"nodes": [fetch(node)]}

    def safe_fetch(name):
        try:
            return fetch(name)
        except (OSError, ValueError):
            return {"node": name, "status": "unknown", "stale": True, "clis": [], "inventory": {},
                    "error": "无法读取该节点的 CLI 清单"}

    with ThreadPoolExecutor(max_workers=5) as pool:
        return {"nodes": list(pool.map(safe_fetch, ["local", *agent_nodes.enabled(root)]))}


def refresh(root, stop, *, inventory_only=False):
    if directory_policy() is not None:
        raise ValueError("目录版不运行用量和节点采集器")
    import agent_usage
    workers = []

    def run(name, fn, args):
        if stop.is_set():
            return
        try:
            fn(*args)
        except Exception as exc:
            logger.warning("刷新失败 %s (%s)", name, type(exc).__name__)

    # 每个节点有独立 SSH 超时。MCP 关闭时不能被不可达节点拖住退出。
    def launch(name, fn, *args):
        worker = threading.Thread(target=run, args=(name, fn, args), daemon=True)
        worker.start()
        workers.append(worker)

    if not inventory_only:
        launch("local usage", agent_usage.refresh_due, root, stop)
    launch("local inventory", _local_inventory, root, True, stop)
    for name in agent_nodes.enabled(root):
        launch(name, agent_ssh.call, root, name, "hello" if inventory_only else "refresh", {}, 45)
    for worker in workers:
        while worker.is_alive() and not stop.is_set():
            worker.join(.2)


def watch(root, stop=None, *, interval=INTERVAL):
    """每个数据根每分钟刷新一次。兼容仍在运行的 0.10 客户端，其时钟只覆盖用量。"""
    if directory_policy() is not None:
        raise ValueError("目录版不运行用量采集器")
    stop = stop or threading.Event()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = root / "usage-tick.json"
    while not stop.is_set():
        delay = interval
        try:
            inventory_only = False
            with jobs._guard(root / "usage-tick.lock"):
                last = io._read_json(stamp) or {}
                now = time.monotonic()
                delta = now - last.get("tick", -interval)
                due = not (0 <= delta < interval and abs(time.time() - last.get("time", 0) - delta) < interval)
                if due:
                    io._write_json_atomic(stamp, {"tick": now, "time": time.time(), "inventory": True})
                else:
                    delay -= delta
                    if not last.get("inventory"):
                        # 旧服务先取得本轮用量时钟。稍后补一次清单，不重查账号或推迟下一轮。
                        grace = min(5, interval / 4)
                        if delta < grace:
                            delay = grace - delta
                        else:
                            io._write_json_atomic(stamp, {**last, "inventory": True})
                            inventory_only = True
            if due or inventory_only:
                refresh(root, stop, inventory_only=inventory_only)
                delay -= time.monotonic() - now
        except Exception as exc:
            logger.warning("用量时钟失败 (%s)", type(exc).__name__)
        stop.wait(max(0.01, delay))


if __name__ == "__main__":
    import argparse
    import cli_env
    parser = argparse.ArgumentParser(description="独立的 CLI Agent Runner 每分钟用量刷新服务")
    parser.add_argument("--once", action="store_true", help="执行一次到期检查")
    args = parser.parse_args()
    if args.once:
        refresh(cli_env.resolve_data_dir(), threading.Event())
    else:
        watch(cli_env.resolve_data_dir())
