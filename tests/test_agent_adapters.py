"""统一派发适配器的参数、结果协议及假 CLI 测试。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from helpers import make_fake_cli, read_calls, set_behavior
from agent_adapters import get_adapter
from agent_adapters.doubao_acp import AcpClient, AcpError
from agent_job_io import child_env
from agent_probes import _Commands
from agent_types import AdapterError, Request


class AdapterTests(unittest.TestCase):
    cli = ""
    bin_name = ""
    bin_env = ""

    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.cwd = self.base / "working directory"
        self.cwd.mkdir()
        self.job = self.base / "job"
        self.job.mkdir()
        self.fake = make_fake_cli(self.base / "bin", self.bin_name)
        self.request = Request(self.cli, "任务书包含 空格\n第二行", self.cwd, "read")
        env = patch.dict(os.environ, {self.bin_env: str(self.fake)})
        env.start()
        self.addCleanup(env.stop)
        self.adapter = get_adapter(self.cli)

    def launch(self, **updates):
        return self.adapter.build_launch(replace(self.request, **updates), self.job)

    def run_fake(self, spec=None, **behavior):
        if spec is None:
            spec = self.launch()
        set_behavior(self.fake, **behavior)
        with (self.job / "events.jsonl").open("wb") as stdout, (self.job / "stderr.log").open("wb") as stderr:
            child = subprocess.run(
                spec.argv, input=spec.stdin, cwd=self.cwd,
                env={"PATH": os.environ["PATH"], **spec.env_overrides},
                stdout=stdout, stderr=stderr, check=False,
            )
        return self.adapter.parse_result(self.job, child.returncode)


class EnvironmentIdentityTests(unittest.TestCase):
    def test_probe_and_dispatch_use_same_provider_keys(self):
        provider_keys = {
            "codex": {"CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY"},
            "copilot": {"COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "COPILOT_HOME"},
            "codebuddy": {"CODEBUDDY_API_KEY", "CODEBUDDY_AUTH_TOKEN", "CODEBUDDY_BASE_URL",
                          "CODEBUDDY_INTERNET_ENVIRONMENT", "CODEBUDDY_CONFIG_DIR"},
            "claude": set(),
            "antigravity": set(),
            "doubao": set(),
        }
        blocked = {"ANTHROPIC_BASE_URL", "CLAUDE_CODE_SESSION", "UNRELATED_SECRET"}
        provider_vars = set().union(*provider_keys.values(), blocked)
        credentials = dict.fromkeys(provider_vars, "fake-test-value")
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            for cli, expected in provider_keys.items():
                with self.subTest(cli=cli):
                    name = "agy" if cli == "antigravity" else cli
                    fake = make_fake_cli(base / cli, name)
                    options = {**credentials, f"{name.upper()}_BIN": str(fake), "HTTPS_PROXY": "fake-proxy"}
                    with patch.dict(os.environ, options):
                        probe = _Commands(cli, str(base), 10, None)
                        spec = get_adapter(cli).build_launch(Request(cli, "测试", base, "read"), base)
                        dispatch = child_env(spec)
                    self.assertEqual(set(spec.env_keys), expected)
                    self.assertEqual(set(probe.env) & provider_vars, expected)
                    self.assertEqual(set(dispatch) & provider_vars, expected)
                    self.assertIn("HTTPS_PROXY", probe.env)
                    self.assertIn("HTTPS_PROXY", dispatch)


class CodexTests(AdapterTests):
    cli = "codex"
    bin_name = "codex"
    bin_env = "CODEX_BIN"

    def setUp(self):
        super().setUp()
        codex_home = patch.dict(os.environ, {"CODEX_HOME": str(self.base / "codex home")})
        codex_home.start()
        self.addCleanup(codex_home.stop)

    def test_codex_native_sandbox_per_mode(self):
        modes = {"read": "read-only", "write": "workspace-write", "full": "danger-full-access"}
        for mode, sandbox in modes.items():
            with self.subTest(mode=mode):
                spec = self.launch(mode=mode)
                self.assertEqual(spec.argv[spec.argv.index("-s") + 1], sandbox)
                self.assertEqual([value for value in modes.values() if value in spec.argv], [sandbox])
                self.assertIn("--ignore-user-config", spec.argv)
                self.assertEqual("--skip-git-repo-check" in spec.argv, mode != "write")
                write_tmp = "sandbox_workspace_write.exclude_slash_tmp=true"
                self.assertEqual(write_tmp in spec.argv, mode == "write")
                self.assertEqual("TMPDIR" in spec.env_overrides, mode == "write")

    def test_codex_resume_has_explicit_sandbox(self):
        spec = self.launch(mode="write", session="session-id")
        self.assertEqual(spec.argv[1:3], ["exec", "resume"])
        self.assertNotIn("-s", spec.argv)
        self.assertIn('sandbox_mode="workspace-write"', spec.argv)
        self.assertEqual(spec.argv[-2:], ["session-id", "-"])

    def test_default_values_are_omitted(self):
        self.assertNotIn("-m", self.launch().argv)
        self.assertFalse(any(flag.startswith("model_reasoning_effort") for flag in self.launch().argv))
        cfg = Path(os.environ["CODEX_HOME"]) / "config.toml"
        cfg.parent.mkdir()
        cfg.write_text('model = "configured-model"\n[other]\nmodel = "nested-model"\n', encoding="utf-8")
        default = self.launch()
        self.assertEqual(default.argv[default.argv.index("-m") + 1], "configured-model")
        explicit = self.launch(model="explicit-model", effort="high")
        self.assertEqual(explicit.argv[explicit.argv.index("-m") + 1], "explicit-model")
        self.assertIn('model_reasoning_effort="high"', explicit.argv)
        cfg.write_text('[other]\nmodel = "nested-model"\n', encoding="utf-8")
        self.assertNotIn("-m", self.launch().argv)

    def test_fake_cli_uses_stdin_and_native_result(self):
        result = self.run_fake(
            events=[
                {"type": "thread.started", "thread_id": "session-id"},
                {"type": "turn.started"},
                {"type": "item.completed", "item": {"type": "agent_message", "text": "fallback"}},
                {"type": "turn.completed", "usage": {"input_tokens": 5, "output_tokens": 3, "extra": True}},
            ],
            last_message="完成",
        )
        recorded = read_calls(self.fake)[0]
        self.assertEqual(recorded["stdin"], self.request.prompt)
        self.assertEqual(recorded["cwd"], str(self.cwd))
        self.assertEqual(result.answer, "完成")
        self.assertEqual(result.session_id, "session-id")
        self.assertEqual(result.usage, {"input_tokens": 5, "output_tokens": 3})
        self.assertIsNone(result.error)

    def test_requires_completion_and_answer_for_the_current_turn(self):
        started = {"type": "turn.started"}
        message = {"type": "item.completed", "item": {"type": "agent_message", "text": "先前答复"}}
        completed = {"type": "turn.completed", "usage": {"input_tokens": 5}}
        for name, events, detail in (
            ("incomplete", [started, message], "没有确认本轮完成"),
            ("new-turn-incomplete", [started, message, completed, started], "没有确认本轮完成"),
            ("new-turn-no-answer", [started, message, completed, started, completed], "没有返回最终答复"),
            ("failed-turn", [started, message, {"type": "turn.failed"}, completed], "报告本轮失败"),
        ):
            with self.subTest(case=name):
                result = self.run_fake(events=events, last_message="先前答复")
                self.assertIn(detail, result.error)
                self.assertIsNone(result.answer)
                self.assertIsNone(result.session_id)

    def test_failure_and_missing_usage(self):
        result = self.run_fake(
            events=[{"type": "turn.failed", "error": {"message": "protocol error"}}],
            last_message="partial answer",
        )
        self.assertEqual(result.error, "protocol error")
        self.assertIsNone(result.answer)
        result = self.run_fake(exit_code=3, stderr="stderr detail")
        self.assertIn("stderr detail", result.error)
        self.assertIsNone(result.usage)
        (self.job / "last_message.txt").unlink()
        result = self.run_fake(stdout="{not json}\n")
        self.assertIsNotNone(result.error)
        self.assertIsNone(result.answer)

    def test_unsafe_argument_values_are_rejected(self):
        for field, value in (("session", "--last"), ("model", "foo\nbar"), ("model", "foo\0bar"),
                             ("effort", 'high\"'), ("model", ""), ("mode", "allow-all")):
            with self.subTest(field=field, value=value), self.assertRaises(AdapterError):
                self.launch(**{field: value})


class CopilotTests(AdapterTests):
    cli = "copilot"
    bin_name = "copilot"
    bin_env = "COPILOT_BIN"

    def test_modes_and_resume(self):
        read = self.launch()
        self.assertEqual(read.argv[1:3], ["-C", str(self.cwd)])
        self.assertIn("--available-tools", read.argv)
        self.assertIn("--allow-tool", read.argv)
        self.assertIn("--no-custom-instructions", read.argv)
        self.assertIn("--disable-builtin-mcps", read.argv)
        self.assertEqual(read.stdin, self.request.prompt.encode())
        self.assertNotIn("--allow-all", read.argv)
        self.assertNotIn("--model", read.argv)
        self.assertNotIn("--reasoning-effort", read.argv)
        write = self.launch(mode="write")
        self.assertIn("--allow-all-tools", write.argv)
        self.assertIn("--sandbox", write.argv)
        self.assertIn("--disallow-temp-dir", write.argv)
        self.assertNotIn("--allow-all-paths", write.argv)
        self.assertNotIn("--allow-all", write.argv)
        full = self.launch(mode="full", session="session-id", model="custom/repo:model@latest", effort="high")
        self.assertIn("--allow-all", full.argv)
        self.assertIn("--resume=session-id", full.argv)
        self.assertIn("custom/repo:model@latest", full.argv)
        self.assertIn("high", full.argv)

    def test_protocol_requires_final_event_and_uses_final_answer(self):
        turns = [
            {"type": "session.start", "data": {"sessionId": "session-id"}},
            {"type": "assistant.message", "data": {"content": "partial", "toolRequests": [{"id": "tool"}]}},
            {"type": "assistant.message", "data": {"content": "PONG", "toolRequests": []}},
        ]
        result = self.run_fake(events=turns)
        self.assertIsNotNone(result.error)
        result = self.run_fake(events=[
            *turns, {"type": "result", "exitCode": 0, "sessionId": "session-id", "usage": {"premiumRequests": 2}},
        ])
        self.assertEqual(result.answer, "PONG")
        self.assertEqual(result.session_id, "session-id")
        self.assertEqual(result.usage, {"premiumRequests": 2})
        self.assertIsNone(result.error)
        self.assertEqual(read_calls(self.fake)[-1]["stdin"], self.request.prompt)
        self.assertEqual(read_calls(self.fake)[-1]["cwd"], str(self.cwd))
        result = self.run_fake(events=[*turns, {"type": "result", "exitCode": 5}])
        self.assertIn("5", result.error)
        self.assertIsNone(result.usage)
        result = self.run_fake(exit_code=2, stderr="authorization failed")
        self.assertIn("authorization failed", result.error)


class AntigravityTests(AdapterTests):
    cli = "antigravity"
    bin_name = "agy"
    bin_env = "AGY_BIN"

    def test_modes_and_resume(self):
        read = self.launch()
        self.assertIn("plan", read.argv)
        self.assertIsNone(read.stdin)
        self.assertEqual(read.argv[-2:], ["-p", self.request.prompt])
        self.assertNotIn("--sandbox", read.argv)
        self.assertNotIn("--dangerously-skip-permissions", read.argv)
        write = self.launch(mode="write", session="session-id", model="example-high", effort="high")
        self.assertIn("accept-edits", write.argv)
        self.assertIn("--sandbox", write.argv)
        self.assertIn("session-id", write.argv)
        self.assertIn("example-high", write.argv)
        self.assertNotIn("--effort", write.argv)
        self.assertNotIn("--dangerously-skip-permissions", write.argv)
        full = self.launch(mode="full", effort="high")
        self.assertIn("--dangerously-skip-permissions", full.argv)
        self.assertIn("--effort", full.argv)
        self.assertNotIn("--sandbox", full.argv)

    def test_protocol_errors_and_permission_retry_signal(self):
        result = self.run_fake(events=[
            {"conversation_id": "session-id", "status": "SUCCESS", "response": "partial",
             "denied_actions": [{"display_name": "终端"}, {"action": "shell"}, {"action": "shell"}]},
        ])
        self.assertEqual(result.session_id, "session-id")
        self.assertEqual(result.answer, "partial")
        self.assertIn("终端、shell", result.retry_reason)
        result = self.run_fake(events=[
            {"event": "init", "conversation_id": "session-id"},
            {"event": "result", "result": {"status": "SUCCESS", "response": "PONG", "usage": {"input_tokens": 4}}},
        ])
        self.assertEqual(result.answer, "PONG")
        self.assertIsNone(result.error)
        self.assertEqual(result.usage, {"input_tokens": 4})
        self.assertEqual(read_calls(self.fake)[-1]["cwd"], str(self.cwd))
        self.assertEqual(read_calls(self.fake)[-1]["argv"][-1], self.request.prompt)
        result = self.run_fake(events=[{"status": "ERROR", "error": "model rejected"}])
        self.assertEqual(result.error, "model rejected")
        self.assertIsNone(result.retry_reason)
        result = self.run_fake(exit_code=1, events=[{"status": "ERROR", "error": "HTTP 400"}])
        self.assertIn("HTTP 400", result.error)
        self.assertIsNotNone(self.run_fake(stdout="{broken}").error)


class DoubaoTests(AdapterTests):
    cli = "doubao"
    bin_name = "doubao"
    bin_env = "DOUBAO_BIN"

    def test_full_flags_and_stdin(self):
        full = self.launch(mode="full")
        self.assertEqual(full.argv[1:3], ["-C", str(self.cwd)])
        self.assertEqual(full.argv[-2:], ["-p", "-"])
        self.assertNotIn("--permission-mode", full.argv)
        self.assertNotIn("--model", full.argv)
        self.assertNotIn("--effort", full.argv)
        self.assertIn("--dangerously-bypass-approvals-and-sandbox", full.argv)
        self.assertEqual(full.stdin, self.request.prompt.encode())
        for model in ("123456", "豆包 测试模型"):
            spec = self.launch(mode="full", model=model, effort="high", session="session-id")
            self.assertEqual(spec.argv[spec.argv.index("--model") + 1], model)
            self.assertIn("high", spec.argv)
            self.assertEqual(spec.argv[spec.argv.index("--resume") + 1], "session-id")

    def test_nested_text_and_error(self):
        spec = self.launch(mode="full")
        result = self.run_fake(spec, events=[
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "session-id",
             "result": {"type": "text", "content": "完成"}},
        ])
        self.assertEqual(result.answer, "完成")
        self.assertEqual(result.session_id, "session-id")
        self.assertIsNone(result.usage)
        self.assertIsNone(result.error)
        self.assertEqual(read_calls(self.fake)[-1]["stdin"], self.request.prompt)
        self.assertEqual(read_calls(self.fake)[-1]["cwd"], str(self.cwd))
        result = self.run_fake(spec, events=[
            {"type": "result", "subtype": "success", "is_error": True, "errors": ["model unavailable"]},
        ])
        self.assertEqual(result.error, "model unavailable")
        self.assertIn("bad credentials", self.run_fake(spec, exit_code=1, stderr="bad credentials").error)
        self.assertIsNotNone(self.run_fake(spec, stdout="{bad JSON").error)


    def test_acp_read_write_and_resume_use_typed_permissions(self):
        self.fake.write_text(f"#!{sys.executable}\n" + r'''
import json
import sys
from pathlib import Path

def receive():
    return json.loads(sys.stdin.readline())

def reply(ident, result):
    send({"id": ident, "result": result})

def send(message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)

def update(text):
    send({"method": "session/update", "params": {"sessionId": "session-id",
          "update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": text}}}})

assert sys.argv[1:] == ["acp", "serve", "--model", "123456", "--effort", "high"]
init = receive()
assert init["method"] == "initialize" and init["params"]["clientInfo"]["name"] == "CLI Agent Runner"
assert init["params"]["clientCapabilities"]["terminal"] is False
reply(init["id"], {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}})
opened = receive()
assert opened["params"]["cwd"] == str(Path.cwd()) and opened["params"]["mcpServers"] == []
if opened["method"] == "session/load":
    assert opened["params"]["sessionId"] == "session-id"
    update("以前的答复")
    reply(opened["id"], {})
else:
    assert opened["method"] == "session/new"
    reply(opened["id"], {"sessionId": "session-id", "modes": {"currentModeId": "default"}})
mode = receive()
assert mode["method"] == "session/set_mode"
assert mode["params"] == {"sessionId": "session-id", "modeId": "default"}
reply(mode["id"], {})
prompt = receive()
assert prompt["method"] == "session/prompt"
base_text = "任务书包含 空格\n第二行"
write_text = base_text + "\n编辑测试文件"
assert prompt["params"]["prompt"] in ([{"type": "text", "text": base_text}],
                                       [{"type": "text", "text": write_text}])
edit_allowed = prompt["params"]["prompt"][0]["text"] == write_text
options = [{"kind": "allow_once", "optionId": "allow"}, {"kind": "reject_once", "optionId": "deny"}]
requests = [("execute", "session-id"), ("edit", "other-session"), ("edit", "session-id"),
            ("read", "session-id"), (None, "session-id")]
for ident, (kind, session) in enumerate(requests, 20):
    send({"id": ident, "method": "session/request_permission",
          "params": {"sessionId": session, "toolCall": {"kind": kind}, "options": options}})
    result = receive()
    allowed = kind == "read" or (kind == "edit" and session == "session-id" and edit_allowed)
    assert result["result"]["outcome"]["optionId"] == ("allow" if allowed else "deny")
    if allowed and kind == "edit":
        with Path("edited.txt").open("a", encoding="utf-8") as marker:
            marker.write(opened["method"] + "\n")
send({"id": 30, "method": "terminal/create", "params": {"sessionId": "session-id"}})
assert receive()["error"]["code"] == -32601
update("本次")
update("答复")
reply(prompt["id"], {"stopReason": "end_turn"})
'''.lstrip(), encoding="utf-8")
        edited_file = self.cwd / "edited.txt"
        for mode in ("read", "write"):
            for session in (None, "session-id"):
                with self.subTest(mode=mode, session=session):
                    prompt = self.request.prompt + "\n编辑测试文件" if mode == "write" else self.request.prompt
                    spec = self.launch(mode=mode, model="123456", effort="high", session=session, prompt=prompt)
                    self.assertNotIn("--dangerously-bypass-approvals-and-sandbox", spec.argv)
                    self.assertEqual("--allow-edits" in spec.argv, mode == "write")
                    with (self.job / "events.jsonl").open("wb") as stdout, (self.job / "stderr.log").open("wb") as stderr:
                        run = subprocess.run(spec.argv, input=spec.stdin, cwd=self.cwd,
                                             stdout=stdout, stderr=stderr, timeout=10, check=False)
                    result = self.adapter.parse_result(self.job, run.returncode)
                    self.assertIsNone(result.error, (self.job / "stderr.log").read_text())
                    self.assertEqual(result.answer, "本次答复")
                    self.assertEqual(result.session_id, "session-id")
                    self.assertIsNone(result.usage)
                    if mode == "read":
                        self.assertFalse(edited_file.exists())
        self.assertEqual(edited_file.read_text(encoding="utf-8").splitlines(), ["session/new", "session/load"])


    def test_acp_does_not_prompt_if_resumed_permission_cannot_be_verified(self):
        init = {"id": 1, "result": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}}
        alternatives = (
            [{"id": 2, "result": {"modes": {"currentModeId": "bypass_permissions"}}}],
            [{"method": "session/update", "params": {"sessionId": "session-id",
              "update": {"sessionUpdate": "current_mode_update", "currentModeId": "bypass_permissions"}}}],
            [{"id": 2, "result": {}}, {"id": 3, "error": {"message": "无权修改权限模式"}}],
        )
        for events in alternatives:
            with self.subTest(events=events):
                sent = io.StringIO()
                output = io.StringIO("\n".join(map(json.dumps, [init, *events])))
                client = AcpClient(sent, output)
                with self.assertRaises(AcpError):
                    client.turn(str(self.cwd), self.request.prompt, "session-id")
                self.assertTrue(any(json.loads(line)["method"] == "session/load"
                                    for line in sent.getvalue().splitlines()))
                self.assertNotIn("session/prompt", sent.getvalue())


class ClaudeTests(AdapterTests):
    cli = "claude"
    bin_name = "claude"
    bin_env = "CLAUDE_BIN"

    def test_modes_resume_and_environment(self):
        read = self.launch()
        self.assertIn("--safe-mode", read.argv)
        self.assertIn("Read,Glob,Grep", read.argv)
        self.assertIn("--permission-prompts", read.argv)
        self.assertIn("none", read.argv)
        self.assertNotIn("--dangerously-skip-permissions", read.argv)
        self.assertNotIn("--model", read.argv)
        self.assertNotIn("--effort", read.argv)
        self.assertFalse(any(key.startswith("CLAUDE_CODE_") or key == "ANTHROPIC_BASE_URL"
                             for key in (*read.env_keys, *read.env_overrides)))
        write = self.launch(mode="write")
        self.assertIn("--restricted", write.argv)
        self.assertIn("acceptEdits", write.argv)
        sandbox = json.loads(write.argv[write.argv.index("--settings") + 1])["sandbox"]
        self.assertTrue(sandbox["enabled"])
        self.assertTrue(sandbox["failIfUnavailable"])
        self.assertFalse(sandbox["allowUnsandboxedCommands"])
        self.assertNotIn("--dangerously-skip-permissions", write.argv)
        full = self.launch(mode="full", session="session-id", model="sample", effort="high")
        self.assertIn("--dangerously-skip-permissions", full.argv)
        self.assertIn("sample", full.argv)
        self.assertIn("high", full.argv)
        self.assertEqual(full.argv[full.argv.index("--resume") + 1], "session-id")

    def test_is_error_overrides_success_subtype(self):
        result = self.run_fake(events=[
            {"type": "result", "subtype": "success", "is_error": True, "result": "OAuth token revoked"},
        ])
        self.assertIn("claude auth login", result.error.splitlines()[0])
        self.assertIsNone(result.answer)
        result = self.run_fake(events=[
            {"type": "result", "subtype": "success", "is_error": False, "result": "完成",
             "session_id": "session-id", "usage": {"input_tokens": 2, "output_tokens": 1}},
        ])
        self.assertEqual(result.answer, "完成")
        self.assertEqual(result.session_id, "session-id")
        self.assertEqual(result.usage, {"input_tokens": 2, "output_tokens": 1})
        self.assertEqual(read_calls(self.fake)[-1]["stdin"], self.request.prompt)
        self.assertEqual(read_calls(self.fake)[-1]["cwd"], str(self.cwd))
        self.assertIn("rate limited", self.run_fake(exit_code=1, stderr="rate limited").error)
        self.assertIsNotNone(self.run_fake(stdout="{bad JSON").error)


class CodeBuddyTests(AdapterTests):
    cli = "codebuddy"
    bin_name = "codebuddy"
    bin_env = "CODEBUDDY_BIN"

    def test_modes_and_isolation(self):
        read = self.launch()
        self.assertIn("--strict-mcp-config", read.argv)
        self.assertEqual(read.argv[read.argv.index("--setting-sources") + 1], "")
        self.assertEqual(json.loads(read.argv[read.argv.index("--mcp-config") + 1]), {"mcpServers": {}})
        self.assertEqual(read.argv[read.argv.index("--tools") + 1], "Read,Glob,Grep")
        self.assertIn("Bash", read.argv[read.argv.index("--disallowedTools") + 1])
        self.assertNotIn("bypassPermissions", read.argv)
        self.assertNotIn("--model", read.argv)
        self.assertNotIn("--effort", read.argv)
        self.assertEqual(read.env_overrides["DISABLE_AUTOUPDATER"], "1")
        self.assertEqual(read.env_overrides["CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS"], "1")
        full = self.launch(mode="full", session="session-id", model="sample", effort="medium")
        self.assertIn("bypassPermissions", full.argv)
        self.assertNotIn("CODEBUDDY_IS_SANDBOX", full.env_overrides)
        self.assertIn("sample", full.argv)
        self.assertIn("medium", full.argv)
        self.assertEqual(full.argv[full.argv.index("--resume") + 1], "session-id")

    def test_write_authorizes_only_native_file_tools_on_new_and_resumed_jobs(self):
        for session in (None, "session-id"):
            with self.subTest(session=session):
                spec = self.launch(mode="write", session=session)
                args = spec.argv
                self.assertEqual(args[args.index("--permission-mode") + 1], "acceptEdits")
                enabled = set(args[args.index("--tools") + 1].split(","))
                authorized = set(args[args.index("--allowedTools") + 1].split(","))
                self.assertEqual(authorized, {"Edit", "Write", "MultiEdit", "NotebookEdit"})
                self.assertEqual(enabled, authorized | {"Read", "Glob", "Grep"})
                self.assertNotIn("bypassPermissions", args)
                self.assertNotIn("--dangerously-skip-permissions", args)
                self.assertIn("--strict-mcp-config", args)
                self.assertEqual(json.loads(args[args.index("--mcp-config") + 1]), {"mcpServers": {}})
                if session:
                    self.assertEqual(args[args.index("--resume") + 1], session)
                else:
                    self.assertNotIn("--resume", args)
                content = "resumed" if session else "created"
                result = self.run_fake(spec, write_files={"edited.txt": content}, events=[{
                    "type": "result", "is_error": False, "session_id": "session-id", "result": content,
                }])
                self.assertIsNone(result.error)
                self.assertEqual(result.session_id, "session-id")
                self.assertEqual((self.cwd / "edited.txt").read_text(encoding="utf-8"), content)

    def test_last_result_and_plain_text_error(self):
        result = self.run_fake(events=[
            {"type": "system", "subtype": "init", "session_id": "initial"},
            {"type": "result", "is_error": True, "result": "intermediate"},
            {"type": "result", "is_error": False, "result": "PONG", "session_id": "session-id",
             "usage": {"input_tokens": 8, "output_tokens": 5}},
        ])
        self.assertEqual(result.answer, "PONG")
        self.assertEqual(result.session_id, "session-id")
        self.assertEqual(result.usage, {"input_tokens": 8, "output_tokens": 5})
        self.assertIsNone(result.error)
        self.assertEqual(read_calls(self.fake)[-1]["stdin"], self.request.prompt)
        self.assertEqual(read_calls(self.fake)[-1]["cwd"], str(self.cwd))
        result = self.run_fake(stdout="请先登录 CodeBuddy")
        self.assertIn("请先登录", result.error)
        self.assertIn("quota exceeded", self.run_fake(exit_code=1, stderr="quota exceeded").error)
        self.assertIsNotNone(self.run_fake().error)
