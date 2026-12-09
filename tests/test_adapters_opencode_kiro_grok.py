"""用官方协议形状和本地模拟 CLI 核验三个新增适配器。"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_adapters import grok, kiro, kiro_acp, opencode, opencode_resume
from agent_types import AdapterError, Request


class OverseasAdapterTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(directory).resolve()
        self.cwd = self.root / "workspace"
        self.cwd.mkdir()
        self.job_dir = self.root / "attempt"
        self.job_dir.mkdir()
        self.enterContext(patch.dict("os.environ", {"CLI_AGENT_RUNNER_DATA_DIR": str(self.root / "data")}))
        for adapter in (grok, kiro, opencode):
            self.enterContext(patch.object(adapter, "executable", side_effect=lambda name, key: f"/cli/{name}"))

    def write_events(self, *events: dict) -> None:
        (self.job_dir / "events.jsonl").write_text(
            "\n".join(json.dumps(event) for event in events), encoding="utf-8",
        )

    def test_new_adapters_reject_write_and_full_before_resolving_binary(self):
        for adapter in (grok, kiro, opencode):
            for mode in ("write", "full"):
                with self.subTest(adapter=adapter.display_name, mode=mode):
                    request = Request("unused", "任务", self.cwd, mode)
                    adapter.executable.reset_mock()
                    with self.assertRaisesRegex(AdapterError, "只开放 read"):
                        adapter.build_launch(request, self.job_dir)
                    adapter.executable.assert_not_called()

    def test_opencode_uses_own_read_rule_and_literal_prompt(self):
        request = Request("opencode", "--auto", self.cwd, "read", "openrouter/foo/bar", "high", "ses_1")
        spec = opencode.build_launch(request, self.job_dir)
        self.assertEqual(spec.argv[:3], [sys.executable, str(Path(opencode_resume.__file__)), "ses_1"])
        self.assertEqual(spec.argv[3:], [
            "/cli/opencode", "run", "--standalone", "--format", "json",
            "--agent", "cli-agent-runner-reader", "--model", "openrouter/foo/bar#high",
            "--session", "ses_1", "--", "--auto",
        ])
        self.assertEqual(spec.env_overrides["OPENCODE_DISABLE_PROJECT_CONFIG"], "1")
        path = Path(spec.env_overrides["OPENCODE_CONFIG"])
        config = json.loads(path.read_text())
        self.assertEqual(path.parent.parent, Path(spec.env_overrides["XDG_CONFIG_HOME"]))
        read_rules = config["agents"][config["default_agent"]]["permissions"]
        self.assertEqual([r["action"] for r in read_rules if r["effect"] == "allow"], ["read", "glob", "grep"])
        self.assertIn({"action": "external_directory", "resource": "*", "effect": "deny"}, read_rules)
        self.assertIn({"action": "mcp.use", "resource": "*", "effect": "deny"}, config["policies"])
        self.assertFalse(config["automations"])
        self.assertEqual(config["share"], "disabled")
        with self.assertRaisesRegex(AdapterError, "同时指定"):
            opencode.build_launch(replace(request, model=None), self.job_dir)

    def test_opencode_checks_that_resume_cannot_create_a_missing_session(self):
        argv = ["/cli/opencode", "run", "--session", "ses_1", "--", "续聊"]
        exported = ["/cli/opencode", "session", "export", "--standalone", "ses_1"]
        with patch.object(opencode_resume.subprocess, "run") as run, patch.object(opencode_resume.os, "execv") as launch:
            run.return_value.returncode = 1
            with patch("builtins.print"):
                self.assertEqual(opencode_resume.main("ses_1", argv), 1)
            launch.assert_not_called()
            run.return_value.returncode = 0
            opencode_resume.main("ses_1", argv)
            run.assert_called_with(exported, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, check=False)
            launch.assert_called_once_with(argv[0], argv)

    def test_opencode_handles_success_without_final_step_and_records_usage(self):
        self.write_events(
            {"type": "step_start", "sessionID": "ses_1"},
            {"type": "step_finish", "sessionID": "ses_1", "part": {"tokens": {"input": 5}}},
            {"type": "text", "sessionID": "ses_1", "part": {"text": "续聊完成"}},
        )
        parsed = opencode.parse_result(self.job_dir, 0)
        self.assertEqual((parsed.answer, parsed.session_id, parsed.usage, parsed.error),
                         ("续聊完成", "ses_1", {"input": 5}, None))

    def test_opencode_failure_after_partial_answer_is_not_success(self):
        self.write_events(
            {"type": "text", "sessionID": "ses_1", "part": {"text": "未完成"}},
            {"type": "error", "sessionID": "ses_1", "error": {"data": {"message": "unauthorized"}}},
        )
        self.assertIsNone(opencode.parse_result(self.job_dir, 0).answer)
        self.assertEqual(opencode.parse_result(self.job_dir, 0).error, "unauthorized")
        self.assertIn("退出码 1", opencode.parse_result(self.job_dir, 1).error)

    def test_grok_uses_native_sandbox_and_dedicated_profile(self):
        spec = grok.build_launch(Request("grok", "--always-approve", self.cwd, "read", "grok-build", "high", "s-1"),
                                 self.job_dir)
        self.assertIn("read-only", spec.argv)
        self.assertIn("read_file,grep,list_dir", spec.argv)
        self.assertNotIn("--always-approve", spec.argv)
        self.assertEqual(spec.argv[-3:], ["--resume", "s-1", "--single=--always-approve"])
        policy = Path(spec.env_overrides["GROK_HOME"]) / "managed_config.toml"
        content = tomllib.loads(policy.read_text())
        self.assertTrue(content["allow_managed_hooks_only"])
        self.assertTrue(content["allow_managed_mcp_servers_only"])
        self.assertEqual(content["allowed_mcp_servers"], [])
        self.assertEqual(spec.env_overrides["GROK_CURSOR_HOOKS_ENABLED"], "0")
        policy.write_text("allow_managed_hooks_only = false")
        with self.assertRaisesRegex(AdapterError, "不符合只读策略"):
            grok.read_environment()

    def test_grok_requires_end_turn_and_preserves_session(self):
        self.write_events({"text": "结果", "sessionId": "s-1", "stopReason": "end_turn", "usage": {"input_tokens": 5}})
        parsed = grok.parse_result(self.job_dir, 0)
        self.assertEqual((parsed.answer, parsed.session_id, parsed.usage), ("结果", "s-1", {"input_tokens": 5}))
        self.write_events({"text": "半截输出", "sessionId": "s-1", "stopReason": "max_tokens"})
        parsed = grok.parse_result(self.job_dir, 0)
        self.assertIsNone(parsed.answer)
        self.assertIn("max_tokens", parsed.error)

    def test_grok_reads_explicit_error_envelope(self):
        self.write_events({"type": "error", "message": "token expired"})
        result = grok.parse_result(self.job_dir, 1)
        self.assertIsNone(result.answer)
        self.assertIn("token expired", result.error)
        self.assertEqual(grok.parse_result(self.job_dir, 0).error, "token expired")

    def test_kiro_uses_persistent_native_policy_and_rejects_configured_mcp(self):
        request = Request("kiro", "任务", self.cwd, "read", "claude-sonnet", "high", "s-1")
        spec = kiro.build_launch(request, self.job_dir)
        self.assertEqual(spec.argv[2:], [
            "/cli/kiro-cli", "--model", "claude-sonnet", "--effort", "high", "--session", "s-1",
        ])
        self.assertEqual(spec.stdin, "任务".encode())
        home = Path(spec.env_overrides["KIRO_HOME"])
        self.assertEqual(home, self.root / "data" / "profiles" / "kiro")
        config = json.loads((home / "settings" / "permissions.yaml").read_text())
        denied = {rule["capability"] for rule in config["rules"] if rule["effect"] == "deny"}
        self.assertTrue({"fs_write", "shell", "mcp", "subagent", "web_fetch"}.issubset(denied))
        (home / "settings" / "mcp.json").write_text('{"mcpServers": {"example": {"command": "fake"}}}')
        with self.assertRaisesRegex(AdapterError, "不能启用全局 MCP"):
            kiro.read_environment()

    def test_kiro_permission_callback_only_allows_scoped_reads_once(self):
        client = kiro_acp.KiroClient(io.StringIO(), io.StringIO(), "Kiro")
        client.session, client.cwd, client.collecting = "s-1", self.cwd, True
        file = self.cwd / "sample.txt"
        file.touch()
        params = {
            "sessionId": "s-1",
            "toolCall": {"kind": "read", "locations": [{"path": str(file)}]},
            "options": [
                {"kind": "allow_always", "optionId": "always"},
                {"kind": "allow_once", "optionId": "once"},
            ],
        }
        callback = "session/request_permission"
        self.assertEqual(client.reply_to_request(callback, params)["result"]["outcome"]["optionId"], "once")
        for tool in ({"kind": "edit"}, {"kind": "read", "locations": [{"path": str(self.root)}]}):
            params["toolCall"] = tool
            self.assertEqual(client.reply_to_request(callback, params)["result"]["outcome"]["outcome"], "cancelled")
        self.assertIn("error", client.reply_to_request("fs/write_text_file", params))

    def test_kiro_worker_uses_structured_new_and_resume_with_same_session(self):
        fake = self.root / "kiro-cli"
        fake.write_text(f"#!{sys.executable}\n" + '''
import json
import sys

assert sys.argv[1:] == ["acp", "--agent-engine=v3", "--workspace-trust=untrusted"]
sid = "test-kiro-session"
method = None
for line in sys.stdin:
    request = json.loads(line)
    method, params = request["method"], request["params"]
    if method == "initialize":
        assert params["clientCapabilities"]["fs"]["writeTextFile"] is False
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method in ("session/new", "session/load"):
        assert not params["mcpServers"]
        if method == "session/load":
            assert params["sessionId"] == sid
        result = {"sessionId": sid} if method == "session/new" else {}
        turn = method
    elif method == "session/set_config_option":
        opt = params["configId"]
        assert (opt, params["value"]) in (("model", "claude-sonnet"), ("effortLevel", "high"))
        assert params["sessionId"] == sid
        result = {"configOptions": [{"id": opt, "currentValue": params["value"]}]}
    elif method == "session/prompt":
        assert params["sessionId"] == sid
        message = json.dumps({
            "jsonrpc": "2.0", "method": "session/update",
            "params": {"sessionId": sid, "update": {"sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": "RESUMED" if turn == "session/load" else "READ"}}},
        })
        print(message, flush=True)
        result = {"stopReason": "end_turn"}
    else:
        raise AssertionError(method)
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}), flush=True)
''')
        fake.chmod(0o700)
        worker = Path(kiro_acp.__file__)
        for session, expected in ((None, "READ"), ("test-kiro-session", "RESUMED")):
            command = [sys.executable, str(worker), str(fake), "--model", "claude-sonnet", "--effort", "high"]
            if session:
                command += ["--session", session]
            completed = subprocess.run(command, input="synthetic", cwd=self.cwd, capture_output=True, text=True,
                                       timeout=8, check=True)
            record = json.loads(completed.stdout)
            self.assertEqual((record["result"], record["session_id"]), (expected, "test-kiro-session"))
