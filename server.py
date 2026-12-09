#!/usr/bin/env python3
"""CLI Agent Runner 的 stdio MCP 入口。"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import suppress
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import agent_runner
from agent_adapters import CLI_NAMES
from agent_catalog import Catalog
from cli_env import DATA_DIR_ENV

app = Server("cli-agent-runner")
catalog = Catalog()
logger = logging.getLogger(__name__)

DEFAULT_WAIT_SEC = 30
MAX_WAIT_SEC = 1500


@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="agent",
            description=(
                "派发任务给本机 CLI 子代理，或凭 job 查询、等待和取消。新任务需提供 cli、prompt 和绝对 cwd。"
                "新任务省略 mode 时用 full（本机原生全权限，可写工作目录外）。"
                "续聊省略 mode 时沿用原档位。需要只读或受限编辑时，显式提供 read 或 write。"
                "先用 agent_models 查看模型和推理强度。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "cli": {"type": "string", "enum": list(CLI_NAMES)},
                    "prompt": {"type": "string", "minLength": 1, "description": "完整任务书和授权范围"},
                    "cwd": {"type": "string", "minLength": 1, "description": "工作目录的绝对路径"},
                    "mode": {
                        "type": "string",
                        "enum": ["read", "write", "full"],
                        "description": "read 只读，write 需 Git 仓库，full 为原生全权限。续聊沿用原档位。",
                    },
                    "model": {"type": "string", "minLength": 1},
                    "effort": {"type": "string", "minLength": 1},
                    "session": {"type": "string", "minLength": 1, "description": "CLI Agent Runner 已登记的 CLI 会话号"},
                    "worktree": {"type": "boolean", "default": False, "description": "从当前 HEAD 新建独立工作树"},
                    "job": {"type": "string", "minLength": 1, "description": "查询、等待或取消的任务号"},
                    "wait_sec": {"type": "integer", "minimum": 0, "maximum": MAX_WAIT_SEC, "default": DEFAULT_WAIT_SEC},
                    "cancel": {"type": "boolean", "default": False},
                },
            },
        ),
        types.Tool(
            name="agent_models",
            description=(
                "查询本机 CLI 的可用模型、推理强度和刷新状态。省略 cli 时查询全部。"
                "传 refresh=true 立即刷新，省略时查询缓存。服务启动时和运行期间每 24 小时自动刷新。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "cli": {"type": "string", "enum": list(CLI_NAMES)},
                    "refresh": {"type": "boolean", "default": False},
                },
            },
        ),
    ]


def dispatch(args: dict[str, Any]) -> str:
    wait = args.get("wait_sec", DEFAULT_WAIT_SEC)
    job = args.get("job")
    if job:
        if args.keys() - {"job", "wait_sec", "cancel"}:
            raise ValueError("查询或取消已有任务时只传 job、wait_sec 或 cancel")
        if args.get("cancel"):
            return agent_runner.format_status(agent_runner.cancel_job(job))
        return agent_runner.format_status(agent_runner.wait_job(job, wait))

    if args.get("cancel"):
        raise ValueError("取消需要提供 job")
    if missing := [key for key in ("cli", "prompt", "cwd") if not args.get(key)]:
        raise ValueError(f"新任务缺少参数：{', '.join(missing)}")

    request = agent_runner.resolve_request(
        cli=args["cli"],
        prompt=args["prompt"],
        cwd=args["cwd"],
        mode=args.get("mode"),
        model=args.get("model"),
        effort=args.get("effort"),
        session=args.get("session"),
    )
    request, notices = catalog.prepare(request)
    job = agent_runner.start(request, worktree=args.get("worktree", False), notices=tuple(notices))
    return agent_runner.format_status(agent_runner.wait_job(job, wait))


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> list[types.TextContent]:
    try:
        if name == "agent":
            text = await asyncio.to_thread(dispatch, arguments)
        elif name == "agent_models":
            entries = await asyncio.to_thread(catalog.list, arguments.get("cli"), arguments.get("refresh", False))
            text = json.dumps(entries, ensure_ascii=False)
        else:
            raise ValueError(f"未知工具：{name}")
    except ValueError as exc:
        text = f"❌ {exc}"
    except Exception as exc:
        logger.error("CLI Agent Runner 工具调用失败（%s）", type(exc).__name__)
        text = f"❌ CLI Agent Runner 内部错误（{type(exc).__name__}）"
    return [types.TextContent(type="text", text=text)]


async def main() -> None:
    # 任务、会话和写锁沿用本次启动时目录缓存选定的物理根。
    os.environ[DATA_DIR_ENV] = str(catalog.root)
    refresh = asyncio.create_task(catalog.run_periodic())
    try:
        async with stdio_server() as (read, write):
            await app.run(read, write, app.create_initialization_options())
    finally:
        refresh.cancel()
        with suppress(asyncio.CancelledError):
            await refresh


if __name__ == "__main__":
    asyncio.run(main())
