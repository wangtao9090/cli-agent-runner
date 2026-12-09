"""用真实 MCP stdio 与模拟 Codex 演示只读后台任务和续聊。"""
from __future__ import annotations

import asyncio
import json
import re
import shlex
import sys
import tempfile
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
from helpers import make_fake_cli, read_calls, set_behavior

MODEL = "demo-model"
SESSION = "00000000-1111-4222-8333-444444444444"
FIRST_ANSWER = "The sample project tracks a shopping list."
SECOND_ANSWER = "The list contains apples and rice."


def prepare_codex(root: Path) -> Path:
    fixture = make_fake_cli(root / "mock", "fake_codex.py")
    launcher = fixture.with_name("codex")
    # 显式引用解释器和参数，允许源码或虚拟环境路径包含空格。
    launcher.write_text(
        f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(fixture))} \"$@\"\n",
        encoding="utf-8",
    )
    launcher.chmod(0o700)

    catalog = {"models": [{
        "slug": MODEL,
        "display_name": "Demo model",
        "supported_reasoning_levels": [{"effort": "low"}],
        "default_reasoning_level": "low",
    }]}
    routes = [
        {"prefix": ["--version"], "stdout": "codex-cli 1.2.3\n"},
        {"prefix": ["debug", "models"], "stdout": json.dumps(catalog)},
    ]
    for prefix, answer in ((["exec", "resume"], SECOND_ANSWER), (["exec"], FIRST_ANSWER)):
        routes.append({"prefix": prefix, "events": [
            {"type": "thread.started", "thread_id": SESSION},
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
            {"type": "turn.completed"},
        ]})
    set_behavior(fixture, routes=routes, exit_code=1)
    return launcher


async def call(session: ClientSession, name: str, arguments: dict) -> str:
    result = await session.call_tool(name, arguments)
    text = "\n".join(part.text for part in result.content if part.type == "text")
    if result.isError or not text or text.startswith("❌"):
        raise RuntimeError(f"{name} failed: {text}")
    return text


def returned_id(text: str, pattern: str) -> str:
    match = re.search(pattern, text, flags=re.MULTILINE)
    if not match:
        raise RuntimeError(f"No expected ID in MCP response: {text}")
    return match.group(1)


async def demo(root: Path) -> None:
    project = root / "sample-project"
    home = root / "home"
    tmp = root / "tmp"
    for path in (project, home, tmp):
        path.mkdir()
    (project / "shopping.txt").write_text("apples\nrice\n", encoding="utf-8")

    # 服务启动时也会探测供应商，所以把全部 CLI 绑定到模拟程序或失败替身。
    other_clis = ("COPILOT", "AGY", "DOUBAO", "CLAUDE", "CODEBUDDY")
    env = {f"{cli}_BIN": str(root / "disabled-cli") for cli in other_clis}
    codex = prepare_codex(root)
    env.update(
        CODEX_BIN=str(codex),
        HOME=str(home),
        PATH="/usr/bin:/bin",
        TMPDIR=str(tmp),
        CODEX_HOME=str(home / ".codex"),
        CLI_AGENT_RUNNER_DATA_DIR=str(root / "state"),
        CLI_AGENT_RUNNER_TIMEOUT="10",
        PYTHONDONTWRITEBYTECODE="1",
    )
    params = StdioServerParameters(command=sys.executable, args=[str(ROOT / "server.py")], env=env, cwd=project)
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            handshake = await session.initialize()
            if handshake.serverInfo.name != "cli-agent-runner":
                raise RuntimeError("Unexpected MCP server")
            print("Connected to CLI Agent Runner (simulated Codex, temporary workspace).")

            models = json.loads(await call(session, "agent_models", {"cli": "codex", "refresh": True}))
            model = next((item for item in models[0]["models"] if item["id"] == MODEL), None)
            if model is None:
                raise RuntimeError("The demo model was not listed")
            print(f"1. Model listed: {model['id']} (reasoning: {model['default_effort']})")

            target = {"cli": "codex", "cwd": str(project), "model": model["id"], "effort": model["default_effort"]}
            queued = await call(session, "agent", {
                **target, "mode": "read", "prompt": "What does this project track?", "wait_sec": 0,
            })
            job = returned_id(queued, r"^任务号：(ag-[\w-]+)$")
            print(f"2. Dispatched read-only job: {job}")

            result = await call(session, "agent", {"job": job, "wait_sec": 10})
            session_id = returned_id(result, r"^会话号：([\w.:-]+)$")
            if FIRST_ANSWER not in result:
                raise RuntimeError(f"Unexpected job result: {result}")
            print(f"3. Retrieved result: {FIRST_ANSWER}")

            resumed = await call(session, "agent", {
                **target, "session": session_id, "prompt": "What is on that list?", "wait_sec": 10,
            })
            if SECOND_ANSWER not in resumed or returned_id(resumed, r"^会话号：([\w.:-]+)$") != session_id:
                raise RuntimeError(f"Unexpected follow-up result: {resumed}")
            jobs = [entry for entry in read_calls(codex) if entry["argv"][1:2] == ["exec"]]
            if (len(jobs) != 2 or any(entry["cwd"] != str(project) for entry in jobs)
                    or "read-only" not in jobs[0]["argv"]
                    or jobs[1]["argv"][2] != "resume"
                    or session_id not in jobs[1]["argv"]
                    or 'sandbox_mode="read-only"' not in jobs[1]["argv"]):
                raise RuntimeError("Expected two read-only Codex calls in the same directory")
            print(f"4. Resumed session {session_id}: {SECOND_ANSWER}")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="cli-agent-runner-demo-") as directory:
        asyncio.run(asyncio.wait_for(demo(Path(directory).resolve()), timeout=30))
