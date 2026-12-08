"""Antigravity（agy）接替 Gemini 的测试：全部用假命令，不调用真实 agy。"""
import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import helpers
import server

# 下面几段文字照抄修复清单 F7（Ruling 20），用来核对 server 里的常量一字不差
NOTE = ("【调用方说明】这是一次无人值守的只读调用：不能运行命令（包括 Bash），不能新建或修改任何文件。"
        "可以读取提示词里用 @ 引用的文件。请直接用文字给出完整答复；如果缺少必要的信息，就在答复里说明缺什么。")
TASK = "\n\n【任务】\n"
PREAMBLE = NOTE + TASK  # 普通调用时提示词的开头
DOC_LINE = "请只输出文档正文（Markdown），不要尝试保存文件，保存由调用方完成。"


def retry_line(names: str) -> str:
    return f"上一次尝试因为调用了不允许的工具（{names}）而中断。这一次不要调用任何工具，直接用文字回答。"


def payload(**fields) -> str:
    return json.dumps(fields, ensure_ascii=False)


DENIED_BASH = payload(status="SUCCESS", response="",
                      denied_actions=[{"action": "command", "display_name": "Bash"}])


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

    def test_models_tool_failure_starts_with_cross(self):
        helpers.set_behavior(self.fake, exit_code=1, stderr="boom")
        text = self.call_tool("antigravity_models", {})
        self.assertTrue(text.startswith("❌ "), text)
        self.assertIn("boom", text)


class RunAgyTests(AntigravityBase):
    def test_run_agy_argv_and_cwd(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"ok"}')
        server.run_agy("你好", "m1")
        call = helpers.read_calls(self.fake)[0]
        self.assertEqual(
            call["argv"][1:],
            ["--mode", "plan", "--output-format", "json", "--model", "m1", "-p", PREAMBLE + "你好"],
        )
        self.assertNotEqual(Path(call["cwd"]).resolve(), Path.cwd().resolve())
        self.assertFalse(Path(call["cwd"]).exists())
        self.assertEqual(call["stdin"], "")

    def test_prompt_starting_with_dash_is_not_an_option(self):
        helpers.set_behavior(self.fake, stdout='{"status":"SUCCESS","response":"ok"}')
        server.run_agy("--help 是什么")
        argv = helpers.read_calls(self.fake)[0]["argv"]
        self.assertEqual(argv[-2], "-p")
        self.assertTrue(argv[-1].startswith("【调用方说明】"))
        self.assertTrue(argv[-1].endswith(TASK + "--help 是什么"))

    def test_denied_then_success_returns_retry_answer(self):
        two_denied = payload(status="SUCCESS", response="我先看看目录。", denied_actions=[
            {"action": "command", "display_name": "Bash"},
            {"action": "write_file", "display_name": "写文件"},
            {"action": "command", "display_name": "Bash"},
        ])
        helpers.set_behavior(self.fake, sequence=[
            {"stdout": two_denied},
            {"stdout": payload(status="SUCCESS", response="重试后的答案", usage={"total_tokens": 7})},
        ])
        result = server.run_agy("问题")
        self.assertEqual(result, {"ok": True, "text": "重试后的答案", "error": "", "usage": {"total_tokens": 7}})
        calls = helpers.read_calls(self.fake)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"][-1], PREAMBLE + "问题")
        self.assertEqual(calls[1]["argv"][-1], NOTE + "\n" + retry_line("Bash、写文件") + TASK + "问题")
        # 重试只改提示词，其余参数不变
        self.assertEqual(calls[0]["argv"][:-1], calls[1]["argv"][:-1])

    def test_denied_twice_reports_retry(self):
        helpers.set_behavior(self.fake, stdout=DENIED_BASH)
        result = server.run_agy("问题")
        self.assertIs(result["ok"], False)
        self.assertTrue(result["error"].startswith("已自动重试一次"), result["error"])
        self.assertIn("Bash", result["error"])
        self.assertEqual(len(helpers.read_calls(self.fake)), 2)

    def test_retry_failing_differently_still_says_retried(self):
        helpers.set_behavior(self.fake, sequence=[
            {"stdout": DENIED_BASH},
            {"stdout": payload(status="ERROR", response="")},
        ])
        result = server.run_agy("问题")
        self.assertIs(result["ok"], False)
        self.assertTrue(result["error"].startswith("已自动重试一次"), result["error"])
        self.assertIn("状态为 ERROR", result["error"])
        self.assertEqual(len(helpers.read_calls(self.fake)), 2)

    def test_timeout_not_retried(self):
        helpers.set_behavior(self.fake, sleep=5)
        result = server.run_agy("问题", timeout=1)
        self.assertEqual(result["error"], "Antigravity 超时（1 秒）")
        self.assertIs(result["ok"], False)
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)

    def test_retry_gets_only_remaining_time(self):
        """timeout 是两次尝试共用的总时限：第一次用掉的时间，重试时要扣掉。"""
        self.assertEqual(server.AGY_MIN_RETRY_SEC, 60)
        helpers.set_behavior(self.fake, sequence=[
            {"stdout": DENIED_BASH, "sleep": 2},
            {"stdout": payload(status="SUCCESS", response="重试后的答案")},
        ])
        with mock.patch.object(server, "AGY_MIN_RETRY_SEC", 1), \
                mock.patch.object(server, "_agy_attempt", wraps=server._agy_attempt) as spy:
            result = server.run_agy("问题", timeout=8)
        self.assertEqual((result["ok"], result["text"]), (True, "重试后的答案"), result)
        timeouts = [c.args[2] for c in spy.call_args_list]
        self.assertEqual(len(timeouts), 2)
        self.assertEqual(timeouts[0], 8)
        self.assertIsInstance(timeouts[1], int)
        self.assertTrue(1 <= timeouts[1] <= 6, timeouts)  # 第一次至少用掉 2 秒

    def test_no_retry_when_too_little_time_left(self):
        helpers.set_behavior(self.fake, sequence=[
            {"stdout": DENIED_BASH, "sleep": 2},
            {"stdout": payload(status="SUCCESS", response="不该走到这里")},
        ])
        with mock.patch.object(server, "AGY_MIN_RETRY_SEC", 30):
            result = server.run_agy("问题", timeout=31)
        self.assertIs(result["ok"], False)
        self.assertTrue(result["error"].startswith("没有自动重试（剩余时间不到 30 秒）：Antigravity 没有产出"),
                        result["error"])
        self.assertIn("Bash", result["error"])
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)

    def test_status_not_success_not_retried(self):
        helpers.set_behavior(self.fake, stdout=payload(status="ERROR", response="半句话"))
        result = server.run_agy("问题")
        self.assertIs(result["ok"], False)
        self.assertIn("状态为 ERROR", result["error"])
        self.assertNotIn("已自动重试", result["error"])
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)

    def test_empty_response_without_denied_not_retried(self):
        helpers.set_behavior(self.fake, stdout=payload(status="SUCCESS", response="  "))
        result = server.run_agy("问题")
        self.assertIs(result["ok"], False)
        self.assertIn("没有产出", result["error"])
        self.assertNotIn("已自动重试", result["error"])
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)

    def test_denied_names_fallbacks(self):
        self.assertEqual(
            server._denied_names([{"action": "command"}, {"display_name": "Bash"},
                                  {"display_name": "Bash"}, "坏数据"]),
            ["command", "Bash"],
        )
        self.assertEqual(server._denied_names([{}, None]), ["未知工具"])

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
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)  # 退出码非 0 不重试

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

    def test_analyze_file_rejects_directory(self):
        folder = self.tmp / "一个目录"
        folder.mkdir()
        text = self.call_tool("antigravity_analyze_file", {"file_path": str(folder), "question": "q"})
        self.assertEqual(text, f"❌ 不是文件：{folder}")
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
        self.assertTrue(argv[-1].startswith(PREAMBLE + f"@{resolved}\n"), argv[-1])

    def test_write_doc_adds_doc_line_and_retry_keeps_it(self):
        helpers.set_behavior(self.fake, sequence=[
            {"stdout": DENIED_BASH},
            {"stdout": payload(status="SUCCESS", response="# 标题\n正文")},
        ])
        out_file = self.tmp / "docs" / "说明.md"
        text = self.call_tool("antigravity_write_doc", {"prompt": "写一份说明", "output_file": str(out_file)})
        self.assertFalse(text.startswith("❌"), text)
        self.assertEqual(out_file.read_text(encoding="utf-8"), "# 标题\n正文")
        calls = helpers.read_calls(self.fake)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["argv"][-1], NOTE + "\n" + DOC_LINE + TASK + "写一份说明")
        self.assertEqual(calls[1]["argv"][-1],
                         NOTE + "\n" + DOC_LINE + "\n" + retry_line("Bash") + TASK + "写一份说明")

    def test_write_doc_failure_after_retry(self):
        helpers.set_behavior(self.fake, stdout=DENIED_BASH)
        out_file = self.tmp / "说明.md"
        text = self.call_tool("antigravity_write_doc", {"prompt": "写一份说明", "output_file": str(out_file)})
        self.assertTrue(text.startswith("❌ 已自动重试一次"), text)
        self.assertFalse(out_file.exists())

    def test_handler_errors_return_cross_text_before_calling_agy(self):
        """路径出错不向外抛异常，返回 ❌ 开头的文字；而且在调用 agy 之前就报出来。"""
        helpers.set_behavior(self.fake, stdout=payload(status="SUCCESS", response="内容"))
        a_file = self.tmp / "普通文件"
        a_file.write_text("x", encoding="utf-8")
        target = self.tmp / "data.txt"
        target.write_text("hi", encoding="utf-8")
        not_utf8 = self.tmp / "旧文档.md"
        not_utf8.write_bytes(b"\xff\xfe\x00bad")
        cases = [
            ("antigravity_write_doc", {"prompt": "p", "output_file": "~no_such_user_ai_crew/说明.md"},
             "RuntimeError"),
            ("antigravity_write_doc", {"prompt": "p", "output_file": str(a_file / "说明.md")}, "FileExistsError"),
            ("antigravity_write_doc", {"prompt": "p", "output_file": str(not_utf8)}, "UnicodeDecodeError"),
            ("antigravity_research", {"prompt": "p", "output_dir": str(a_file)}, "FileExistsError"),
            ("antigravity_analyze_file", {"file_path": str(target), "question": "q", "output_dir": str(a_file)},
             "FileExistsError"),
            ("antigravity_analyze_file", {"file_path": "~no_such_user_ai_crew/a.txt", "question": "q"},
             "RuntimeError"),
        ]
        for name, args, kind in cases:
            with self.subTest(name=name, args=args):
                text = self.call_tool(name, args)
                self.assertTrue(text.startswith(f"❌ {name} 出错（"), text)
                self.assertIn(kind, text)
        self.assertEqual(helpers.read_calls(self.fake), [])

    def test_write_failure_after_agy_returns_cross_text(self):
        helpers.set_behavior(self.fake, stdout=payload(status="SUCCESS", response="内容"))
        out_dir = self.tmp / "out"
        with mock.patch.object(server, "_write_to_file", side_effect=OSError("磁盘满了")):
            text = self.call_tool("antigravity_research", {"prompt": "p", "output_dir": str(out_dir)})
        self.assertEqual(text, "❌ antigravity_research 出错（OSError）：磁盘满了")
        self.assertEqual(len(helpers.read_calls(self.fake)), 1)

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
        self.assertTrue(helpers.read_calls(self.fake)[0]["argv"][-1].startswith(PREAMBLE + "调研一下"))


if __name__ == "__main__":
    unittest.main()
