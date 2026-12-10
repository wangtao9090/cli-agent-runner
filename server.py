#!/usr/bin/env python3
"""CLI Agent Runner 的 stdio MCP 入口。"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from typing import Any

from mcp import types
from mcp.server import Server
from mcp.server.stdio import stdio_server

import agent_runner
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
    return [
        types.Tool(
            name="agent",
            title="CLI Agent 任务",
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True),
            description=(
                "派发任务给本机 CLI 子代理，或凭 job 查询、等待和取消。新任务需提供 cli、prompt 和绝对 cwd。"
                + permission_help + "先用 agent_models 查看模型和推理强度。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "cli": cli_schema,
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
                },
                "required": ["job_id", "state", "session_id", "orphaned"],
            },
        ),
        types.Tool(
            name="agent_models",
            title="CLI 模型目录",
            annotations=types.ToolAnnotations(readOnlyHint=False, destructiveHint=False, openWorldHint=True),
            description=(
                "查询本机 CLI 的可用模型、推理强度和刷新状态。省略 cli 时查询全部已启用的 CLI。"
                "传 refresh=true 立即刷新，省略时查询缓存。服务启动时和运行期间每 24 小时自动刷新。"
            ),
            inputSchema={
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "cli": cli_schema,
                    "refresh": {"type": "boolean", "default": False},
                },
            },
        ),
    ]


def _start_job(args: dict[str, Any]) -> str:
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
        worktree=args.get("worktree", False),
    )
    request, notices = catalog.prepare(request)
    return agent_runner.start(request, worktree=args.get("worktree", False), notices=tuple(notices))


async def dispatch(args: dict[str, Any]) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    job = args.get("job")
    if job:
        if args.keys() - {"job", "wait_sec", "cancel"}:
            raise ValueError("查询或取消已有任务时只传 job、wait_sec 或 cancel")
        if args.get("cancel"):
            return await loop.run_in_executor(_cancel_workers, agent_runner.cancel_job, job)
    else:
        if args.get("cancel"):
            raise ValueError("取消需要提供 job")
        job = await asyncio.to_thread(_start_job, args)

    deadline = loop.time() + args.get("wait_sec", DEFAULT_WAIT_SEC)
    while True:
        status = await asyncio.to_thread(agent_runner.job_status, job)
        remaining = deadline - loop.time()
        if status["state"] != "running" or remaining <= 0 or status["orphaned"]:
            return status
        await asyncio.sleep(min(remaining, .1))


@app.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> (
    list[types.TextContent] | tuple[list[types.TextContent], dict[str, Any]] | types.CallToolResult
):
    try:
        if name == "agent":
            status = await dispatch(arguments)
            result = status["result"] or {}
            text = agent_runner.format_status(status)
            return [types.TextContent(type="text", text=text)], {
                "job_id": status["id"],
                "state": status["state"],
                "session_id": result.get("session_id") if status["state"] == "done" else None,
                "orphaned": status["orphaned"],
            }
        if name == "agent_models":
            entries = await asyncio.to_thread(catalog.list, arguments.get("cli"), arguments.get("refresh", False))
            text = json.dumps(entries, ensure_ascii=False)
            return [types.TextContent(type="text", text=text)]
        raise ValueError(f"未知工具：{name}")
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
    try:
        async with stdio_server() as (read, write):
            await app.run(read, write, app.create_initialization_options())
    finally:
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
