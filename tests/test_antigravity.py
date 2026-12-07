"""Antigravity（agy）接替 Gemini 的测试：全部用假命令，不调用真实 agy。"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

import helpers
import server


class AntigravityBase(unittest.TestCase):
    def setUp(self):
        self._old = os.environ.get("AGY_BIN")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.fake = helpers.make_fake_cli(self.tmp / "bin", "agy")
        os.environ["AGY_BIN"] = str(self.fake)

    def tearDown(self):
        if self._old is None:
            os.environ.pop("AGY_BIN", None)
        else:
            os.environ["AGY_BIN"] = self._old

    def call_tool(self, name, arguments):
        parts = asyncio.run(server.call_tool(name, arguments))
        return "\n".join(p.text for p in parts)


class ModelsTests(AntigravityBase):
    def test_parse_agy_models(self):
        self.assertEqual(
            server.parse_agy_models("a-1\tAlpha One\n\nbad line\nb-2\tBeta Two\n"),
            [("a-1", "Alpha One"), ("b-2", "Beta Two")],
        )

    def test_list_agy_models_uses_cli_output(self):
        helpers.set_behavior(self.fake, stdout="m1\tModel One\n")
        self.assertEqual(
            server.list_agy_models(),
            {"ok": True, "models": [("m1", "Model One")], "error": ""},
        )
        self.assertEqual(helpers.read_calls(self.fake)[0]["argv"][1:], ["models"])

    def test_list_agy_models_missing_binary(self):
        os.environ["AGY_BIN"] = str(self.tmp / "不存在" / "agy")
        result = server.list_agy_models()
        self.assertIs(result["ok"], False)
        self.assertIn("找不到 agy", result["error"])

    def test_known_models_listed_in_description(self):
        ids = [m for m, _ in server.KNOWN_AGY_MODELS]
        self.assertIn("gemini-pro-orchestrator", ids)
        self.assertIn("claude-opus-5-5-high", ids)
        tools = {t.name: t for t in asyncio.run(server.list_tools())}
        desc = tools["antigravity_research"].inputSchema["properties"]["model"]["description"]
        self.assertIn("gemini-pro-orchestrator", desc)
        self.assertIn("claude-opus-5-5-high", desc)
        self.assertIn("antigravity_models", desc)

    def test_models_tool_output(self):
        helpers.set_behavior(self.fake, stdout="m1\tModel One\nm2\tModel Two\n")
        text = self.call_tool("antigravity_models", {})
        self.assertIn("m1 — Model One", text)
        self.assertIn("m2 — Model Two", text)


class RunAgyTests(AntigravityBase):
    def test_run_agy_argv_and_cwd(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"ok"}')
        server.run_agy("你好", "m1")
        call = helpers.read_calls(self.fake)[0]
        self.assertEqual(
            call["argv"][1:],
            ["--mode", "plan", "--output-format", "json", "--model", "m1", "-p", "你好"],
        )
        self.assertNotEqual(Path(call["cwd"]).resolve(), Path.cwd().resolve())
        self.assertFalse(Path(call["cwd"]).exists())
        self.assertEqual(call["stdin"], "")

    def test_run_agy_without_model_omits_flag(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"ok"}')
        server.run_agy("你好")
        self.assertNotIn("--model", helpers.read_calls(self.fake)[0]["argv"])

    def test_run_agy_parses_json_response(self):
        helpers.set_behavior(
            self.fake,
            stdout='{"status":"SUCCESS","response":"答案\\n","usage":{"total_tokens":5}}',
        )
        self.assertEqual(
            server.run_agy("q"),
            {"ok": True, "text": "答案", "error": "", "usage": {"total_tokens": 5}},
        )

    def test_run_agy_empty_response_is_failure(self):
        helpers.set_behavior(
            self.fake,
            stdout='{"status":"SUCCESS","response":"","denied_actions":'
                   '[{"action":"command","display_name":"Bash"}]}',
        )
        result = server.run_agy("q")
        self.assertIs(result["ok"], False)
        self.assertIn("没有产出", result["error"])
        self.assertIn("Bash", result["error"])

    def test_run_agy_denied_action_with_partial_text_is_failure(self):
        helpers.set_behavior(
            self.fake,
            stdout='{"status":"SUCCESS","response":"我将先检查目录。","denied_actions":'
                   '[{"action":"command","display_name":"Bash"}]}',
        )
        result = server.run_agy("q")
        self.assertIs(result["ok"], False)
        for want in ("不完整", "Bash", "我将先检查目录"):
            self.assertIn(want, result["error"])

    def test_run_agy_read_files_none_adds_nothing(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"ok"}')
        server.run_agy("q")
        argv = helpers.read_calls(self.fake)[0]["argv"]
        self.assertNotIn("--settings", argv)
        self.assertNotIn("--add-dir", argv)

    def test_run_agy_nonzero_exit_is_failure(self):
        helpers.set_behavior(self.fake, exit_code=3, stderr="boom")
        result = server.run_agy("q")
        self.assertIs(result["ok"], False)
        self.assertIn("boom", result["error"])

    def test_run_agy_plain_text_stdout_fallback(self):
        helpers.set_behavior(self.fake, stdout="纯文本")
        result = server.run_agy("q")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["text"], "纯文本")

    def test_run_agy_missing_binary(self):
        os.environ["AGY_BIN"] = str(self.tmp / "不存在" / "agy")
        result = server.run_agy("q")
        self.assertIs(result["ok"], False)
        self.assertIn("找不到 agy", result["error"])


class ToolTests(AntigravityBase):
    def test_tool_names_renamed(self):
        tools = asyncio.run(server.list_tools())
        names = [t.name for t in tools]
        for want in ("antigravity_research", "antigravity_analyze_file",
                     "antigravity_write_doc", "antigravity_models"):
            self.assertIn(want, names)
        self.assertFalse([n for n in names if n.startswith("gemini")])
        for t in tools:
            if t.name.startswith("antigravity_") and t.name != "antigravity_models":
                self.assertNotIn("enum", t.inputSchema["properties"]["model"])
        self.assertEqual(helpers.read_calls(self.fake), [])

    def test_analyze_file_rejects_relative_and_missing_path(self):
        text = self.call_tool("antigravity_analyze_file", {"file_path": "rel.txt", "question": "q"})
        self.assertIn("绝对路径", text)
        missing = str(self.tmp / "nope.txt")
        text = self.call_tool("antigravity_analyze_file", {"file_path": missing, "question": "q"})
        self.assertIn("文件不存在", text)
        self.assertEqual(helpers.read_calls(self.fake), [])

    def test_analyze_file_grants_read_permission(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"内容"}')
        target = self.tmp / "data.txt"
        target.write_text("hi", encoding="utf-8")
        resolved = str(target.resolve())
        self.call_tool("antigravity_analyze_file", {
            "file_path": str(target), "question": "写了什么", "output_dir": str(self.tmp / "out")})
        argv = helpers.read_calls(self.fake)[0]["argv"]
        rules = json.loads(argv[argv.index("--settings") + 1])["permissions"]["allow"]
        self.assertIn(f"read_file({resolved})", rules)
        self.assertEqual(argv[-2], "-p")
        self.assertTrue(argv[-1].startswith(f"@{resolved}"))

    def test_analyze_file_path_with_parens_uses_add_dir(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"内容"}')
        folder = self.tmp / "a(b)"
        folder.mkdir()
        target = folder / "data.txt"
        target.write_text("hi", encoding="utf-8")
        self.call_tool("antigravity_analyze_file", {
            "file_path": str(target), "question": "q", "output_dir": str(self.tmp / "out")})
        argv = helpers.read_calls(self.fake)[0]["argv"]
        self.assertNotIn("--settings", argv)
        i = argv.index("--add-dir")
        self.assertEqual(argv[i + 1], str(folder.resolve()))

    def test_research_writes_file_and_returns_summary(self):
        reply = "TL;DR 结论：选 A\n第二行\n第三行"
        helpers.set_behavior(
            self.fake,
            stdout=json.dumps({"status": "SUCCESS", "response": reply}, ensure_ascii=False),
        )
        out_dir = self.tmp / "out"
        text = self.call_tool(
            "antigravity_research", {"prompt": "调研一下", "output_dir": str(out_dir)}
        )
        files = list(out_dir.glob("*.md"))
        self.assertEqual(len(files), 1)
        self.assertIn(str(files[0]), text)
        self.assertIn(reply, files[0].read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
