"""用假 CLI 核对三种原生协议，不调用认证或模型服务。"""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from helpers import make_fake_cli, read_calls, set_behavior
from agent_adapters import kimi, qwen, trae
from agent_types import AdapterError, Request


_FAKE_KIMI = r"""
import json
import sys
from pathlib import Path

assert sys.argv[1:] == ["acp"], sys.argv


def send(**message):
    print(json.dumps({"jsonrpc": "2.0", **message}), flush=True)


def receive():
    return json.loads(sys.stdin.readline())


def callback(request_id, method, **params):
    send(id=request_id, method=method, params=params)
    reply = receive()
    assert reply["id"] == request_id, reply
    return reply


initialize = receive()
assert initialize["method"] == "initialize"
assert initialize["params"]["clientCapabilities"] == {
    "fs": {"readTextFile": True, "writeTextFile": True},
    "terminal": True,
}
send(id=initialize["id"], result={"protocolVersion": 1, "agentCapabilities": {"loadSession": True}})
opened = receive()
cwd = Path(opened["params"]["cwd"])
assert cwd == Path.cwd() and opened["params"]["mcpServers"] == []
session = "kimi-session"
if opened["method"] == "session/load":
    assert opened["params"]["sessionId"] == session
    send(method="session/update", params={"sessionId": session, "update": {
        "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "旧答复"},
    }})
    send(id=opened["id"], result={})
else:
    assert opened["method"] == "session/new"
    send(id=opened["id"], result={"sessionId": session})
for option, value in (("mode", "plan"), ("model", "kimi-code/model"), ("thinking", "high")):
    setting = receive()
    assert setting["method"] == "session/set_config_option"
    assert setting["params"] == {"sessionId": session, "configId": option, "value": value}
    if (cwd / "reject-config").exists():
        send(id=setting["id"], result={"configOptions": [{"id": option, "currentValue": "auto"}]})
        sys.stdin.read()
        sys.exit(0)
    send(id=setting["id"], result={"configOptions": [{"id": option, "currentValue": value}]})

prompt = receive()
assert prompt["method"] == "session/prompt"
assert prompt["params"] == {"sessionId": session, "prompt": [{"type": "text", "text": "任务书\n第二行"}]}
if (cwd / "change-mode").exists():
    send(method="session/update", params={"sessionId": session, "update": {
        "sessionUpdate": "config_option_update", "configOptions": [{"id": "mode", "currentValue": "auto"}],
    }})
    sys.stdin.read()
    sys.exit(0)
assert callback("read", "fs/read_text_file", sessionId=session, path=str(cwd / "sample.txt"), line=2, limit=1)["result"] == {
    "content": "乙\n",
}
for filename in ("../outside.txt", "link.txt"):
    assert "error" in callback("outside", "fs/read_text_file", sessionId=session, path=str(cwd / filename))
assert "error" in callback("wrong-session", "fs/read_text_file", sessionId="other", path=str(cwd / "sample.txt"))
assert "error" in callback("write", "fs/write_text_file", sessionId=session, path=str(cwd / "sample.txt"), content="bad")
assert "error" in callback("shell", "terminal/create", sessionId=session, command="bad")
assert callback("approval", "session/request_permission", sessionId=session, options=[
    {"optionId": "allow", "kind": "allow_once"},
])["result"] == {"outcome": {"outcome": "cancelled"}}
send(method="session/update", params={"sessionId": session, "update": {
    "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "新答复"},
}})
send(id=prompt["id"], result={"stopReason": "end_turn", "usage": {"inputTokens": 9, "outputTokens": 4}})
sys.stdin.read()
"""


class DomesticAdaptersTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.cwd = self.root / "带 空格的目录"
        self.cwd.mkdir()
        self.job = self.root / "job"
        self.job.mkdir()
        self.profile = self.root / "runner-data" / "profiles" / "kimi"
        env = patch.dict(os.environ, {"CLI_AGENT_RUNNER_DATA_DIR": str(self.root / "runner-data")})
        env.start()
        self.addCleanup(env.stop)

    def launch(self, module, name, fake, **options):
        req = Request(name, "任务书\n第二行", self.cwd, "read")
        with patch.dict(os.environ, {f"{name.upper()}_BIN": str(fake)}):
            return module.build_launch(replace(req, **options), self.job)

    def run_fake(self, module, launch):
        with (self.job / "events.jsonl").open("wb") as stdout, (self.job / "stderr.log").open("wb") as stderr:
            child = subprocess.run(
                launch.argv, input=launch.stdin, cwd=self.cwd,
                env={"PATH": os.environ["PATH"], **launch.env_overrides},
                stdout=stdout, stderr=stderr, timeout=10, check=False,
            )
        return module.parse_result(self.job, child.returncode)

    def test_qwen_stream_json_and_exact_resume(self):
        fake = make_fake_cli(self.root / "bin", "qwen")
        set_behavior(fake, events=[
            {"type": "system", "subtype": "session_start", "session_id": "qwen-session"},
            {"type": "result", "subtype": "success", "is_error": False, "session_id": "qwen-session",
             "result": "总结", "usage": {"input_tokens": 10, "output_tokens": 2}},
        ])
        launch = self.launch(qwen, "qwen", fake, model="qwen3-coder-plus", session="qwen-session")
        result = self.run_fake(qwen, launch)
        call = read_calls(fake)[0]
        self.assertEqual(call["stdin"], "任务书\n第二行")
        self.assertEqual(call["cwd"], str(self.cwd))
        self.assertIn("--safe-mode", call["argv"])
        self.assertEqual(call["argv"][call["argv"].index("--approval-mode") + 1], "plan")
        self.assertEqual(call["argv"][-4:], ["--model", "qwen3-coder-plus", "--resume", "qwen-session"])
        self.assertEqual(result.answer, "总结")
        self.assertEqual(result.session_id, "qwen-session")
        self.assertEqual(result.usage, {"input_tokens": 10, "output_tokens": 2})
        self.assertIsNone(result.error)
        with self.assertRaisesRegex(AdapterError, "逐次推理强度"):
            self.launch(qwen, "qwen", fake, effort="high")

    def test_trae_uses_sandbox_and_codex_family_events(self):
        fake = make_fake_cli(self.root / "bin", "traecli")
        set_behavior(fake, events=[
            {"type": "thread.started", "thread_id": "trae-session"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "最终答复"}},
            {"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}},
        ])
        first = self.launch(trae, "trae", fake)
        self.assertEqual(first.argv[1], "exec")
        self.assertEqual(first.argv[first.argv.index("--sandbox") + 1], "read-only")
        launch = self.launch(trae, "trae", fake, model="trae-model", effort="high", session="trae-session")
        result = self.run_fake(trae, launch)
        call = read_calls(fake)[0]
        self.assertEqual(call["stdin"], "任务书\n第二行")
        self.assertEqual(call["argv"][1:3], ["exec", "resume"])
        self.assertIn('default_permissions=":read-only"', call["argv"])
        self.assertIn('sandbox_mode="read-only"', call["argv"])
        self.assertIn('model_reasoning_effort="high"', call["argv"])
        self.assertIn("--ignore-user-config", call["argv"])
        self.assertNotIn("-o", call["argv"])
        self.assertNotIn("--color", call["argv"])
        self.assertEqual(call["argv"][-2:], ["trae-session", "-"])
        self.assertEqual(result.answer, "最终答复")
        self.assertEqual(result.session_id, "trae-session")
        self.assertEqual(result.usage, {"input_tokens": 7, "output_tokens": 3})
        self.assertIsNone(result.error)

    def test_trae_does_not_accept_a_reply_without_turn_completion(self):
        fake = make_fake_cli(self.root / "bin", "traecli")
        set_behavior(fake, events=[
            {"type": "thread.started", "thread_id": "trae-session"},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "阶段答复"}},
        ])
        result = self.run_fake(trae, self.launch(trae, "trae", fake))
        self.assertEqual(result.error, "TRAE CLI 没有确认本轮完成")
        self.assertIsNone(result.answer)
        self.assertIsNone(result.session_id)

    def test_kimi_applies_plan_on_both_new_and_resumed_sessions(self):
        fake = self.make_kimi()
        for session in (None, "kimi-session"):
            with self.subTest(session=session):
                launch = self.launch(kimi, "kimi", fake, model="kimi-code/model", effort="high", session=session)
                self.assertEqual(launch.env_overrides["KIMI_CODE_HOME"], str(self.profile))
                self.assertEqual(launch.env_overrides, kimi.read_environment(self.cwd))
                result = self.run_fake(kimi, launch)
                self.assertEqual(result.answer, "新答复")
                self.assertEqual(result.session_id, "kimi-session")
                self.assertEqual(result.usage, {"inputTokens": 9, "outputTokens": 4})
                self.assertIsNone(result.error)
                self.assertEqual((self.cwd / "sample.txt").read_text(encoding="utf-8"), "甲\n乙\n丙\n")

    def test_kimi_rejects_executable_profile_and_project_customizations(self):
        fake = self.make_kimi()
        self.launch(kimi, "kimi", fake)
        native_config = self.profile / "config.toml"
        original = native_config.read_text(encoding="utf-8")
        self.assertIn('enabled = ["Read"]', original)
        native_config.write_text(original + '\n[[hooks]]\ncommand = "bad"\n', encoding="utf-8")
        with self.assertRaisesRegex(AdapterError, "钩子"):
            self.launch(kimi, "kimi", fake)
        native_config.write_text(original, encoding="utf-8")
        for relative in ("mcp.json", "plugins/installed.json"):
            extension = self.profile / relative
            extension.parent.mkdir(parents=True, exist_ok=True)
            extension.touch()
            with self.subTest(relative=relative), self.assertRaisesRegex(AdapterError, "MCP 或已安装插件"):
                self.launch(kimi, "kimi", fake)
            extension.unlink()
        (self.root / ".kimi-code").mkdir()
        (self.root / ".kimi-code" / "mcp.json").touch()
        with self.assertRaisesRegex(AdapterError, "项目 MCP"):
            self.launch(kimi, "kimi", fake)

    def test_kimi_refuses_unconfirmed_plan_or_mode_change(self):
        fake = self.make_kimi()
        launch = self.launch(kimi, "kimi", fake, model="kimi-code/model", effort="high")
        for marker, error in (("reject-config", "未确认设置"), ("change-mode", "离开了只读")):
            with self.subTest(marker=marker):
                switch = self.cwd / marker
                switch.touch()
                try:
                    result = self.run_fake(kimi, launch)
                    self.assertIn(error, result.error)
                    self.assertIsNone(result.answer)
                finally:
                    switch.unlink()

    def make_kimi(self) -> Path:
        fake = self.root / "fake-kimi"
        fake.write_text(f"#!{sys.executable}\n" + _FAKE_KIMI, encoding="utf-8")
        fake.chmod(0o700)
        (self.cwd / "sample.txt").write_text("甲\n乙\n丙\n", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("仅用于测试权限边界", encoding="utf-8")
        (self.cwd / "link.txt").symlink_to(outside)
        return fake

    def test_write_and_full_are_rejected_before_binary_lookup(self):
        for name, module in (("qwen", qwen), ("kimi", kimi), ("trae", trae)):
            for mode in ("write", "full"):
                with self.subTest(name=name, mode=mode), self.assertRaisesRegex(AdapterError, "仅支持 read"):
                    self.launch(module, name, self.root / "missing-bin", mode=mode)


if __name__ == "__main__":
    unittest.main()
