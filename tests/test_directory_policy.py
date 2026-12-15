"""目录版的只读、登录环境及任务隔离回归测试。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import helpers

ROOT = Path(__file__).resolve().parent.parent
SESSION = "00000000-1111-4222-8333-444444444444"
OLD_JOB = "ag-20261201-120000-abc123"


class DirectoryServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = self.tmp / "directory-state"
        self.state.mkdir()
        self.normal = self.tmp / "normal-state"
        self.repo = self.tmp / "project.with dots" / "src"
        self.repo.mkdir(parents=True)
        binaries = self.tmp / "bin"
        self.claude = helpers.make_fake_cli(binaries / "claude-fixture", "claude")
        self.codex = helpers.make_fake_cli(binaries / "codex-fixture", "codex")
        self.ignored = helpers.make_fake_cli(self.tmp / "ignored", "claude")
        self.relative_path_cli = helpers.make_fake_cli(self.repo / "bin", "claude")
        for fake in (self.claude, self.codex):
            (binaries / fake.name).symlink_to(fake)
        self.environment = {
            "HOME": str(self.home),
            "PATH": f".:bin:{binaries}:/usr/bin:/bin",
            "CLI_AGENT_RUNNER_DATA_DIR": str(self.normal),
            "CLI_AGENT_RUNNER_DIRECTORY_DATA_DIR": str(self.state),
            "CLAUDE_BIN": str(self.ignored),
            "OPENAI_API_KEY": "ambient-key",
            "OPENAI_BASE_URL": "https://unexpected.invalid",
            "GH_TOKEN": "ambient-token",
            "HTTPS_PROXY": "https://unexpected.invalid",
            "CODEX_HOME": str(self.tmp / "ambient-codex"),
        }
        for fake in (self.ignored, self.relative_path_cli):
            helpers.set_behavior(fake, read_stdin=False, exit_code=1)
        helpers.set_behavior(
            self.claude,
            routes=[
                {"prefix": ["--version"], "read_stdin": False, "stdout": "2.1.339"},
                {"prefix": ["--safe-mode"], "read_stdin": False, "events": [{
                    "type": "control_response", "response": {
                        "request_id": "catalog", "subtype": "success",
                        "response": {"models": [{"value": "claude-test"}]},
                    },
                }]},
                {"prefix": ["-p"], "events": [
                    {"type": "result", "result": "只读完成", "session_id": SESSION},
                ]},
            ],
        )
        helpers.set_behavior(
            self.codex,
            routes=[
                {"prefix": ["--version"], "read_stdin": False, "stdout": "codex-cli 0.174.0"},
                {"prefix": ["exec"], "events": [
                    {"type": "thread.started", "thread_id": SESSION},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "只读完成"}},
                    {"type": "turn.completed"},
                ]},
            ],
        )

    def select(self, *names):
        (self.state / "settings.json").write_text(json.dumps({"clis": names}))

    def test_launcher_only_passes_the_selected_environment(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb") as gate:
            with os.fdopen(write_fd, "wb") as release:
                release.write(b"1")
            process = subprocess.run([
                sys.executable, str(ROOT / "agent_job_io.py"), "--exec-after-record",
                str(gate.fileno()), json.dumps(["PATH", "RUNNER_TEST_SETTING"]),
                sys.executable, "-c",
                "import os; print(os.environ['RUNNER_TEST_SETTING']); print('GH_TOKEN' in os.environ)",
            ], env={"PATH": "/usr/bin:/bin", "RUNNER_TEST_SETTING": "kept", "GH_TOKEN": "synthetic-secret"},
                pass_fds=(gate.fileno(),), check=True, capture_output=True, text=True, timeout=5)
        self.assertEqual(process.stdout.splitlines(), ["kept", "False"])

    async def with_server(self, body):
        async def run():
            params = StdioServerParameters(command=sys.executable,
                args=[str(ROOT / "server.py"), "--directory-mode"], cwd=str(self.repo), env=self.environment)
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    handshake = await session.initialize()
                    self.assertIsNone(handshake.instructions)
                    return await body(session)
        return await asyncio.wait_for(run(), timeout=30)

    async def test_empty_selection_does_not_probe_or_run_any_cli(self):
        self.select("claude")
        self.environment["CLI_AGENT_RUNNER_DIRECTORY_CLIS"] = ""

        async def body(session):
            response = await session.call_tool("agent_models", {"refresh": True})
            self.assertEqual(json.loads(response.content[0].text), [])
            for tool, args in (
                ("agent_nodes", {"action": "setup", "choice": "ssh"}),
                ("agent_nodes", {"action": "inventory", "refresh": True}),
                ("agent_models", {"cli": "claude", "refresh": True}),
                ("agent", {"cli": "claude", "cwd": str(self.repo), "prompt": "检查", "mode": "read"}),
            ):
                result = await session.call_tool(tool, args)
                self.assertTrue(result.isError or "未启用" in result.content[0].text)

        await self.with_server(body)
        for fake in (self.claude, self.codex, self.ignored, self.relative_path_cli):
            self.assertEqual(helpers.read_calls(fake), [])

    async def test_read_only_dispatch_and_resume_isolate_tasks_and_env(self):
        self.select("claude", "codex")
        ordinary_jobs = self.normal / "jobs" / OLD_JOB
        ordinary_jobs.mkdir(parents=True)
        (ordinary_jobs / "job.json").write_text(json.dumps({"id": OLD_JOB, "mode": "full"}))
        (self.normal / "sessions.json").write_text(json.dumps({"claude": {SESSION: {"mode": "full"}}}))
        # 模拟目录数据中遗留的旧 full 记录。直接拒绝，不会通过续聊恢复权限。
        (self.state / "sessions.json").write_text(json.dumps({
            "claude": {"old-full": {"original_cwd": str(self.repo), "cwd": str(self.repo), "mode": "full"}}
        }))

        async def body(session):
            tools = {t.name: t for t in (await session.list_tools()).tools}
            fields = tools["agent"].inputSchema["properties"]
            self.assertEqual(fields["mode"]["enum"], ["read"])
            self.assertNotIn("worktree", fields)
            self.assertFalse(tools["agent"].annotations.readOnlyHint)
            for args in (
                {"job": OLD_JOB},
                {"job": OLD_JOB, "cancel": True},
                {"cli": "claude", "cwd": str(self.repo), "prompt": "拒绝", "mode": "full"},
                {"cli": "claude", "cwd": str(self.repo), "prompt": "拒绝", "mode": "write"},
                {"cli": "claude", "cwd": str(self.repo), "prompt": "拒绝", "worktree": True},
                {"cli": "claude", "cwd": str(self.repo), "prompt": "拒绝", "session": "old-full"},
            ):
                result = await session.call_tool("agent", args)
                self.assertTrue(result.isError or result.content[0].text.startswith("❌"))
            self.assertFalse(any(call["argv"][1:2] in (["-p"], ["exec"])
                                 for fake in (self.claude, self.codex) for call in helpers.read_calls(fake)))
            models = await session.call_tool("agent_models", {"cli": "claude", "refresh": True})
            self.assertEqual(json.loads(models.content[0].text)[0]["models"][0]["id"], "claude-test")

            for cli in ("claude", "codex"):
                args = {"cli": cli, "cwd": str(self.repo), "prompt": "检查"}
                launched = await session.call_tool("agent", {**args, "wait_sec": 0})
                job = re.search(r"任务号：(ag-[\w-]+)", launched.content[0].text)[1]
                done = await session.call_tool("agent", {"job": job, "wait_sec": 10})
                self.assertIn("只读完成", done.content[0].text)
                resumed = await session.call_tool("agent", {**args, "session": SESSION, "wait_sec": 10})
                self.assertIn("只读完成", resumed.content[0].text)

        await self.with_server(body)
        self.assertFalse((ordinary_jobs / "cancel").exists())
        self.assertEqual(json.loads((self.normal / "sessions.json").read_text())["claude"][SESSION]["mode"], "full")
        self.assertEqual(helpers.read_calls(self.ignored), [])
        self.assertEqual(helpers.read_calls(self.relative_path_cli), [])
        for fake in (self.claude, self.codex):
            calls = helpers.read_calls(fake)
            for call in calls:
                for key in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "GH_TOKEN", "HTTPS_PROXY", "CODEX_HOME"):
                    self.assertNotIn(key, call["env_keys"])
            tasks = [call for call in calls if call["argv"][1:2] in (["-p"], ["exec"])]
            self.assertEqual(len(tasks), 2)
            self.assertNotIn("方案已批准", tasks[0]["stdin"])
            if fake == self.claude:
                self.assertIn("--restricted", tasks[0]["argv"])
                self.assertIn("--strict-mcp-config", tasks[0]["argv"])
                self.assertIn("Read,Glob,Grep", tasks[0]["argv"])
                self.assertIn("--resume", tasks[1]["argv"])
            else:
                args, resume_args = [task["argv"] for task in tasks]
                self.assertIn("read-only", args)
                self.assertIn('sandbox_mode="read-only"', resume_args)
                self.assertIn("mcp_servers={}", args)
                self.assertNotIn("debug", [arg for call in calls for arg in call["argv"]])
                trust = next(x for x in args if x.startswith("projects="))
                self.assertEqual(tomllib.loads(trust)["projects"][str(self.repo.parent)]["trust_level"], "untrusted")

    def test_worker_rejects_old_elevated_job_before_subprocess(self):
        self.select("claude")
        job = self.state / "jobs" / OLD_JOB
        job.mkdir(parents=True)
        (job / "job.json").write_text(json.dumps({"id": OLD_JOB, "mode": "full", "profile": "directory"}))
        worker = subprocess.run(
            [sys.executable, str(ROOT / "agent_runner.py"), "--directory-mode", "--run-job", str(job)],
            env=self.environment, capture_output=True, text=True, timeout=10,
        )
        self.assertNotEqual(worker.returncode, 0)
        self.assertIn("目录版只运行自己的只读任务", worker.stderr)
        self.assertEqual(helpers.read_calls(self.claude), [])
