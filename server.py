#!/usr/bin/env python3
"""CLI Agent Runner 的 stdio MCP 入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import agent_runner
import agent_service
import agent_remote
import agent_nodes
import agent_ssh
import agent_usage
from agent_adapters import ACCOUNT_UNTESTED
from agent_catalog import Catalog
from cli_env import DATA_DIR_ENV, DIRECTORY_FLAG, directory_policy, enable_directory_mode

app = Server("cli-agent-runner")
catalog = Catalog()
logger = logging.getLogger(__name__)

DEFAULT_WAIT_SEC = 30
MAX_WAIT_SEC = 1500
# 目录刷新和派发前置检查可能阻塞。取消使用独立线程执行。
_cancel_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="runner-cancel")


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    policy = directory_policy()
    cli_schema = {"type": "string"}
    if catalog.clis:
        cli_schema["enum"] = list(catalog.clis)
    permission_help = (
        "新任务仅支持只读，不创建工作树。仅可查看、取消和续聊目录版任务。" if policy else
        "常规适配器的新任务省略 mode 时用 full。full 使用 CLI 原生全权限，可能写入工作目录外。"
        "续聊省略 mode 时沿用原档位。"
    )
    if not policy:
        permission_help += (f"{'、'.join(ACCOUNT_UNTESTED)} 尚待真实账号测试，"
                            "新任务须显式选择 read、write 或 full，暂不支持创建工作树。")
    node = {"type": "string", "minLength": 1, "description": "本机 local 或已登记的 SSH 节点名称"}
    remote = {} if policy else {"node": node}
    if not policy:
        permission_help += " 远端首次派发必须显式传 mode。使用 request_id 可去重并按 node 与 request_id 查回。"
    tools = [
        types.Tool(
            name="agent",
            title="CLI Agent 任务",
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
            description=(
                "派发 CLI 子代理任务，或凭 job 查询、等待和取消。新任务需提供 cli、prompt 和绝对 cwd。"
                + permission_help + "先用 agent_models 查看模型和推理强度。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    **remote, "cli": cli_schema,
                    "prompt": {"type": "string", "minLength": 1, "description": "完整任务书和授权范围"},
                    "cwd": {"type": "string", "minLength": 1, "description": "工作目录的绝对路径"},
                    "mode": {
                        "type": "string",
                        "enum": ["read"] if policy else ["read", "write", "full"],
                        "description": (
                            "目录版仅支持 read。" if policy else
                            "read 只读，write 需 Git 仓库，编辑权限由 CLI 决定，可能允许仓库外写入。"
                            "full 为 CLI 原生全权限，仍受账户和组织策略约束。续聊沿用原档位。"
                        ),
                    },
                    "model": {"type": "string", "minLength": 1},
                    "effort": {"type": "string", "minLength": 1},
                    "session": {"type": "string", "minLength": 1, "description": "CLI Agent Runner 已登记的 CLI 会话号"},
                    **({} if policy else {"worktree": {
                        "type": "boolean", "default": False, "description": "从当前 HEAD 新建独立工作树",
                    }}),
                    **({} if policy else {
                        "request_id": {"type": "string", "pattern": "^[A-Za-z0-9_-]{1,96}$"},
                        "offset": {"type": "integer", "minimum": 0, "description": "读取完整结果，按字符偏移分页"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 65536},
                    }),
                    "job": {"type": "string", "minLength": 1, "description": "查询、等待或取消的任务号"},
                    "wait_sec": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SEC, "default": DEFAULT_WAIT_SEC},
                    "cancel": {"type": "boolean", "default": False},
                },
            },
            outputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "job_id": {"type": "string"},
                    "state": {"enum": ["running", "done", "failed", "timeout", "cancelled", "lost"]},
                    "session_id": {"type": ["string", "null"]},
                    "orphaned": {"type": "boolean"},
                    **({} if policy else {
                        "node": {"type": "string"}, "request_id": {"type": "string"},
                        "usage": {"type": "object"}, "page": {"type": "object"},
                        "connection_error": {"type": "string"}, "usage_error": {"type": "string"},
                    }),
                },
                "required": ["job_id", "state", "session_id", "orphaned"],
            },
        ),
        types.Tool(
            name="agent_models",
            title="CLI 模型目录",
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
            description=(
                "查询 CLI 的可用模型、推理强度和刷新状态。省略 cli 时查询全部已启用的 CLI。"
                "传 refresh=true 立即刷新，省略时查询缓存。服务启动时和运行期间每 24 小时自动刷新。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    **remote, "cli": cli_schema,
                    "refresh": {"type": "boolean", "default": False},
                },
            },
        ),
    ]
    if policy:
        return tools
    string = {"type": "string", "minLength": 1}
    boolean = {"type": "boolean"}
    timestamp = {"type": ["string", "number"], "description": "Unix 秒或 ISO 8601 时间"}
    profile = {"enum": ["default", "read", "write", "full"]}
    modes = {"enum": ["read", "write", "full"]}

    def management_tool(name, description, props, required=(), destructive=True):
        return types.Tool(
            name=name, description=description,
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=destructive, openWorldHint=True),
            inputSchema={"type": "object", "additionalProperties": False, "required": list(required),
                         "properties": {"node": node, "cli": cli_schema, **props}},
        )

    tools.extend([
        management_tool("agent_usage", "查看任务消耗、账户剩余额度和预算。每 60 秒更新。node=all 查询全部启用节点。"
                        "refresh=true 立即刷新。未知不代表零。时间含 since 不含 until。", {
            "refresh": boolean, "model": string, "session": string, "job": string,
            "since": timestamp, "until": timestamp, "profile": profile,
        }, destructive=False),
        management_tool("agent_manage", "查看、暂停或恢复指定 CLI，设置或清除执行节点的 UTC 周期预算。"
                        "达到预算仅拦截后续派发。threshold 为预警百分比。", {
            "action": {"enum": ["show", "pause", "resume", "set_budget", "clear_budget"]},
            "window": {"enum": ["day", "week", "month"]}, "profile": profile,
            "metric": {"enum": ["tokens", "jobs", "requests", "cost_usd"]},
            "limit": {"type": "number", "exclusiveMinimum": 0},
            "threshold": {"type": "number", "minimum": 0, "maximum": 100},
        }, ("cli", "action")),
        management_tool("agent_nodes", "发现本机 SSH 别名，登记、停用或检查授权节点。"
                        "仅登记已信任的设备。register 需要 node，host 是 SSH 别名，默认仅允许 read。"
                        "check 可传 cli、cwd、mode 检查远端环境，不能保证真实推理成功。", {
            "action": {"enum": ["list", "discover", "register", "check", "enable", "disable", "remove"]},
            "runtime": {"enum": ["windows", "posix", "wsl"]}, "host": string, "runner": string,
            "python": string, "distro": string, "mode": modes, "cwd": string, "refresh": boolean,
            "modes": {"type": "array", "items": modes, "minItems": 1, "uniqueItems": True},
            "allow_manage": boolean, "timeout": {"type": "integer", "minimum": 1, "maximum": 120},
        }),
    ])
    return tools


async def dispatch(args: dict[str, Any]) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    node, args = agent_service.route(args)
    if "limit" in args and "offset" not in args:
        raise ValueError("limit 需要同时提供 offset")
    if node != "local":
        workers = _cancel_workers if args.get("cancel") else None
        return await loop.run_in_executor(workers, agent_service.remote_job, catalog.root, node, args)
    if "request_id" in args:
        raise ValueError("request_id 用于远端节点")
    job = args.get("job")
    if job:
        if args.keys() - {"job", "wait_sec", "cancel", "offset", "limit"} or "offset" in args and args.get("cancel"):
            raise ValueError("查询或取消已有任务时只传 job、wait_sec、cancel 或分页参数")
        if args.get("cancel"):
            return await loop.run_in_executor(_cancel_workers, agent_runner.cancel_job, job)
    else:
        if args.get("cancel") or "offset" in args:
            raise ValueError("取消或分页需要提供 job")
        job = await asyncio.to_thread(agent_remote.launch, catalog, args)

    deadline = loop.time() + args.get("wait_sec", DEFAULT_WAIT_SEC)
    while True:
        status = await asyncio.to_thread(agent_runner.job_status, job)
        remaining = deadline - loop.time()
        if status["state"] != "running" or remaining <= 0 or status["orphaned"]:
            if "offset" in args:
                status["page"] = agent_remote.page(status, args["offset"], args.get("limit", 16384))
            return status
        await asyncio.sleep(min(remaining, .1))


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> (
    list[types.TextContent] | tuple[list[types.TextContent], dict[str, Any]] | types.CallToolResult
):
    try:
        if directory_policy() and (name not in ("agent", "agent_models")
                                   or {"node", "offset", "limit", "request_id"} & arguments.keys()):
            raise ValueError("目录版仅支持本地只读任务和模型目录")
        if name == "agent":
            status = await dispatch(arguments)
            result = status["result"] or {}
            text = agent_runner.format_status(status)
            if status.get("connection_error"):
                text = "连接中断，以下为上次确认的状态。" + status["connection_error"] + "\n" + text
            if status.get("page"):
                text = json.dumps(status["page"], ensure_ascii=False)
            extras = {}
            if not directory_policy():
                extras.update({k: status[k] for k in ("node", "request_id", "connection_error", "page")
                               if status.get(k) is not None})
                extras.update({k: result[k] for k in ("usage", "usage_error") if result.get(k)})
            return [types.TextContent(type="text", text=text)], {
                **extras,
                "job_id": status["id"],
                "state": status["state"],
                "session_id": result.get("session_id") if status["state"] == "done" else None,
                "orphaned": status["orphaned"],
            }
        root = catalog.root
        params = dict(arguments)
        node = params.pop("node", "local")
        if name == "agent_models":
            if node == "local":
                data = await asyncio.to_thread(catalog.list, params.get("cli"), params.get("refresh", False))
            else:
                data = (await asyncio.to_thread(agent_ssh.call, root, node, "models", params, 120))["models"]
        elif name == "agent_nodes":
            data = await asyncio.to_thread(agent_nodes.manage, root, **arguments)
        elif name == "agent_usage":
            data = await asyncio.to_thread(agent_service.usage, root, arguments)
        elif name == "agent_manage":
            if node == "local":
                data = await asyncio.to_thread(agent_usage.manage, root, **params)
            else:
                data = await asyncio.to_thread(agent_ssh.call, root, node, "manage", params, 30)
        else:
            raise ValueError(f"未知工具：{name}")
        content = [types.TextContent(type="text", text=json.dumps(data, ensure_ascii=False))]
        return (content, data) if isinstance(data, dict) else content
    except ValueError as exc:
        text = f"❌ {exc}"
    except Exception as exc:
        logger.error("CLI Agent Runner 工具调用失败（%s）", type(exc).__name__)
        text = f"❌ CLI Agent Runner 内部错误（{type(exc).__name__}）"
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], isError=True)


async def main() -> None:
    # 任务、会话和写锁沿用本次启动时目录缓存选定的物理根。
    if directory_policy() is None:
        os.environ[DATA_DIR_ENV] = str(catalog.root)
    refresh = asyncio.create_task(catalog.run_periodic())
    stop = threading.Event()
    if directory_policy() is None:
        # 独立线程避免网络延迟占用 MCP 取消或等待工作线程。
        threading.Thread(target=agent_service.watch, args=(catalog.root, stop),
                         name="runner-usage", daemon=True).start()
    try:
        async with stdio_server() as (read, write):
            await app.run(read, write, app.create_initialization_options())
    finally:
        stop.set()
        refresh.cancel()
        with suppress(asyncio.CancelledError):
            await refresh


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(DIRECTORY_FLAG, action="store_true", help="启动目录版只读服务")
    if parser.parse_args().directory_mode:
        try:
            policy = enable_directory_mode()
        except ValueError as exc:
            parser.error(str(exc))
        catalog = Catalog(enabled_clis=policy.clis)
    asyncio.run(main())
