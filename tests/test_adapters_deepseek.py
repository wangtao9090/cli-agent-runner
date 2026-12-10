"""用离线事件和假二进制验证 DeepSeek Harness 的权限档和续聊。"""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from agent_adapters import deepseek
from agent_job_io import child_env
from agent_types import AdapterError, Request
from helpers import make_fake_cli, read_calls, set_behavior


class DeepSeekAdapterTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.cwd = self.root / "仓库目录"
        self.job = self.root / "job"
        self.cwd.mkdir()
        self.job.mkdir()
        self.fake = make_fake_cli(self.root / "bin", "dsh")
        data = self.root / "runner"
        self.home = data / "profiles" / "deepseek"
        self.profile = self.home / "profiles" / "headless"
        self.req = Request("deepseek", "读取样本\n然后总结", self.cwd, "read")
        environment = patch.dict(os.environ, {
            "CLI_AGENT_RUNNER_DATA_DIR": str(data), "DSH_BIN": str(self.fake),
            "DEEPSEEK_API_KEY": "offline-credential-fixture", "DSH_HOME": str(self.root / "external"),
            "DEEPSEEK_BASE_URL": "https://example.invalid",
            "PATH": os.environ.get("PATH", "") + os.pathsep + "project-bin",
        })
        environment.start()
        self.addCleanup(environment.stop)
        self.session = {"type": "session", "sessionId": "session-native-01", "cwd": str(self.cwd)}
        self.final = {"type": "final", "sessionId": "session-native-01",
                      "reason": {"kind": "completed"}, "text": "最后结果\u2028第二行"}

    def launch(self, **changes):
        return deepseek.build_launch(replace(self.req, **changes), self.job)

    def parse(self, *events: dict | str, code: int = 0):
        (self.job / "events.jsonl").write_text(
            "\n".join(event if isinstance(event, str) else json.dumps(event, ensure_ascii=False) for event in events) + "\n",
            encoding="utf-8",
        )
        return deepseek.parse_result(self.job, code)

    def test_offline_dispatch_and_native_session_resume_reuse_managed_profile(self):
        set_behavior(self.fake, events=[self.session, {"type": "text", "text": "中途输出"}, self.final])
        overlay = self.home / "runner-read-only.json"
        for session in (None, "session-native-01"):
            with self.subTest(session=session):
                launch = self.launch(session=session)
                env = child_env(launch)
                self.assertEqual(env["DEEPSEEK_API_KEY"], "offline-credential-fixture")
                self.assertNotIn("DEEPSEEK_API_KEY", launch.env_overrides)
                self.assertNotIn("DEEPSEEK_BASE_URL", env)
                self.assertNotIn("project-bin", env["PATH"].split(os.pathsep))
                self.assertEqual(env["DSH_HOME"], str(self.home))
                self.assertEqual(env["DSH_AGENTS_HOME"], str(self.home / "agents"))
                self.assertEqual(env["DSH_TELEMETRY_DISABLED"], "1")
                stdout = self.job / "events.jsonl"
                with stdout.open("wb") as events:
                    process = subprocess.run(
                        launch.argv, input=launch.stdin, cwd=self.cwd, env=env,
                        stdout=events, stderr=subprocess.PIPE, timeout=10, check=False,
                    )
                self.assertEqual(process.returncode, 0, process.stderr)
                call = read_calls(self.fake)[-1]
                self.assertEqual(call["argv"], [
                    str(self.fake), "--profile", "headless", "--patch", str(overlay), "--json",
                    "--permission-mode", "read-only", "--approval-policy", "never",
                    *(("--session-id", session) if session else ()), "-",
                ])
                self.assertEqual(call["stdin"], self.req.prompt)
                self.assertEqual(call["cwd"], str(self.cwd))
                result = deepseek.parse_result(self.job, process.returncode)
                self.assertEqual(result.answer, self.final["text"])
                self.assertEqual(result.session_id, self.session["sessionId"])
                self.assertIsNone(result.error)

        manifest = json.loads((self.profile / "package.json").read_text())
        self.assertEqual(manifest["dsh"]["profile"]["bundles"], ["@deepseek-ai/dsh-base", "@deepseek-ai/dsh-headless"])
        rows = {row["id"]: row for row in json.loads(overlay.read_text())}
        for name in ("mcp-resources", "plugin-manager", "hmr", "agent-instructions", "skill-filesystem",
                     "session-log-deepseek", "session-telemetry-otel", "tool-bash", "tool-pwsh",
                     "tool-workflow", "tool-subagent", "tool-web", "tool-todo"):
            self.assertTrue(rows[name]["disabled"], name)
        self.assertEqual(rows["tool-fs"]["config"], {
            "readImage": False, "write": False, "edit": False, "applyPatch": False,
        })

    def test_refuses_unsupported_modes_overrides_and_implicit_credentials(self):
        with self.assertRaisesRegex(AdapterError, "模式"):
            self.launch(mode="invalid")
        for option in ({"model": "deepseek-flash"}, {"effort": "high"}):
            with self.subTest(option=option), self.assertRaisesRegex(AdapterError, "不能在派发时指定"):
                self.launch(**option)
        with patch.dict(os.environ, {"DEEPSEEK_API_KEY": " "}), self.assertRaisesRegex(AdapterError, "DEEPSEEK_API_KEY"):
            self.launch()
        self.assertFalse(self.home.exists())

    def test_write_enables_native_file_edits_in_a_separate_profile(self):
        read = self.launch()
        write = self.launch(mode="write")
        resumed = self.launch(mode="write", session="session-native-01")
        self.assertEqual(read.env_overrides["DSH_PERMISSION_MODE"], "read-only")
        self.assertEqual(write.env_overrides["DSH_PERMISSION_MODE"], "workspace-write")
        self.assertEqual(write.env_overrides["DSH_HOME"], str(self.home.with_name("deepseek-write")))
        self.assertEqual(resumed.env_overrides, write.env_overrides)
        self.assertEqual(resumed.argv, [*write.argv[:-1], "--session-id", "session-native-01", "-"])
        for spec, permission, enabled in ((read, "read-only", False), (write, "workspace-write", True)):
            with self.subTest(permission=permission):
                self.assertEqual(spec.argv[spec.argv.index("--permission-mode") + 1], permission)
                overlay = Path(spec.argv[spec.argv.index("--patch") + 1])
                rows = {row["id"]: row for row in json.loads(overlay.read_text())}
                self.assertEqual(rows["tool-fs"]["config"], dict(readImage=False, write=enabled, edit=enabled, applyPatch=enabled))
                self.assertTrue(rows["tool-bash"]["disabled"])
                self.assertTrue(rows["mcp-resources"]["disabled"])

    def test_full_restores_native_file_shell_and_web_tools_only_in_its_profile(self):
        read = self.launch()
        write = self.launch(mode="write")
        full = self.launch(mode="full")
        resumed = self.launch(mode="full", session="session-native-01")
        self.assertEqual(full.env_overrides["DSH_HOME"], str(self.home.with_name("deepseek-full")))
        self.assertEqual(full.env_overrides["DSH_PERMISSION_MODE"], "danger-full-access")
        self.assertEqual(full.env_overrides["DSH_TELEMETRY_DISABLED"], "1")
        self.assertEqual(full.argv[-5:], ["--permission-mode", "danger-full-access", "--approval-policy", "never", "-"])
        self.assertEqual(resumed.argv, [*full.argv[:-1], "--session-id", "session-native-01", "-"])
        self.assertEqual(full.env_overrides, resumed.env_overrides)

        def rows(spec):
            overlay = Path(spec.argv[spec.argv.index("--patch") + 1])
            return {row["id"]: row for row in json.loads(overlay.read_text())}

        native = rows(full)
        self.assertEqual(native["tool-fs"]["config"], dict(readImage=True, write=True, edit=True, applyPatch=True))
        for tool in ("tool-bash", "tool-pwsh", "tool-web", "web-search-deepseek", "web-deepseek-api", "web-fetch-http"):
            self.assertTrue(rows(read)[tool]["disabled"])
            self.assertTrue(rows(write)[tool]["disabled"])
            self.assertNotIn(tool, native)
        for layer in ("session-log-deepseek", "session-telemetry-otel", "plugin-manager", "mcp-resources"):
            self.assertTrue(native[layer]["disabled"])

    def test_refuses_project_and_profile_overrides(self):
        self.launch()
        for path in (self.cwd / ".env", self.home / ".env", self.home / "cordis.patch.yml",
                     self.home / "node_modules", self.profile / "node_modules", self.profile / "cordis.yml"):
            with self.subTest(path=path):
                path.symlink_to(self.root / "missing")
                try:
                    with self.assertRaises(AdapterError):
                        self.launch()
                finally:
                    path.unlink()
        files = (self.profile / "package.json", self.profile / "cordis.patch.yml", self.home / "runner-read-only.json")
        for path in files:
            with self.subTest(path=path):
                original = path.read_bytes()
                path.write_text("modified\n")
                try:
                    with self.assertRaisesRegex(AdapterError, "专用配置不符合"):
                        self.launch()
                finally:
                    path.write_bytes(original)

    def test_native_profile_root_must_be_a_private_regular_file(self):
        self.launch()
        root_config = self.profile / "cordis.yml"
        root_config.write_text("[]\n")
        self.launch()
        external = self.root / "external-config"
        root_config.rename(external)
        root_config.hardlink_to(external)
        with self.assertRaisesRegex(AdapterError, "无其他链接的普通文件"):
            self.launch()
        root_config.unlink()
        os.mkfifo(root_config)
        with self.assertRaisesRegex(AdapterError, "无其他链接的普通文件"):
            self.launch()
        self.assertEqual(external.read_text(), "[]\n")

    def test_rejects_incomplete_ambiguous_and_failed_output(self):
        invalid = (
            [self.final],
            [self.session, {"type": "text", "text": "仅有阶段输出"}],
            [self.session, "stderr mixed into stdout", self.final],
            [self.session, self.session, self.final],
            [self.session, self.final, self.final],
            [self.session, {"type": "error", "message": "failed"}, self.final],
            [self.session, {**self.final, "sessionId": "another-session"}],
            [self.session, {**self.final, "reason": None}],
            [self.session, {**self.final, "reason": {"kind": "aborted"}}],
            [self.session, {**self.final, "text": "  "}],
        )
        for events in invalid:
            with self.subTest(events=events):
                result = self.parse(*events)
                self.assertIsNotNone(result.error)
                self.assertIsNone(result.answer)
                self.assertIsNone(result.session_id)
        result = self.parse(self.session, self.final, code=1)
        self.assertIn("退出码 1", result.error)
        self.assertIsNone(result.answer)
        result = self.parse({"type": "error", "message": "session does not exist"}, code=1)
        self.assertIn("session does not exist", result.error)
        self.assertIsNone(result.session_id)


if __name__ == "__main__":
    unittest.main()
