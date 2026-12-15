"""通过 MCP stdio 验证统一接口，所有子命令都用替身。"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from mcp import ClientSession, StdioServerParameters, types
from mcp.client.stdio import stdio_client

import helpers
from agent_adapters.qwen import CATALOG_ARGS

ROOT = Path(__file__).resolve().parent.parent
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
BINARIES = {
    "CODEX_BIN": "codex",
    "COPILOT_BIN": "copilot",
    "AGY_BIN": "agy",
    "DOUBAO_BIN": "doubao",
    "CLAUDE_BIN": "claude",
    "CODEBUDDY_BIN": "codebuddy",
    "QWEN_BIN": "qwen",
    "KIMI_BIN": "kimi",
    "TRAE_BIN": "traecli",
    "OPENCODE_BIN": "opencode",
    "KIRO_BIN": "kiro-cli",
    "GROK_BIN": "grok",
    "DSH_BIN": "dsh",
}
UNTESTED_CLIS = {"qwen", "kimi", "trae", "opencode", "kiro", "grok", "deepseek"}
CLI_NAMES = {"codex", "copilot", "antigravity", "doubao", "claude", "codebuddy"} | UNTESTED_CLIS
SESSION = "00000000-1111-4222-8333-444444444444"
_SINGLE_WORKER_SERVER = """
import asyncio
import sys
from concurrent.futures import ThreadPoolExecutor

sys.path.insert(0, sys.argv[1])
from server import main

async def run():
    asyncio.get_running_loop().set_default_executor(ThreadPoolExecutor(max_workers=1))
    await main()

asyncio.run(run())
"""


class StdioServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name).resolve()
        self.repo = helpers.make_git_repo(self.tmp / "project")
        self.bins = {
            env: helpers.make_fake_cli(self.tmp / binary, binary)
            for env, binary in BINARIES.items()
        }
        for binary in self.bins.values():
            helpers.set_behavior(binary, read_stdin=False, exit_code=1)
        self.set_codex()

    def set_codex(self, *, model="fixture-model", probe_sleep=0, task_sleep=0, task_exit_code=0):
        helpers.set_behavior(
            self.bins["CODEX_BIN"],
            routes=[
                {"prefix": ["--version"], "stdout": "codex-cli 1.2.3\n"},
                {"prefix": ["login", "status"], "stderr": "Logged in using ChatGPT\n"},
                {"prefix": ["debug", "models"], "sleep": probe_sleep, "stdout": json.dumps({
                    "models": [{
                        "slug": model,
                        "display_name": model,
                        "supported_reasoning_levels": [{"effort": "high"}],
                        "default_reasoning_level": "high",
                    }],
                })},
            ],
            events=[{"type": "thread.started", "thread_id": SESSION},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "完成\nSTATUS: done"}},
                    {"type": "turn.completed", "usage": {"input_tokens": 3, "output_tokens": 2}}],
            last_message="完成\nSTATUS: done",
            sleep=task_sleep,
            exit_code=task_exit_code,
        )

    async def with_session(self, body, *, default_data_dir=False, extra_env=None, single_worker=False,
                           elicitation_callback=None):
        env = {"HOME": str(self.tmp), "CLI_AGENT_RUNNER_USAGE_PROBES": "0",
               **{k: str(v) for k, v in self.bins.items()},
               "CODEX_HOME": str(self.tmp / "codex-home"), **(extra_env or {})}
        if not default_data_dir:
            env["CLI_AGENT_RUNNER_DATA_DIR"] = str(self.tmp / "state")
        root = Path(os.environ.get("CLI_AGENT_RUNNER_TEST_SERVER_DIR", ROOT))
        args = ["-c", _SINGLE_WORKER_SERVER, str(root)] if single_worker else [str(root / "server.py")]
        params = StdioServerParameters(command=sys.executable, args=args, env=env)

        async def run():
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write, elicitation_callback=elicitation_callback) as session:
                    handshake = await session.initialize()
                    self.instructions = handshake.instructions
                    self.assertEqual(handshake.serverInfo.name, "cli-agent-runner")
                    self.assertEqual(handshake.serverInfo.version, VERSION)
                    return await body(session)

        return await asyncio.wait_for(run(), timeout=45)

    @staticmethod
    def text(result) -> str:
        return "\n".join(c.text for c in result.content if c.type == "text")

    async def test_first_load_is_nonblocking_and_local_choice_survives_restart(self):
        state = self.tmp / "state"
        calls = []

        async def form(ctx, params):
            calls.append(params.requestedSchema)
            return types.ElicitResult(action="accept", content={"choice": "local"})

        async def first(session):
            self.assertIn("agent_nodes", self.instructions)
            await session.list_tools()
            pending = await session.call_tool("agent_nodes", {"action": "setup"})
            self.assertEqual(pending.structuredContent["state"], "pending")
            self.assertEqual(calls, [])
            self.assertFalse((state / "node-setup.json").exists())
            selected = await session.call_tool("agent_nodes", {"action": "setup", "interactive": True})
            self.assertEqual(selected.structuredContent["state"], "local")
            self.assertEqual(calls[0]["properties"]["choice"]["enum"], ["local", "ssh", "later"])

        async def again(session):
            self.assertIsNone(self.instructions)
            selected = await session.call_tool("agent_nodes", {"action": "setup", "interactive": True})
            self.assertTrue(selected.structuredContent["completed"])
            self.assertEqual(len(calls), 1)
            self.assertFalse((state / "nodes.json").exists())

        for test in (first, again):
            await self.with_session(test, elicitation_callback=form)

    async def test_setup_manual_fallback_later_and_explicit_discovery(self):
        home = self.tmp / "home"
        (home / ".ssh").mkdir(parents=True)
        (home / ".ssh/config").write_text("Host example-candidate\n")
        async def first(session):
            params = {"action": "setup", "interactive": True}
            result = await session.call_tool("agent_nodes", params)
            self.assertEqual(result.structuredContent["form"], "unsupported")
            self.assertNotIn("example-candidate", self.text(result))
            for invalid in (dict(params, choice="ssh"), dict(action="register", node="foo", choice="local")):
                self.assertTrue((await session.call_tool("agent_nodes", invalid)).isError)
            result = await session.call_tool("agent_nodes", {"action": "setup", "choice": "later"})
            self.assertEqual(result.structuredContent["state"], "later")

        async def again(session):
            self.assertIn("agent_nodes", self.instructions)
            setup = await session.call_tool("agent_nodes", {"action": "setup", "choice": "ssh"})
            self.assertIn("discover", setup.structuredContent["guidance"])
            self.assertNotIn("example-candidate", self.text(setup))
            discovered = await session.call_tool("agent_nodes", {"action": "discover"})
            self.assertEqual(discovered.structuredContent["candidates"], ["example-candidate"])
            self.assertFalse((self.tmp / "state/nodes.json").exists())

        for test in (first, again):
            await self.with_session(test, extra_env={"HOME": str(home)})

    async def test_setup_cancel_or_invalid_form_never_registers(self):
        actions = iter(("cancel", "decline", "accept"))
        async def form(ctx, params):
            return types.ElicitResult(action=next(actions), content={"choice": "ssh", "host": "not-allowed"})
        async def body(session):
            for action in ("cancel", "decline", "accept"):
                reply = await session.call_tool("agent_nodes", {"action": "setup", "interactive": True})
                if action == "accept":
                    self.assertTrue(reply.isError)
                else:
                    self.assertEqual(reply.structuredContent["form"], action)
            for name in ("nodes.json", "node-setup.json"):
                self.assertFalse((self.tmp / "state" / name).exists())
        await self.with_session(body, elicitation_callback=form)

    async def test_auto_inventory_distinguishes_supported_from_installed(self):
        async def body(session):
            snapshot = self.tmp / "state/inventory.json"
            for _ in range(100):
                if snapshot.exists():
                    break
                await asyncio.sleep(.05)
            self.assertTrue(snapshot.exists())
            reply = await session.call_tool("agent_nodes", {"action": "inventory", "node": "all"})
            local, = reply.structuredContent["nodes"]
            self.assertEqual(local["node"], "local")
            self.assertNotIn("kimi", local["clis"])
            self.assertEqual(local["inventory"]["codex"]["auth"], "logged_in")
            self.assertTrue(local["inventory"]["codex"]["runnable"])
            self.assertFalse(local["inventory"]["copilot"]["runnable"])
            self.assertNotIn(str(self.tmp), snapshot.read_text())
            self.assertNotIn("ChatGPT", snapshot.read_text())
            self.assertEqual((await session.call_tool("agent_nodes", {"action": "list"})).structuredContent,
                             {"nodes": []})
        await self.with_session(body, extra_env={"KIMI_BIN": str(self.tmp / "nonexistent")})

    async def test_usage_pause_resume_budget_and_page(self):
        async def body(session):
            async def call(tool, **params):
                result = await session.call_tool(tool, params)
                self.assertFalse(result.isError, self.text(result))
                return result.structuredContent or json.loads(self.text(result))

            job = dict(cli="codex", mode="read", prompt="test", cwd=str(self.repo), wait_sec=10)
            self.assertEqual((await call("agent_nodes", action="list"))["nodes"], [])
            await call("agent_manage", action="pause", cli="codex")
            self.assertTrue((await session.call_tool("agent", job)).isError)
            await call("agent_manage", action="resume", cli="codex")
            response = await call("agent", **job)
            self.assertEqual(response["state"], "done")
            page = await call("agent", job=response["job_id"], offset=0, limit=1)
            self.assertEqual(page["page"]["text"], "完")
            report = await call("agent_usage", node="all", cli="codex")
            usage = report["nodes"]["local"]["entries"][0]["usage"]
            self.assertEqual(usage["metrics"]["tokens"], 5)
            policy = await call("agent_manage", action="set_budget", cli="codex", metric="tokens", limit=5)
            self.assertEqual(policy["budget"]["status"], "exhausted")
            denied = await session.call_tool("agent", job)
            self.assertTrue(denied.isError)
            self.assertIn("预算", self.text(denied))
            await call("agent_manage", action="clear_budget", cli="codex")
            self.assertEqual((await call("agent", **job))["state"], "done")
        await self.with_session(body)

    async def test_stdio_lists_exact_tools_and_providers(self):
        async def body(session):
            return {tool.name: tool for tool in (await session.list_tools()).tools}

        actual = await self.with_session(body)
        self.assertEqual(set(actual), {"agent", "agent_models", "agent_nodes", "agent_usage", "agent_manage"})
        schema = actual["agent"].inputSchema["properties"]
        self.assertEqual(set(schema["cli"]["enum"]), CLI_NAMES)
        self.assertIn("full", actual["agent"].description)
        self.assertNotIn("default", schema["mode"])

    async def test_stdio_labels_experimental_adapters_and_requires_a_supported_mode(self):
        async def body(session):
            result = await session.call_tool("agent_models", {})
            catalog = {entry["cli"]: entry for entry in json.loads(self.text(result))}
            self.assertEqual({cli for cli, entry in catalog.items() if entry.get("account_tested") is False},
                             UNTESTED_CLIS)
            for cli in sorted(UNTESTED_CLIS):
                base = {"cli": cli, "prompt": "读样例", "cwd": str(self.repo), "wait_sec": 0}
                result = await session.call_tool("agent", base)
                self.assertTrue(result.isError)
                self.assertIn("显式指定", self.text(result))
                for mode in ("read", "write", "full"):
                    with self.subTest(cli=cli, mode=mode):
                        result = await session.call_tool("agent", {**base, "mode": mode, "worktree": True})
                        self.assertTrue(result.isError)
                        self.assertIn("不支持创建工作树", self.text(result))

        await self.with_session(body)
        self.assertFalse((self.tmp / "state" / "jobs").exists())

    async def test_stdio_rejects_old_binaries_before_querying_or_launching(self):
        old = {"opencode": ("OPENCODE_BIN", "2.2.5"), "kiro": ("KIRO_BIN", "3.8.1"),
               "deepseek": ("DSH_BIN", "0.2.2-rc.5")}
        for env, version in old.values():
            helpers.set_behavior(self.bins[env], read_stdin=False, exit_code=1,
                                 routes=[{"prefix": ["--version"], "stdout": version, "read_stdin": False}])

        async def body(session):
            for cli, (_, version) in old.items():
                with self.subTest(cli=cli):
                    models = await session.call_tool("agent_models", {"cli": cli, "refresh": True})
                    entry, = json.loads(self.text(models))
                    self.assertIn(version, entry["error"])
                    self.assertFalse(entry["account_tested"])
                    result = await session.call_tool("agent", {
                        "cli": cli, "prompt": "读样例", "cwd": str(self.repo), "mode": "read", "wait_sec": 0,
                    })
                    self.assertIn(version, self.text(result))

        await self.with_session(body)
        for env, _ in old.values():
            calls = helpers.read_calls(self.bins[env])
            self.assertTrue(calls)
            self.assertTrue(all(call["argv"][1:] == ["--version"] for call in calls))

    async def test_stdio_qwen_queues_retrieves_and_resumes_only_the_bound_session(self):
        binary = self.bins["QWEN_BIN"]

        def respond(session_id, answer):
            helpers.set_behavior(
                binary, read_stdin=False,
                routes=[
                    {"prefix": ["--version"], "stdout": "qwen 1.2.3\n", "read_stdin": False},
                    {"prefix": list(CATALOG_ARGS),
                     "exit_code": 1, "read_stdin": False},
                ],
                events=[{"type": "result", "subtype": "success", "is_error": False,
                         "session_id": session_id, "result": answer}],
            )

        async def body(session):
            args = {"cli": "qwen", "prompt": "读样例", "cwd": str(self.repo)}
            queued = self.text(await session.call_tool("agent", {**args, "mode": "read", "wait_sec": 0}))
            job_id = re.search(r"任务号：(ag-[\w-]+)", queued).group(1)
            first = self.text(await session.call_tool("agent", {"job": job_id, "wait_sec": 10}))
            self.assertIn("QWEN_SAMPLE", first)
            self.assertIn(SESSION, first)
            self.assertIn("未经真实账号测试", first)

            respond("unexpected-session", "WRONG_CONVERSATION")
            refused = self.text(await session.call_tool("agent", {**args, "session": SESSION, "wait_sec": 10}))
            self.assertIn("没有返回预期的会话号", refused)
            self.assertNotIn("WRONG_CONVERSATION", refused)

            respond(SESSION, "QWEN_SAMPLE-RESUMED")
            final = self.text(await session.call_tool("agent", {**args, "session": SESSION, "wait_sec": 10}))
            self.assertIn("QWEN_SAMPLE-RESUMED", final)
            self.assertIn(SESSION, final)

        respond(SESSION, "QWEN_SAMPLE")
        await self.with_session(body)
        resumes = [entry["argv"] for entry in helpers.read_calls(binary) if "--resume" in entry["argv"]]
        self.assertEqual(len(resumes), 2)
        self.assertTrue(all(argv[argv.index("--resume") + 1] == SESSION for argv in resumes))

    async def test_stdio_deepseek_lists_default_queues_and_resumes(self):
        binary = self.bins["DSH_BIN"]
        delegate_session = f"session-{SESSION}"

        def respond(answer):
            helpers.set_behavior(
                binary,
                routes=[{"prefix": ["--version"], "stdout": "0.2.3-alpha.4\n", "read_stdin": False}],
                events=[
                    {"type": "session", "sessionId": delegate_session},
                    {"type": "final", "sessionId": delegate_session, "text": answer,
                     "reason": {"kind": "completed"}},
                ],
            )

        async def body(session):
            models = await session.call_tool("agent_models", {"cli": "deepseek", "refresh": True})
            model_list, = json.loads(self.text(models))
            self.assertEqual(model_list["coverage"], "candidates")
            self.assertEqual(model_list["default_model"], "deepseek-flash")
            self.assertFalse(model_list["account_tested"])
            args = {"cli": "deepseek", "prompt": "Read the synthetic sample.", "cwd": str(self.repo),
                    "mode": "read", "wait_sec": 0}
            dispatched = self.text(await session.call_tool("agent", args))
            job_id = re.search(r"任务号：(ag-[\w-]+)", dispatched).group(1)
            result = self.text(await session.call_tool("agent", {"job": job_id, "wait_sec": 10}))
            self.assertIn("DSH_SAMPLE", result)
            self.assertIn(delegate_session, result)
            respond("DSH_SAMPLE-RESUMED")
            continued = self.text(await session.call_tool("agent", {**args, "session": delegate_session, "wait_sec": 10}))
            self.assertIn("DSH_SAMPLE-RESUMED", continued)
            self.assertIn(delegate_session, continued)

        respond("DSH_SAMPLE")
        await self.with_session(body, extra_env={"DEEPSEEK_API_KEY": "fixture-dsh-key"})
        calls = helpers.read_calls(binary)
        probes = [entry for entry in calls if entry["argv"][1:] == ["--version"]]
        self.assertTrue(probes)
        for probe in probes:
            self.assertNotIn("DEEPSEEK_API_KEY", probe["env_keys"])
        resumed, = [entry for entry in calls if "--session-id" in entry["argv"]]
        self.assertEqual(resumed["argv"][resumed["argv"].index("--session-id") + 1], delegate_session)
        self.assertIn("DEEPSEEK_API_KEY", resumed["env_keys"])

    async def test_stdio_deepseek_reports_edits_and_resumes_with_write_permissions(self):
        binary = self.bins["DSH_BIN"]
        native_session = f"session-{SESSION}"

        def respond(contents):
            helpers.set_behavior(
                binary,
                routes=[{"prefix": ["--version"], "stdout": "0.2.3-alpha.4\n", "read_stdin": False}],
                write_files={"write-sample.txt": contents},
                events=[
                    {"type": "session", "sessionId": native_session},
                    {"type": "final", "sessionId": native_session, "text": contents, "reason": {"kind": "completed"}},
                ],
            )

        async def body(session):
            args = {"cli": "deepseek", "prompt": "Write to the synthetic sample.", "cwd": str(self.repo), "wait_sec": 10}
            first = await session.call_tool("agent", {**args, "mode": "write"})
            self.assertEqual(first.structuredContent["state"], "done", self.text(first))
            self.assertEqual(first.structuredContent["session_id"], native_session)
            self.assertIn("write-sample.txt", self.text(first))
            self.assertEqual((self.repo / "write-sample.txt").read_text(), "first edit")
            refused = await session.call_tool("agent", {**args, "session": native_session, "mode": "read"})
            self.assertTrue(refused.isError)
            respond("second edit")
            second = await session.call_tool("agent", {**args, "session": native_session})
            self.assertEqual(second.structuredContent["state"], "done", self.text(second))
            self.assertEqual(second.structuredContent["session_id"], native_session)
            self.assertIn("write-sample.txt", self.text(second))
            self.assertEqual((self.repo / "write-sample.txt").read_text(), "second edit")

        respond("first edit")
        await self.with_session(body, extra_env={"DEEPSEEK_API_KEY": "fixture-dsh-key"})
        first, second = [entry["argv"] for entry in helpers.read_calls(binary) if "--permission-mode" in entry["argv"]]
        for argv in (first, second):
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "workspace-write")
        self.assertEqual(second[second.index("--session-id") + 1], native_session)

    async def test_stdio_deepseek_full_edits_a_regular_directory_and_resumes(self):
        binary = self.bins["DSH_BIN"]
        folder = self.tmp / "ordinary"
        folder.mkdir()
        native_session = f"session-{SESSION}"
        sample = self.tmp / "outside-sample.txt"

        def respond(contents):
            helpers.set_behavior(
                binary,
                routes=[{"prefix": ["--version"], "stdout": "0.2.3-alpha.4\n", "read_stdin": False}],
                write_files={"../outside-sample.txt": contents},
                events=[{"type": "session", "sessionId": native_session},
                        {"type": "final", "sessionId": native_session, "text": contents,
                         "reason": {"kind": "completed"}}],
            )

        async def body(session):
            args = {"cli": "deepseek", "prompt": "Edit the synthetic sample.", "cwd": str(folder)}
            queued = await session.call_tool("agent", {**args, "mode": "full", "wait_sec": 0})
            job = queued.structuredContent["job_id"]
            result = await session.call_tool("agent", {"job": job, "wait_sec": 10})
            self.assertEqual(result.structuredContent["state"], "done", self.text(result))
            self.assertEqual(result.structuredContent["session_id"], native_session)
            self.assertEqual(sample.read_text(), "first edit")
            for mode in ("read", "write"):
                refused = await session.call_tool("agent", {**args, "session": native_session, "mode": mode})
                self.assertTrue(refused.isError)
            respond("second edit")
            continued = await session.call_tool("agent", {**args, "session": native_session, "wait_sec": 10})
            self.assertEqual(continued.structuredContent["state"], "done", self.text(continued))
            self.assertEqual(continued.structuredContent["session_id"], native_session)
            self.assertEqual(sample.read_text(), "second edit")

        respond("first edit")
        await self.with_session(body, extra_env={"DEEPSEEK_API_KEY": "fixture-dsh-key"})
        first, second = [entry["argv"] for entry in helpers.read_calls(binary) if "--permission-mode" in entry["argv"]]
        for argv in (first, second):
            self.assertEqual(argv[argv.index("--permission-mode") + 1], "danger-full-access")
        self.assertEqual(second[second.index("--session-id") + 1], native_session)

    async def test_stdio_keeps_catalog_jobs_and_sessions_in_startup_root(self):
        legacy = self.tmp / ".claude" / "ai-crew"
        legacy.mkdir(parents=True)
        current = legacy.with_name("cli-agent-runner")

        async def body(session):
            current.mkdir()  # 模拟启动后另一进程创建新默认目录。
            await session.call_tool("agent_models", {"cli": "codex", "refresh": True})
            result = await session.call_tool("agent", {
                "cli": "codex", "prompt": "读取工作目录", "mode": "read", "cwd": str(self.repo), "wait_sec": 10,
            })
            self.assertIn("✅ Codex 完成", self.text(result))
            return re.search(r"任务号：(ag-[\w-]+)", self.text(result)).group(1)

        job = await self.with_session(body, default_data_dir=True)
        self.assertTrue((legacy / "catalog.json").is_file())
        self.assertTrue((legacy / "jobs" / job / "result.json").is_file())
        self.assertIn(SESSION, json.loads((legacy / "sessions.json").read_text())["codex"])
        self.assertEqual(list(current.iterdir()), [])

    async def test_stdio_codex_new_default_full_outside_git(self):
        folder = self.tmp / "ordinary"
        folder.mkdir()

        async def body(session):
            return self.text(await session.call_tool("agent", {
                "cli": "codex", "prompt": "完成这次任务", "cwd": str(folder), "wait_sec": 10,
            }))

        text = await self.with_session(body)
        self.assertIn("✅ Codex 完成", text)
        self.assertIn("full", text)
        self.assertIn("改动文件：无法统计（工作目录在 Git 外）", text)
        calls = helpers.read_calls(self.bins["CODEX_BIN"])
        exec_call = next(c for c in calls if "exec" in c["argv"])
        self.assertEqual(exec_call["cwd"], str(folder))
        self.assertIn("danger-full-access", exec_call["argv"])

    async def test_stdio_resume_inherits_recorded_mode(self):
        async def body(session):
            args = {"cli": "codex", "prompt": "继续", "cwd": str(self.repo), "wait_sec": 10}
            first = await session.call_tool("agent", {**args, "mode": "write"})
            self.assertEqual(first.structuredContent["session_id"], SESSION)
            self.assertIn(SESSION, self.text(first))
            refused = await session.call_tool("agent", {
                **args, "session": SESSION, "mode": "full",
            })
            self.assertTrue(refused.isError)
            resumed = await session.call_tool("agent", {**args, "session": SESSION})
            self.assertFalse(resumed.isError)
            self.assertEqual(resumed.structuredContent["state"], "done")
            self.assertEqual(resumed.structuredContent["session_id"], SESSION)
            return refused, resumed

        refused, resumed = await self.with_session(body)
        self.assertTrue(self.text(refused).startswith("❌ "), refused)
        self.assertIn("✅ Codex 完成", self.text(resumed))
        self.assertIn("write", self.text(resumed))
        resume, = [c for c in helpers.read_calls(self.bins["CODEX_BIN"]) if "resume" in c["argv"]]
        self.assertIn('sandbox_mode="workspace-write"', resume["argv"])
        self.assertNotIn("danger-full-access", " ".join(resume["argv"]))

    async def test_stdio_wait_does_not_block_other_calls(self):
        self.set_codex(task_sleep=3)

        async def body(session):
            args = {"cli": "codex", "prompt": "一个短任务", "cwd": str(self.repo),
                    "mode": "read", "wait_sec": 10}
            pending = asyncio.create_task(session.call_tool("agent", args))
            await asyncio.sleep(0.25)
            quick = await asyncio.wait_for(session.call_tool("agent", {
                "job": "ag-20261208-000000-abcdef", "wait_sec": 0,
            }), timeout=2)
            self.assertTrue(quick.isError)
            self.assertFalse(pending.done())
            return self.text(quick), self.text(await pending)

        quick, completed = await self.with_session(body)
        self.assertTrue(quick.startswith("❌ "), quick)
        self.assertIn("✅ Codex 完成", completed)

    async def test_stdio_retrieves_failed_job_as_a_valid_result(self):
        self.set_codex(task_exit_code=9)

        async def body(session):
            result = await session.call_tool("agent", {
                "cli": "codex", "prompt": "读样例", "cwd": str(self.repo), "mode": "read", "wait_sec": 10,
            })
            self.assertFalse(result.isError)
            self.assertEqual(result.structuredContent["state"], "failed")
            self.assertIsNone(result.structuredContent["session_id"])
            self.assertIn("Codex 失败", self.text(result))
            again = await session.call_tool("agent", {"job": result.structuredContent["job_id"], "wait_sec": 0})
            self.assertFalse(again.isError)
            self.assertEqual(again.structuredContent, result.structuredContent)

        await self.with_session(body)

    async def test_stdio_catalog_refresh_and_cached_read(self):
        async def body(session):
            refreshed = self.text(await session.call_tool("agent_models", {"cli": "codex", "refresh": True}))
            with_cached_model = json.loads(refreshed)
            self.assertEqual(with_cached_model[0]["models"][0]["id"], "fixture-model")
            self.set_codex(model="renamed-model")
            cached = self.text(await session.call_tool("agent_models", {"cli": "codex"}))
            changed = self.text(await session.call_tool("agent_models", {"cli": "codex", "refresh": True}))
            return json.loads(cached), json.loads(changed)

        cached, changed = await self.with_session(body)
        self.assertEqual(cached[0]["models"][0]["id"], "fixture-model")
        self.assertEqual(changed[0]["models"][0]["id"], "renamed-model")

    async def test_stdio_boot_refreshes_fresh_cache_without_blocking(self):
        async def seed(session):
            result = self.text(await session.call_tool("agent_models", {"cli": "codex", "refresh": True}))
            self.assertEqual(json.loads(result)[0]["models"][0]["id"], "fixture-model")

        await self.with_session(seed)
        self.set_codex(model="startup-model", probe_sleep=2)

        async def verify(session):
            names = await asyncio.wait_for(session.list_tools(), timeout=1.5)
            self.assertEqual(len(names.tools), 5)
            response = self.text(await session.call_tool("agent_models", {"cli": "codex"}))
            self.assertEqual(json.loads(response)[0]["models"][0]["id"], "fixture-model")
            for _ in range(50):
                await asyncio.sleep(0.1)
                response = self.text(await session.call_tool("agent_models", {"cli": "codex"}))
                if json.loads(response)[0]["models"][0]["id"] == "startup-model":
                    return
            self.fail("已有新鲜缓存，启动仍应更新目录")

        await self.with_session(verify)

    async def test_stdio_long_waits_leave_room_for_refresh_and_cancel(self):
        self.set_codex(task_sleep=15)

        async def body(session):
            accepted = await session.call_tool("agent", {
                "cli": "codex", "prompt": "开始任务", "cwd": str(self.repo), "mode": "read", "wait_sec": 0,
            })
            job = accepted.structuredContent["job_id"]
            self.assertEqual(accepted.structuredContent["state"], "running")
            self.assertIsNone(accepted.structuredContent["session_id"])
            self.assertIn(job, self.text(accepted))
            waits = [asyncio.create_task(session.call_tool("agent", {"job": job, "wait_sec": 30})) for _ in range(2)]
            try:
                await asyncio.sleep(.3)
                models = await asyncio.wait_for(
                    session.call_tool("agent_models", {"cli": "codex", "refresh": True}), timeout=5,
                )
                self.assertFalse(models.isError)
                self.assertTrue(all(not waiter.done() for waiter in waits))
                cancelled = await asyncio.wait_for(session.call_tool("agent", {"job": job, "cancel": True}), timeout=8)
                again = await session.call_tool("agent", {"job": job, "cancel": True})
                done = await asyncio.wait_for(asyncio.gather(*waits), timeout=3)
                for result in (cancelled, again, *done):
                    self.assertFalse(result.isError)
                    self.assertEqual(result.structuredContent["job_id"], job)
                    self.assertEqual(result.structuredContent["state"], "cancelled")
                    self.assertIn("取消", self.text(result))
            finally:
                for waiter in waits:
                    waiter.cancel()
                await asyncio.gather(*waits, return_exceptions=True)

        await self.with_session(body, single_worker=True)


if __name__ == "__main__":
    unittest.main()
