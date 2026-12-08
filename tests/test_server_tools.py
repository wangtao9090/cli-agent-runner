"""通过真实的 stdio 协议起服务进程，检查 11 个工具都已注册、Codex 和 Antigravity 能走通。

全部用假命令（CODEX_BIN / AGY_BIN 指向 helpers.make_fake_cli 造的脚本），不调用真实命令。
每次客户端交互都包在 asyncio.wait_for 里，卡住会让测试失败而不是拖住整套测试。
"""
import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import helpers

ROOT = Path(__file__).resolve().parent.parent
EXPECTED_TOOLS = {
    "copilot", "copilot_review", "doubao_models", "doubao", "novel_deai",
    "antigravity_models", "antigravity_research", "antigravity_analyze_file", "antigravity_write_doc",
    "codex", "codex_review",
}
STEP_TIMEOUT = 60  # 单步等待上限（秒）
OK_MESSAGE = "答案\nSTATUS: done\nFILES: none\nTESTS: none\nNOTES: none"


class StdioServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.codex = helpers.make_fake_cli(self.tmp / "bin", "codex")
        self.agy = helpers.make_fake_cli(self.tmp / "agybin", "agy")
        helpers.set_behavior(self.codex, last_message=OK_MESSAGE)
        self.params = StdioServerParameters(
            command=sys.executable,
            args=[str(ROOT / "server.py")],
            env={**os.environ,
                 "AGY_BIN": str(self.agy),
                 "CODEX_BIN": str(self.codex),
                 "AI_CREW_CODEX_JOBS_DIR": str(self.tmp / "jobs"),
                 "CODEX_HOME": str(self.tmp / "codex_home")},
        )

    async def _with_session(self, body):
        """起服务进程、初始化、跑 body(session)；退出时服务进程随之结束。"""
        async def run():
            async with stdio_client(self.params) as (read, write):
                async with ClientSession(read, write) as session:
                    await asyncio.wait_for(session.initialize(), STEP_TIMEOUT)
                    return await body(session)
        return await asyncio.wait_for(run(), STEP_TIMEOUT * 2)

    @staticmethod
    def _text(result) -> str:
        return "\n".join(c.text for c in result.content if getattr(c, "type", "") == "text")

    async def test_stdio_lists_all_tools(self):
        async def body(session):
            return await asyncio.wait_for(session.list_tools(), STEP_TIMEOUT)
        result = await self._with_session(body)
        names = [t.name for t in result.tools]
        self.assertEqual(set(names), EXPECTED_TOOLS)
        self.assertEqual(len(names), 11)

    async def test_stdio_codex_roundtrip(self):
        repo = helpers.make_git_repo(self.tmp / "repo")

        async def body(session):
            return await asyncio.wait_for(session.call_tool(
                "codex", {"prompt": "问题", "cwd": str(repo), "wait_sec": 20}), STEP_TIMEOUT)
        text = self._text(await self._with_session(body))
        self.assertIn("✅ Codex 完成", text)

    async def test_stdio_server_not_blocked_by_long_call(self):
        repo = helpers.make_git_repo(self.tmp / "repo")
        helpers.set_behavior(self.codex, sleep=3, last_message=OK_MESSAGE)
        finished = []

        async def body(session):
            async def call(tag, args):
                result = await asyncio.wait_for(session.call_tool("codex", args), STEP_TIMEOUT)
                finished.append(tag)
                return self._text(result)

            slow = asyncio.create_task(call("slow", {"prompt": "问题", "cwd": str(repo), "wait_sec": 10}))
            await asyncio.sleep(0.5)  # 让慢调用先发出去
            quick = asyncio.create_task(call("quick", {"job": "cx-20200101-000000-abcdef"}))
            return await asyncio.gather(slow, quick)
        slow_text, quick_text = await self._with_session(body)
        self.assertEqual(finished[0], "quick")
        self.assertTrue(quick_text.startswith("❌"), quick_text)
        self.assertIn("✅ Codex 完成", slow_text)

    async def test_stdio_antigravity_research_writes_file(self):
        reply = "TL;DR 结论：选 A\n第二行"
        helpers.set_behavior(
            self.agy, stdout=json.dumps({"status": "SUCCESS", "response": reply}, ensure_ascii=False))
        out_dir = self.tmp / "out"

        async def body(session):
            return await asyncio.wait_for(session.call_tool(
                "antigravity_research", {"prompt": "调研一下", "output_dir": str(out_dir)}), STEP_TIMEOUT)
        text = self._text(await self._with_session(body))
        files = list(out_dir.glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn(str(files[0]), text)
        self.assertIn(reply, files[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
