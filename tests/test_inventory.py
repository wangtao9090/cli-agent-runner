"""隔离地验证本机和远端 CLI 清单，只运行临时目录下的假命令。"""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import helpers
import agent_probes as probes
import agent_remote
import cli_env


@unittest.skipIf(os.name == "nt", "假 CLI 使用 POSIX 解释器脚本")
class InventoryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "state"
        self.root.mkdir()
        self.bin = self.home / "test-bin"
        # 即使开发机安装了真实 CLI，也不能命中其二进制或账号。
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home), "PATH": str(self.bin),
                                                    "CLI_AGENT_RUNNER_DATA_DIR": str(self.root),
                                                    "CLI_AGENT_RUNNER_USAGE_PROBES": "0"}, clear=True))
        self.enterContext(patch.object(cli_env, "EXTRA_PATH_DIRS", ()))
        self.cfg = {"clis": ["codex", "claude"], "modes": ["read"], "roots": [str(self.home)]}

    def fake(self, cli, *, version="1.2.3", auth="Logged in using ChatGPT", auth_exit=0, **params):
        name, override = probes._EXECUTABLES.get(cli, (cli, cli.upper() + "_BIN"))
        binary = helpers.make_fake_cli(self.home / "替身" / cli, name)
        helpers.set_behavior(binary, routes=[
            {"prefix": ["--version"], "stdout": version, **params},
            {"prefix": ["login", "status"], "stderr": auth, "exit_code": auth_exit},
            {"prefix": ["auth", "status", "--json"], "stdout": auth, "exit_code": auth_exit}
        ], exit_code=92)
        os.environ[override] = str(binary)
        return binary

    def test_inventory_reports_only_whitelisted_fields_and_skips_missing_clis(self):
        binary = self.fake("codex", version="codex-cli 0.174.0\nprivate@example.invalid",
                           auth="Logged in using an API key - private-key")
        rows = probes.inventory(["codex", "claude", "codex", "unregistered"])
        self.assertEqual(rows, {
            "codex": dict(installed=True, runnable=True, auth="logged_in", version="0.174.0", supported=True),
            "claude": dict(installed=False, runnable=False, auth="unknown", version=None, supported=None),
        })
        self.assertEqual([r["argv"][1:] for r in helpers.read_calls(binary)], [["--version"], ["login", "status"]])
        self.assertFalse(any(c["stdin"] for c in helpers.read_calls(binary)))
        with patch("agent_probes.subprocess.Popen") as spawn:
            self.assertFalse(probes.inventory(["copilot"])["copilot"]["installed"])
            spawn.assert_not_called()

    def test_unrecognized_output_or_login_failure_never_becomes_a_logged_in_account(self):
        for auth, code, status in [("Not logged in", 1, "unavailable"),
                                   ("temporary connection failure", 2, "unknown"),
                                   ("invalid output including private-token", 0, "unknown")]:
            with self.subTest(auth=auth):
                self.fake("codex", version="1.2.3-private-token", auth=auth, auth_exit=code)
                row = probes.inventory(["codex"])["codex"]
                self.assertEqual(row["auth"], status)
                self.assertIsNone(row["version"])
                self.assertIsNone(row["supported"])
                self.assertNotIn("private", json.dumps(row))
        fake = self.fake("codex", exit_code=1, stderr="problem private@example.invalid")
        row = probes.inventory(["codex"])["codex"]
        self.assertTrue(row["installed"])
        self.assertFalse(row["runnable"])
        self.assertIsNone(row["version"])
        self.assertEqual(row["auth"], "unknown")
        self.assertEqual(helpers.read_calls(fake)[-1]["argv"][1:], ["--version"])

    def test_adapter_names_minimum_and_pinned_versions_no_login_guessing(self):
        for cli, version, supported in [("kiro", "3.8.9", False), ("opencode", "2.2.6", True),
                                        ("deepseek", "0.2.3-alpha.4", True), ("deepseek", "0.2.3-alpha.5", False),
                                        ("trae", "2.1", True), ("antigravity", "1.1.1", True)]:
            with self.subTest(cli=cli, version=version):
                fake = self.fake(cli, version=version)
                row = probes.inventory([cli])[cli]
                self.assertEqual(row["version"], version)
                self.assertTrue(row["runnable"])
                self.assertEqual(row["supported"], supported)
                self.assertEqual(row["auth"], "unknown")
                self.assertTrue(all(c["argv"][1:] == ["--version"] for c in helpers.read_calls(fake)))

    def test_claude_login_accepts_only_explicit_boolean_and_omits_identity(self):
        request = {"cli": "claude", "cwd": str(self.home)}
        for value, code, expected, ready in [(True, 0, "logged_in", True), (False, 1, "unavailable", False),
                                             (True, 2, "unknown", None), ("true", 0, "unknown", None),
                                             (1, 0, "unknown", None), (None, 0, "unknown", None)]:
            with self.subTest(value=value, code=code), patch("agent_remote.io._git_toplevel", return_value=None):
                text = json.dumps({"loggedIn": value, "email": "private@example.invalid", "orgId": "hidden-org"})
                binary = self.fake("claude", auth=text, auth_exit=code)
                info = agent_remote.hello(self.root, self.cfg, request)["preflight"]
                self.assertEqual(info["auth"], expected)
                self.assertIs(info["ready"], ready)
                self.assertNotIn("private@example.invalid", json.dumps(info))
                self.assertNotIn("hidden-org", json.dumps(info))
                self.assertEqual(helpers.read_calls(binary)[-1]["argv"][1:], ["auth", "status", "--json"])
        self.fake("claude", auth='{"loggedIn":true} trailing')
        self.assertEqual(probes.inventory(["claude"])["claude"]["auth"], "unknown")

    def test_missing_or_relative_override_and_untrusted_search_directory_cannot_start(self):
        binary = helpers.make_fake_cli(self.bin, "codex")
        with patch("agent_probes.subprocess.Popen") as spawn:
            for value in ("./codex", "bin/codex", str(self.home / "missing")):
                os.environ["CODEX_BIN"] = value
                self.assertFalse(probes.inventory(["codex"])["codex"]["installed"])
            del os.environ["CODEX_BIN"]
            os.environ["PATH"] = ".:relative::"
            self.assertEqual(cli_env.normalized_path(), "")
            self.assertFalse(probes.inventory(["codex"])["codex"]["installed"])
            spawn.assert_not_called()
        self.assertFalse(helpers.read_calls(binary))

    def test_ssh_noninteractive_path_reaches_version_and_login_without_user_shell(self):
        # SSH 的初始 PATH 既无 CLI 也无解释器，二者只在受信安装目录中。
        binary = self.fake("codex", version="codex-cli 1.2.3")
        del os.environ["CODEX_BIN"]
        (binary.parent / "test-python").symlink_to(sys.executable)
        body = binary.read_text().split("\n", 1)[1]
        binary.write_text("#!/usr/bin/env test-python\n" + body)
        (self.root / "remote-policy.json").write_text(json.dumps({"clis": ["codex"]}))
        command = [sys.executable, "-E", "-X", "utf8", "-c",
                   f"import cli_env; cli_env.EXTRA_PATH_DIRS=({str(binary.parent)!r},); "
                   "import agent_remote; agent_remote.main()"]
        request = {"version": 1, "action": "hello", "payload": {}}
        result = subprocess.run(command, cwd=helpers.REPO_ROOT, input=json.dumps(request).encode(),
                                capture_output=True, timeout=10, check=True)
        hello = json.loads(result.stdout)["result"]
        self.assertEqual(hello["clis"], ["codex"])
        self.assertEqual(hello["inventory"]["codex"]["auth"], "logged_in")
        self.assertEqual(hello["inventory"]["codex"]["version"], "1.2.3")
        self.assertEqual([c["argv"][1:] for c in helpers.read_calls(binary)], [["--version"], ["login", "status"]])

    def test_stop_and_timeout_are_unknown_and_do_not_block_other_clis(self):
        slow = self.fake("codex", sleep=20)
        fast = self.fake("claude", auth='{"loggedIn":true}')
        # 新建可执行文件首次启动耗时不稳定。先预热对照项，计时阶段仍实际并发运行两条命令。
        subprocess.run([str(fast), "--version"], input=b"", capture_output=True, check=True, timeout=10)
        stop = threading.Event()
        stop.set()
        self.assertIsNone(probes.inventory(["codex"], stop)["codex"]["runnable"])
        self.assertFalse(helpers.read_calls(slow))
        stop.clear()
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(probes.inventory, ["codex"], stop)
            deadline = time.monotonic() + 2
            while not (slow.parent / "calls.jsonl").exists() and time.monotonic() < deadline:
                time.sleep(.01)
            stop.set()
            self.assertIsNone(pending.result(timeout=1)["codex"]["runnable"])
        self.assertTrue(helpers.read_calls(slow))
        with patch.object(probes, "_INVENTORY_TIMEOUT", 1.5):
            start = time.monotonic()
            rows = probes.inventory(["codex", "claude"])
            self.assertLess(time.monotonic() - start, 3)
        self.assertIsNone(rows["codex"]["runnable"])
        self.assertTrue(rows["claude"]["runnable"])
        self.assertEqual(rows["claude"]["auth"], "logged_in")

    def test_remote_preflight_probes_only_requested_and_allowed_cli(self):
        codex, claude, hidden = self.fake("codex"), self.fake("claude"), self.fake("qwen")
        with patch("agent_remote.io._git_toplevel", return_value=None):
            response = agent_remote.hello(self.root, self.cfg, {"cli": "codex", "cwd": str(self.home)})
        self.assertEqual(response["clis"], ["codex", "claude"])
        self.assertNotIn("inventory", response)
        self.assertTrue(response["preflight"]["ready"])
        for denied in ({"cli": "qwen"}, {"cli": "claude", "mode": "full"},
                       {"cli": "claude", "cwd": str(self.home.parent)}):
            self.assertFalse(agent_remote.hello(self.root, self.cfg, denied)["preflight"]["ready"])
        self.assertEqual(len(helpers.read_calls(codex)), 2)
        self.assertFalse(helpers.read_calls(claude))
        self.assertFalse(helpers.read_calls(hidden))
        (self.root / "remote-policy.json").write_text(json.dumps(self.cfg))
        with patch("agent_usage.refresh_due") as refresh:
            health = agent_remote.handle(self.root, "refresh", {})
        refresh.assert_called_once_with(self.root, enabled_clis=self.cfg["clis"])
        self.assertEqual(set(health["inventory"]), set(self.cfg["clis"]))
        self.assertEqual(health["inventory"]["claude"]["auth"], "unknown")
        self.assertFalse(helpers.read_calls(hidden))

    def test_directory_mode_limits_discovery_and_never_checks_login(self):
        fake = helpers.make_fake_cli(self.bin, "codex")
        helpers.set_behavior(fake, stdout="1.2.3")
        other = self.fake("claude")
        with patch.object(cli_env, "_directory", cli_env.DirectoryPolicy(self.root, ("codex",))):
            self.assertEqual(list(probes.inventory()), ["codex"])
            with self.assertRaises(ValueError):
                agent_remote.handle(self.root, "hello", {})
        self.assertEqual([c["argv"][1:] for c in helpers.read_calls(fake)], [["--version"]])
        self.assertFalse(helpers.read_calls(other))
