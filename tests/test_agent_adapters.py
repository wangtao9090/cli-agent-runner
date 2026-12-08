"""统一派发适配器的参数、结果协议及假 CLI 测试。"""
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from helpers import make_fake_cli, read_calls, set_behavior
from agent_adapters import get_adapter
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

    def test_failure_and_missing_usage(self):
        result = self.run_fake(
            events=[{"type": "turn.failed", "error": {"message": "protocol error"}}],
            last_message="partial answer",
        )
        self.assertEqual(result.error, "protocol error")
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
