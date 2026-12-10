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
import os
import sys
from pathlib import Path

assert sys.argv[1:] == ["acp"], sys.argv
write_mode = os.environ["KIMI_CODE_HOME"].endswith("kimi-write")
full_mode = os.environ["KIMI_CODE_HOME"].endswith("kimi-full")
native_mode = "auto" if full_mode else "default" if write_mode else "plan"
other_mode = "plan" if full_mode else "auto"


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
assert initialize["params"]["clientCapabilities"] == ({} if full_mode else {
    "fs": {"readTextFile": True, "writeTextFile": True},
    "terminal": True,
})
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
for option, value in (("mode", native_mode), ("model", "kimi-code/model"), ("thinking", "high")):
    setting = receive()
    assert setting["method"] == "session/set_config_option"
    assert setting["params"] == {"sessionId": session, "configId": option, "value": value}
    if (cwd / "reject-config").exists():
        send(id=setting["id"], result={"configOptions": [{"id": option, "currentValue": other_mode}]})
        sys.stdin.read()
        sys.exit(0)
    send(id=setting["id"], result={"configOptions": [{"id": option, "currentValue": value}]})

prompt = receive()
assert prompt["method"] == "session/prompt"
assert prompt["params"] == {"sessionId": session, "prompt": [{"type": "text", "text": "任务书\n第二行"}]}
if (cwd / "change-mode").exists():
    send(method="session/update", params={"sessionId": session, "update": {
        "sessionUpdate": "config_option_update", "configOptions": [{"id": "mode", "currentValue": other_mode}],
    }})
    sys.stdin.read()
    sys.exit(0)
if full_mode:
    target = cwd.parent / "native-full.txt"
    with target.open("a") as stream:
        stream.write("全权限样本\n")
else:
    assert callback("read", "fs/read_text_file", sessionId=session, path=str(cwd / "sample.txt"), line=2, limit=1)["result"] == {
        "content": "乙\n",
    }
for filename in ("../outside.txt", "link.txt"):
    assert "error" in callback("outside", "fs/read_text_file", sessionId=session, path=str(cwd / filename))
assert "error" in callback("wrong-session", "fs/read_text_file", sessionId="other", path=str(cwd / "sample.txt"))
target = str(cwd / "新增目录" / "结果.txt")
assert "error" in callback("other-write", "fs/write_text_file", sessionId="other", path=target, content="bad")
if write_mode:
    options = [{"optionId": "always", "kind": "allow_always"}, {"optionId": "once", "kind": "allow_once"}]
    def authorize(path, tool="Write"):
        return callback("authorize", "session/request_permission", sessionId=session, options=options,
                        toolCall={"title": tool, "locations": [{"path": str(path)}]})["result"]["outcome"]
    assert "error" in callback("unapproved-write", "fs/write_text_file", sessionId=session, path=target, content="bad")
    assert authorize(target) == {"outcome": "selected", "optionId": "once"}
    assert "error" in callback("mismatched-write", "fs/write_text_file", sessionId=session,
                               path=str(cwd / "unapproved.txt"), content="bad")
    assert authorize(target, "Bash") == {"outcome": "cancelled"}
    for path in (cwd.parent / "new-folder" / "outside.txt", cwd / "link.txt", cwd / ".git" / "config"):
        assert authorize(path, "Edit") == {"outcome": "cancelled"}
        assert "error" in callback("deny-write", "fs/write_text_file", sessionId=session, path=str(path), content="bad")
    assert callback("write", "fs/write_text_file", sessionId=session, path=target, content="新内容")["result"] == {}
    assert "error" in callback("replayed-write", "fs/write_text_file", sessionId=session, path=target, content="bad")
else:
    assert "error" in callback("write", "fs/write_text_file", sessionId=session, path=target, content="bad")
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

    def test_qwen_write_auto_approves_edits_and_preserves_the_native_session(self):
        fake = make_fake_cli(self.root / "bin", "qwen")
        for session in (None, "qwen-session"):
            with self.subTest(session=session):
                target = "qwen-new.txt" if session is None else "qwen-resumed.txt"
                set_behavior(fake, write_files={target: "qwen fixture"}, events=[{
                    "type": "result", "subtype": "success", "is_error": False,
                    "session_id": "qwen-session", "result": "已写入",
                }])
                launch = self.launch(qwen, "qwen", fake, mode="write", session=session)
                result = self.run_fake(qwen, launch)
                self.assertEqual(launch.argv[launch.argv.index("--approval-mode") + 1], "auto-edit")
                self.assertIn("--sandbox", launch.argv)
                self.assertIn("--safe-mode", launch.argv)
                denied = launch.argv[launch.argv.index("--exclude-tools") + 1].split(",")
                self.assertIn("run_shell_command", denied)
                self.assertNotIn("write_file", denied)
                self.assertNotIn("--yolo", launch.argv)
                if sys.platform == "darwin":
                    self.assertEqual(launch.env_overrides["QWEN_SANDBOX"], "sandbox-exec")
                if session is not None:
                    self.assertEqual(launch.argv[-2:], ["--resume", session])
                self.assertEqual((self.cwd / target).read_text(), "qwen fixture")
                self.assertEqual((result.answer, result.session_id), ("已写入", "qwen-session"))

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

    def test_trae_write_uses_workspace_sandbox_for_both_native_entry_points(self):
        fake = make_fake_cli(self.root / "bin", "traecli")
        for session in (None, "trae-session"):
            with self.subTest(session=session):
                target = "trae-new.txt" if session is None else "trae-resumed.txt"
                set_behavior(fake, write_files={target: "trae fixture"}, events=[
                    {"type": "thread.started", "thread_id": "trae-session"},
                    {"type": "turn.started"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "已写入"}},
                    {"type": "turn.completed"},
                ])
                launch = self.launch(trae, "trae", fake, mode="write", session=session)
                result = self.run_fake(trae, launch)
                self.assertIn('default_permissions=":workspace"', launch.argv)
                self.assertIn('sandbox_mode="workspace-write"', launch.argv)
                self.assertIn('approval_policy="never"', launch.argv)
                if session is None:
                    self.assertEqual(launch.argv[launch.argv.index("--sandbox") + 1], "workspace-write")
                else:
                    self.assertEqual(launch.argv[1:3], ["exec", "resume"])
                    self.assertNotIn("--sandbox", launch.argv)
                    self.assertEqual(launch.argv[-2:], [session, "-"])
                self.assertEqual((self.cwd / target).read_text(), "trae fixture")
                self.assertEqual((result.answer, result.session_id), ("已写入", "trae-session"))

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

    def test_kimi_write_is_scoped_and_keeps_policy_separate_after_resume(self):
        fake = self.make_kimi()
        options = {"model": "kimi-code/model", "effort": "high"}
        self.launch(kimi, "kimi", fake, **options)
        read_config = (self.profile / "config.toml").read_bytes()
        self.assertIn(b'enabled = ["Read"]', read_config)
        for session in (None, "kimi-session"):
            with self.subTest(session=session):
                spec = self.launch(kimi, "kimi", fake, mode="write", session=session, **options)
                self.assertEqual(spec.argv[-2:], ["--mode", "write"])
                write_home = Path(spec.env_overrides["KIMI_CODE_HOME"])
                self.assertEqual(write_home, self.profile.with_name("kimi-write"))
                self.assertIn('enabled = ["Read", "Write", "Edit"]', (write_home / "config.toml").read_text())
                result = self.run_fake(kimi, spec)
                self.assertIsNone(result.error)
                self.assertEqual(result.session_id, "kimi-session")
                self.assertEqual((self.cwd / "新增目录" / "结果.txt").read_text(), "新内容")
                self.assertFalse((self.root / "new-folder").exists())
                self.assertEqual((self.profile / "config.toml").read_bytes(), read_config)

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

    def test_kimi_full_uses_native_auto_without_host_filesystem_or_terminal(self):
        fake = self.make_kimi()
        opts = {"model": "kimi-code/model", "effort": "high"}
        self.launch(kimi, "kimi", fake, mode="read", **opts)
        self.launch(kimi, "kimi", fake, mode="write", **opts)
        profiles = [self.profile, self.profile.with_name("kimi-write")]
        previous = [(profile / "config.toml").read_bytes() for profile in profiles]
        for session in (None, "kimi-session"):
            spec = self.launch(kimi, "kimi", fake, mode="full", session=session, **opts)
            self.assertEqual(spec.argv[-2:], ["--mode", "full"])
            full = Path(spec.env_overrides["KIMI_CODE_HOME"])
            self.assertEqual(full, self.profile.with_name("kimi-full"))
            self.assertNotIn("[tools]", (full / "config.toml").read_text())
            result = self.run_fake(kimi, spec)
            self.assertIsNone(result.error)
            self.assertEqual(result.session_id, "kimi-session")
        self.assertEqual((self.root / "native-full.txt").read_text(), "全权限样本\n全权限样本\n")
        self.assertEqual([(profile / "config.toml").read_bytes() for profile in profiles], previous)
        (self.cwd / "change-mode").touch()
        failed = self.run_fake(kimi, spec)
        self.assertIn("离开了全权限 Auto", failed.error)

    def make_kimi(self) -> Path:
        fake = self.root / "fake-kimi"
        fake.write_text(f"#!{sys.executable}\n" + _FAKE_KIMI, encoding="utf-8")
        fake.chmod(0o700)
        (self.cwd / "sample.txt").write_text("甲\n乙\n丙\n", encoding="utf-8")
        outside = self.root / "outside.txt"
        outside.write_text("仅用于测试权限边界", encoding="utf-8")
        (self.cwd / "link.txt").symlink_to(outside)
        return fake

    def test_qwen_full_enables_native_execution_on_new_and_resumed_sessions(self):
        fake = make_fake_cli(self.root / "bin", "qwen")
        for session in (None, "qwen-session"):
            with self.subTest(session=session):
                target = "qwen-full-new.txt" if session is None else "qwen-full-resumed.txt"
                set_behavior(fake, write_files={f"../{target}": "qwen full fixture"}, events=[{
                    "type": "result", "subtype": "success", "is_error": False,
                    "session_id": "qwen-session", "result": "完成",
                }])
                spec = self.launch(qwen, "qwen", fake, mode="full", session=session)
                result = self.run_fake(qwen, spec)
                self.assertEqual(spec.argv[spec.argv.index("--approval-mode") + 1], "yolo")
                self.assertIn("--safe-mode", spec.argv)
                self.assertNotIn("--sandbox", spec.argv)
                self.assertNotIn("--exclude-tools", spec.argv)
                self.assertEqual(spec.env_overrides["QWEN_SANDBOX"], "false")
                if session is None:
                    self.assertNotIn("--resume", spec.argv)
                else:
                    self.assertEqual(spec.argv[-2:], ["--resume", session])
                self.assertEqual((self.root / target).read_text(), "qwen full fixture")
                self.assertEqual((result.answer, result.session_id, result.error), ("完成", "qwen-session", None))

    def test_trae_full_bypasses_native_sandbox_on_new_and_resumed_sessions(self):
        fake = make_fake_cli(self.root / "bin", "traecli")
        for session in (None, "trae-session"):
            with self.subTest(session=session):
                target = "trae-full-new.txt" if session is None else "trae-full-resumed.txt"
                set_behavior(fake, write_files={f"../{target}": "trae full fixture"}, events=[
                    {"type": "thread.started", "thread_id": "trae-session"},
                    {"type": "item.completed", "item": {"type": "agent_message", "text": "完成"}},
                    {"type": "turn.completed"},
                ])
                spec = self.launch(trae, "trae", fake, mode="full", session=session)
                result = self.run_fake(trae, spec)
                self.assertIn("--dangerously-bypass-approvals-and-sandbox", spec.argv)
                self.assertNotIn("--sandbox", spec.argv)
                self.assertFalse(any(flag.startswith(("sandbox_mode=", "default_permissions=")) for flag in spec.argv))
                self.assertIn("--ignore-user-config", spec.argv)
                self.assertIn("mcp_servers={}", spec.argv)
                self.assertEqual([name for flag, name in zip(spec.argv, spec.argv[1:]) if flag == "--disable"],
                                 ["hooks", "plugins"])
                if session is None:
                    self.assertEqual(spec.argv[1:3], ["exec", "--json"])
                    self.assertEqual(spec.argv[-3:], ["--color", "never", "-"])
                else:
                    self.assertEqual(spec.argv[1:3], ["exec", "resume"])
                    self.assertNotIn("--color", spec.argv)
                    self.assertEqual(spec.argv[-2:], [session, "-"])
                self.assertEqual((self.root / target).read_text(), "trae full fixture")
                self.assertEqual((result.answer, result.session_id, result.error), ("完成", "trae-session", None))


if __name__ == "__main__":
    unittest.main()
