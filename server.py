#!/usr/bin/env python3
"""CLI Agent Runner 的 stdio MCP 入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import threading
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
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

PROJECT = tomllib.loads(Path(__file__).with_name("pyproject.toml").read_text(encoding="utf-8"))["project"]
app = Server(PROJECT["name"], version=PROJECT["version"])
catalog = Catalog()
logger = logging.getLogger(__name__)

DEFAULT_WAIT_SEC = 30
MAX_WAIT_SEC = 1500
# 目录刷新和派发前置检查可能阻塞。取消使用独立线程执行。
_cancel_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="runner-cancel")
_SETUP_CHOICES = ["local", "ssh", "later"]
_SETUP_GUIDE = (
    "首次加载 CLI Agent Runner。请先询问用户选择仅本机、配置 SSH 节点或稍后配置，"
    "用 agent_nodes(action='setup', choice='local'|'ssh'|'later') 保存选择。"
    "也可调用 agent_nodes(action='setup', interactive=true) 请求表单。"
    "无需选择即可用本机。仅在用户明确选择后发现 SSH 别名，逐台确认后才登记。"
    "用 agent_nodes(action='inventory') 查询检测到的 CLI。不要索取密码或密钥。"
)


def startup_instructions(root):
    if directory_policy() is not None:
        return None
    try:
        state = agent_nodes.setup(root)
    except (ValueError, OSError):
        return "节点设置无法读取，请检查用户数据目录。仍可使用本机任务。"
    if state["completed"]:
        return None
    if state["state"] == "ssh":
        return state["guidance"]
    return _SETUP_GUIDE


async def setup_nodes(root, *, choice=None, interactive=False):
    if interactive and choice is not None:
        raise ValueError("interactive 与 choice 只能选一个")
    state = await asyncio.to_thread(agent_nodes.setup, root, choice)
    if not interactive or state["completed"] or state["state"] == "ssh":
        return state
    # 仅显式进入配置时请求表单。初始化、工具枚举及普通任务均不等待交互。
    ctx = app.request_context
    capability = getattr(ctx.session.client_params.capabilities, "elicitation", None)
    if getattr(capability, "form", None) is None or not hasattr(ctx.session, "elicit_form"):
        return {**state, "form": "unsupported", "choices": _SETUP_CHOICES}
    schema = {"type": "object", "required": ["choice"], "properties": {
        "choice": {"type": "string", "title": "执行位置", "enum": _SETUP_CHOICES,
                   "description": "local 仅本机，ssh 选择可信节点，later 稍后配置"}}}
    try:
        async with asyncio.timeout(45):
            result = await ctx.session.elicit_form(
                message="选择 CLI Agent Runner 的执行位置。配置 SSH 时还需逐台确认，当前不会连接。",
                requestedSchema=schema, related_request_id=ctx.request_id)
    except Exception:
        return {**state, "form": "unavailable", "choices": _SETUP_CHOICES}
    if result.action != "accept":
        return {**state, "form": result.action}
    content = result.content or {}
    if set(content) != {"choice"} or content.get("choice") not in _SETUP_CHOICES:
        raise ValueError("配置选择无效，没有保存")
    return await asyncio.to_thread(agent_nodes.setup, root, content["choice"])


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
        management_tool("agent_usage", "查询任务用量、账号额度和预算。每 60 秒刷新，refresh=true 立即刷新。"
                        "node=all 查询全部启用节点，按 quota_ref 从 accounts 读取共享额度，避免重复计算。"
                        "Antigravity 按模型组展示。CodeBuddy 的 session_costs 为会话累计，不能叠加到任务用量。"
                        "未知不代表零。时间含 since 不含 until。", {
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
        management_tool("agent_nodes", "setup 查看首次配置，用户可选择 local、ssh 或 later，interactive=true 请求表单。"
                        "inventory 查看自动检测的 CLI、可执行性、登录和版本状态，默认仅本机，node=all 含已启用节点。"
                        "discover 仅读取本机 SSH 别名。仅在用户确认具体机器后 register。"
                        "仅登记已信任的设备。register 需要 node，host 是 SSH 别名，默认仅允许 read。"
                        "check 可传 cli、cwd、mode 检查远端环境，不能保证真实推理成功。", {
            "action": {"enum": ["setup", "inventory", "list", "discover", "register", "check", "enable", "disable", "remove"]},
            "choice": {"enum": _SETUP_CHOICES}, "interactive": boolean,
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
            action = params.pop("action", "list")
            if action == "setup":
                if "node" in arguments or params.keys() - {"choice", "interactive"}:
                    raise ValueError("setup 仅接受 choice 或 interactive")
                data = await setup_nodes(root, **params)
            elif action == "inventory":
                if params.keys() - {"refresh", "cli", "timeout"}:
                    raise ValueError("inventory 仅接受 node、cli、refresh 和 timeout")
                data = await asyncio.to_thread(agent_service.inventory, root, node=node, **params)
            else:
                if {"choice", "interactive"} & params.keys():
                    raise ValueError("只有 setup 接受 choice 或 interactive")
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
    app.instructions = startup_instructions(catalog.root)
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
