"""使用隔离的假 SSH 进程验证 JSON 传输、身份固定、权限和失败语义。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import helpers
import agent_nodes
import agent_ssh


def reply(node_id="unique-1", **result):
    return {"stdout": json.dumps({"version": 1, "node_id": node_id, "ok": True, "result": result})}


class SSHTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"
        self.fake = helpers.make_fake_cli(Path(tmp.name) / "bin", "ssh")
        fake = patch("agent_ssh._SSH", str(self.fake))
        fake.start()
        self.addCleanup(fake.stop)
        self.register()

    def register(self, name="mac", **params):
        return agent_nodes.manage(self.root, action="register", node=name, **params)

    def call(self, action, *, node="mac", timeout=10, **payload):
        return agent_ssh.call(self.root, node, action, payload, timeout)

    def calls(self):
        return [json.loads(line) for line in (self.fake.parent / "calls.jsonl").read_text().splitlines()]

    def test_usage_match_extension_keeps_legacy_payload(self):
        helpers.set_behavior(self.fake, sequence=[reply(), reply(entries=[])])
        self.call("usage", cli="codex", refresh=True, _scope_nonce="a"*32)
        hello, usage = [json.loads(c["stdin"]) for c in self.calls()]
        self.assertNotIn("scope_nonce", hello)
        self.assertEqual(usage["scope_nonce"], "a"*32)
        self.assertEqual(usage["payload"], {"cli": "codex", "refresh": True})

    def test_check_and_refresh_cache(self):
        preflight = {"cli": "codex", "cwd": "/project", "mode": "read", "ready": None}
        helpers.set_behavior(self.fake, **reply(system="Darwin", clis=["codex"], running=1, secret="api",
                                                preflight={**preflight, "secret": "ignore"}))
        info = agent_nodes.manage(self.root, action="check", node="mac", **{k: preflight[k] for k in ("cli", "cwd", "mode")})
        self.assertEqual(info["node_id"], "unique-1")
        self.assertEqual(info["health"]["preflight"], preflight)
        self.assertEqual(info["health"]["status"], "online")
        self.assertNotIn("secret", (self.root / "nodes.json").read_text())
        self.assertFalse(agent_nodes.manage(self.root)["nodes"][0]["health"]["stale"])
        with patch("agent_nodes.time.time", return_value=info["health"]["checked_at"] + 301):
            self.assertTrue(agent_nodes.get(self.root, "mac")["health"]["stale"])
        self.assertEqual(len(self.calls()), 1)
        helpers.set_behavior(self.fake, exit_code=255, stderr="private 123")
        result = agent_nodes.manage(self.root, refresh=True)
        self.assertEqual(result["nodes"][0]["health"]["status"], "unreachable")
        self.assertNotIn("private", json.dumps(result))
        self.assertEqual(agent_nodes.get(self.root, "mac")["node_id"], "unique-1")
        self.assertEqual(len(self.calls()), 2)

    def test_stdin_only_and_identity_check(self):
        helpers.set_behavior(self.fake, sequence=[reply(), reply(job_id="ag-123"), reply(state="done")])
        prompt = '测试 " & $(printf hello) $HOME\n|?*'
        with patch.dict(os.environ, OPENAI_API_KEY="sensitive", GH_TOKEN="sensitive", SSH_ASKPASS="ignore"):
            self.assertEqual(self.call("start", mode="read", prompt=prompt, cwd="/a b"), {"job_id": "ag-123"})
        self.call("status", job="ag-123", _bound_node_id="unique-1")
        calls = self.calls()
        self.assertEqual(len(calls), 3)
        messages = [json.loads(c["stdin"]) for c in calls]
        self.assertEqual(messages[0]["action"], "hello")
        self.assertIsNone(messages[0]["expected_node_id"])
        self.assertEqual(messages[1]["expected_node_id"], "unique-1")
        self.assertEqual(messages[1]["payload"]["prompt"], prompt)
        self.assertEqual(messages[2]["payload"], {"job": "ag-123", "_allowed_modes": ["read"]})
        for c in calls:
            self.assertFalse({"OPENAI_API_KEY", "GH_TOKEN", "SSH_ASKPASS"} & set(c["env_keys"]))
            self.assertIn("-oStrictHostKeyChecking=yes", c["argv"])
            self.assertIn("-oForwardAgent=no", c["argv"])
            self.assertIn("-oBatchMode=yes", c["argv"])
            self.assertEqual(c["argv"][-2], "mac")
            self.assertNotIn("printf", repr(c["argv"]))
        self.assertNotIn("printf", (self.root / "nodes.json").read_text())

    def test_windows_and_wsl_and_posix_paths(self):
        helpers.set_behavior(self.fake, **reply())
        self.register("win", runtime="windows", python=r"C:\Python313\python.exe",
                      runner=r"C:\Users\Alice Smith\.cli-agent-runner")
        self.register("wsl", runtime="wsl", distro="Ubuntu-24.04", runner="/opt/Runner")
        self.register("posix", runner="/opt/with space", python="/opt/venv/bin/python3.11")
        for name in ("win", "wsl", "posix"):
            self.call("hello", node=name)
        win, wsl, posix = (c["argv"][-1] for c in self.calls())
        self.assertIn(r'"C:\Users\Alice Smith\.cli-agent-runner\agent_remote.py"', win)
        self.assertTrue(wsl.startswith("wsl.exe --distribution Ubuntu-24.04 --cd ~ --exec python3 "))
        self.assertIn("'/opt/with space/agent_remote.py'", posix)

    def test_denied_operations_never_start_ssh(self):
        for action, args in [("start", {}), ("start", {"mode": "full"}), ("manage", {}),
                             ("shell", {}), ("cancel", {"_bound_node_id": "unknown"})]:
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call(action, **args)
        agent_nodes.manage(self.root, action="disable", node="mac")
        with self.assertRaisesRegex(ValueError, "停用"):
            self.call("hello")
        self.assertFalse((self.fake.parent / "calls.jsonl").exists())

    def test_allow_manage_and_explicit_authorization(self):
        self.register("other", modes=["read", "write"], allow_manage=True)
        helpers.set_behavior(self.fake, **reply())
        self.call("manage", node="other", cli="codex")
        self.call("start", node="other", mode="write")
        self.assertEqual([json.loads(c["stdin"])["action"] for c in self.calls()], ["hello", "manage", "start"])

    def test_replaced_node_rejects_bound_handles(self):
        helpers.set_behavior(self.fake, sequence=[reply(), reply("changed"), reply("changed")])
        self.call("hello")
        with self.assertRaisesRegex(ValueError, "身份"):
            self.call("hello")
        self.assertEqual(agent_nodes.get(self.root, "mac")["node_id"], "unique-1")
        agent_nodes.manage(self.root, action="remove", node="mac")
        self.register()
        self.call("hello")
        with self.assertRaisesRegex(ValueError, "绑定"):
            self.call("cancel", _bound_node_id="unique-1")
        self.assertEqual(len(self.calls()), 3)

    def test_no_automatic_retry_when_receipt_lost(self):
        helpers.set_behavior(self.fake, sequence=[reply(), {"exit_code": 255, "stderr": "secret-text"}, reply()])
        with self.assertRaisesRegex(ValueError, "受理状态未知") as raised:
            self.call("start", mode="read", request_id="r-1")
        self.assertNotIn("secret-text", str(raised.exception))
        self.assertEqual(len(self.calls()), 2)

    def test_diagnostics_and_remote_rejection(self):
        helpers.set_behavior(self.fake, **reply())
        self.call("hello")
        for bad, reason in [
            ({"exit_code": 255, "stderr": "Host key verification failed"}, "密钥"),
            ({"exit_code": 255, "stderr": "Permission denied"}, "身份验证"),
            ({"stdout": "not json"}, "JSON"),
            ({"stdout": '{"version":2}'}, "协议"),
            ({"stdout": '{"version":1,"ok":false,"node_id":"unique-1","error":"拒绝"}'}, "拒绝"),
        ]:
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, reason):
                helpers.set_behavior(self.fake, **bad)
                self.call("status")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("ignored", 1)), \
                self.assertRaisesRegex(ValueError, "超时"):
            self.call("status")

    def test_preflight_cannot_allow_locally_forbidden_modes(self):
        helpers.set_behavior(self.fake, **reply(preflight={"mode": "full", "ready": True}, max_jobs=2))
        info = agent_nodes.manage(self.root, action="check", node="mac", cli="codex", mode="full")
        self.assertFalse(info["health"]["preflight"]["ready"])
        self.assertEqual(info["health"]["max_jobs"], 2)

    def test_real_local_json_worker_via_simulated_ssh(self):
        import sys
        # 用隔离的临时 HOME 执行仓库的真实 JSON 入口，不连接任何主机，不派发 CLI。
        remote = self.root.parent / "remote"
        remote.mkdir()
        (remote / "remote-policy.json").write_text(json.dumps({"clis": ["codex"]}))
        self.fake.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            f"os.environ['HOME'] = {str(self.root.parent)!r}\n"
            f"os.environ['CLI_AGENT_RUNNER_DATA_DIR'] = {str(remote)!r}\n"
            f"os.environ['CODEX_BIN'] = {str(remote / 'missing-codex')!r}\n"
            f"script = {str(helpers.REPO_ROOT / 'agent_remote.py')!r}\n"
            "os.execv(sys.executable, [sys.executable, '-E', '-X', 'utf8', '-u', script])\n"
        )
        result = self.call("models", cli="codex", refresh=False)
        self.assertEqual(result["models"][0]["cli"], "codex")
        pin = agent_nodes.get(self.root, "mac")["node_id"]
        self.assertEqual(pin, (remote / "node-id").read_text())
        (remote / "node-id").write_text("a" * 32)
        with self.assertRaisesRegex(ValueError, "身份"):
            self.call("lookup", request_id="first", _bound_node_id=pin)
        self.assertFalse((remote / "dispatch").exists())
        self.assertEqual(agent_nodes.get(self.root, "mac")["node_id"], pin)

    def test_refresh_updates_health_without_reusing_preflight(self):
        helpers.set_behavior(self.fake, sequence=[reply(running=0, preflight={"mode": "read", "ready": True}),
                                                 reply(running=1)])
        first = agent_nodes.manage(self.root, action="check", node="mac", cli="codex", mode="read")
        self.assertTrue(first["health"]["preflight"]["ready"])
        self.call("refresh")
        second = agent_nodes.get(self.root, "mac")
        self.assertEqual(second["health"]["running"], 1)
        self.assertNotIn("preflight", second["health"])

    def test_wsl_rejects_shell_metacharacters_before_starting_ssh(self):
        for char in ("&", "|", "^", "<", ">", "%", "!", '"', "'", "$", "(", ")", ";", "\n", "\r", "\t"):
            for key in ("python", "runner", "distro"):
                fields = {"distro": "Ubuntu", key: "Bad" + char + "data" if key == "distro"
                          else "/opt/path" + char + "data/" + ("python3" if key == "python" else "agent_remote.py")}
                with self.subTest(char=char, key=key), self.assertRaises(ValueError):
                    self.register("wsl", runtime="wsl", **fields)
        self.assertFalse((self.fake.parent / "calls.jsonl").exists())
