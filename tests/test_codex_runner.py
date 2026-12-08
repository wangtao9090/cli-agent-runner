"""codex_runner 纯函数部分的测试：命令行拼装、参数校验、工作区快照、事件流解析。"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import helpers
import codex_runner as cr


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo),
         "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, text=True,
    )


class ArgvTests(unittest.TestCase):
    def test_exec_argv_read(self):
        argv = cr.build_exec_argv("/x/codex", sandbox="read-only", model="m1", effort="medium",
                                  last_message=Path("/j/last.txt"))
        self.assertEqual(argv, [
            "/x/codex", "exec", "--ignore-user-config", "--skip-git-repo-check", "-m", "m1",
            "-c", 'model_reasoning_effort="medium"', "-c", 'approval_policy="never"',
            "--json", "-o", "/j/last.txt", "-s", "read-only", "-"])

    def test_exec_argv_write_excludes_slash_tmp(self):
        argv = cr.build_exec_argv("/x/codex", sandbox="workspace-write", model=None, effort="medium",
                                  last_message=Path("/j/last.txt"))
        self.assertEqual(argv, [
            "/x/codex", "exec", "--ignore-user-config", "--skip-git-repo-check",
            "-c", 'model_reasoning_effort="medium"', "-c", 'approval_policy="never"',
            "--json", "-o", "/j/last.txt", "-s", "workspace-write",
            "-c", "sandbox_workspace_write.exclude_slash_tmp=true", "-"])

    def test_exec_argv_without_model_omits_m(self):
        argv = cr.build_exec_argv("/x/codex", sandbox="read-only", model=None, effort="low",
                                  last_message=Path("/j/last.txt"))
        self.assertNotIn("-m", argv)

    def test_resume_argv_passes_sandbox_via_config(self):
        argv = cr.build_resume_argv("/x/codex", session="0199-abc", sandbox="workspace-write",
                                    model=None, effort="medium", last_message=Path("/j/l.txt"))
        self.assertEqual(argv, [
            "/x/codex", "exec", "resume", "--ignore-user-config", "--skip-git-repo-check",
            "-c", 'model_reasoning_effort="medium"', "-c", 'approval_policy="never"',
            "--json", "-o", "/j/l.txt",
            "-c", 'sandbox_mode="workspace-write"', "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
            "0199-abc", "-"])
        self.assertNotIn("-s", argv)

    def test_read_only_argv_never_excludes_tmp(self):
        last = Path("/j/l.txt")
        argvs = [
            cr.build_exec_argv("c", sandbox="read-only", model=None, effort="low", last_message=last),
            cr.build_resume_argv("c", session="s1", sandbox="read-only", model=None, effort="low",
                                 last_message=last),
        ]
        for target, ref in (("uncommitted", None), ("commit", "abc"), ("base", "main"), ("custom", None)):
            argvs.append(cr.build_review_argv("c", target=target, ref=ref, model=None, effort="low",
                                              last_message=last))
        for argv in argvs:
            self.assertFalse([a for a in argv if "exclude_slash_tmp" in a], argv)
        self.assertEqual(argvs[1][-4:], ["-c", 'sandbox_mode="read-only"', "s1", "-"])

    def test_review_argv_targets(self):
        cases = {
            "uncommitted": (None, ["--uncommitted"]),
            "commit": ("abc123", ["--commit", "abc123"]),
            "base": ("main", ["--base", "main"]),
            "custom": (None, ["-"]),
        }
        for target, (ref, tail) in cases.items():
            argv = cr.build_review_argv("/x/codex", target=target, ref=ref, model=None,
                                        effort="medium", last_message=Path("/j/l.txt"))
            self.assertEqual(argv[:3], ["/x/codex", "exec", "review"])
            self.assertEqual(argv[-len(tail):], tail, target)
            self.assertIn('sandbox_mode="read-only"', argv)

    def test_no_argv_ever_contains_dangerous_flags(self):
        last = Path("/j/l.txt")
        argvs = []
        for sandbox in cr.SANDBOX_BY_MODE.values():
            for model in (None, "m1"):
                argvs.append(cr.build_exec_argv("c", sandbox=sandbox, model=model, effort="high", last_message=last))
                argvs.append(cr.build_resume_argv("c", session="s1", sandbox=sandbox, model=model,
                                                  effort="high", last_message=last))
        for target, ref in (("uncommitted", None), ("commit", "abc"), ("base", "main"), ("custom", None)):
            argvs.append(cr.build_review_argv("c", target=target, ref=ref, model="m1", effort="high", last_message=last))
        for argv in argvs:
            self.assertFalse([a for a in argv if "danger" in a], argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertIn('approval_policy="never"', argv)
            self.assertNotIn("-C", argv)


class ValidatorTests(unittest.TestCase):
    def test_validators(self):
        with self.assertRaises(cr.CodexError):
            cr.validate_token("--dangerously-bypass-approvals-and-sandbox", "session")
        self.assertEqual(cr.validate_token("0199-abc_DEF.1", "session"), "0199-abc_DEF.1")
        self.assertEqual(cr.validate_ref("feature/x-1"), "feature/x-1")
        with self.assertRaises(cr.CodexError):
            cr.validate_ref("-x")
        with self.assertRaises(cr.CodexError):
            cr.validate_effort('ultra"')
        self.assertEqual(cr.validate_effort("ultra"), "ultra")

    def test_token_error_mentions_what(self):
        with self.assertRaises(cr.CodexError) as ctx:
            cr.validate_token("", "模型名")
        self.assertIn("模型名", str(ctx.exception))


class PreambleAndEnvTests(unittest.TestCase):
    def test_preamble_modes(self):
        read = cr.build_preamble("read")
        write = cr.build_preamble("write")
        self.assertIn("只读沙箱", read)
        self.assertNotIn("直接修改文件", read)
        self.assertIn("写在回复里", read)  # 只读也能交付代码、文稿，由调用方保存
        self.assertNotIn("TMPDIR", read)
        self.assertIn("直接修改文件", write)
        self.assertIn("$TMPDIR", write)  # 写入沙箱里 /tmp 不可写，临时文件要放进 $TMPDIR
        self.assertIn("/tmp 不可写", write)
        for text in (read, write):
            self.assertIn("STATUS: done | partial | blocked", text)
            self.assertIn("不要执行 git commit", text)
            self.assertTrue(text.endswith("【任务书】\n"))

    def test_child_env_scrubs(self):
        env = cr.child_env({"HOME": "/h", "PATH": "/usr/bin", "SECRET_TOKEN": "x", "HTTPS_PROXY": "p"})
        self.assertTrue(set(env) <= set(cr.ENV_KEEP))
        self.assertIn("HOME", env)
        self.assertIn("HTTPS_PROXY", env)
        self.assertNotIn("SECRET_TOKEN", env)
        self.assertTrue(env["PATH"].startswith("/usr/bin"))
        self.assertIn("/opt/homebrew/bin", env["PATH"].split(os.pathsep))

    def test_child_env_tmpdir_override(self):
        source = {"PATH": "/usr/bin", "TMPDIR": "/var/user-tmp/"}
        self.assertEqual(cr.child_env(source)["TMPDIR"], "/var/user-tmp/")
        self.assertEqual(cr.child_env(source, tmpdir=Path("/j/cx-1/tmp"))["TMPDIR"], "/j/cx-1/tmp")
        self.assertEqual(cr.child_env({"PATH": "/usr/bin"}, tmpdir="/j/t")["TMPDIR"], "/j/t")


class DefaultModelTests(unittest.TestCase):
    def _with_home(self, content):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        if content is not None:
            (Path(tmp.name) / "config.toml").write_text(content, encoding="utf-8")
        patcher = mock.patch.dict(os.environ, {"CODEX_HOME": tmp.name})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_model_reads_top_level_only(self):
        self._with_home('model = "gpt-x"\n[profiles.a]\nmodel = "other"\n')
        self.assertEqual(cr.default_model(), "gpt-x")

    def test_default_model_ignores_sections(self):
        self._with_home('[profiles.a]\nmodel = "other"\n')
        self.assertIsNone(cr.default_model())

    def test_default_model_missing_file(self):
        self._with_home(None)
        self.assertIsNone(cr.default_model())


class CwdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_normalize_cwd(self):
        with self.assertRaises(cr.CodexError) as ctx:
            cr.normalize_cwd("relative/dir")
        self.assertIn("绝对路径", str(ctx.exception))
        with self.assertRaises(cr.CodexError):
            cr.normalize_cwd(str(self.root / "nope"))
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real)
        self.assertEqual(cr.normalize_cwd(str(link)), real)
        self.assertEqual(cr.normalize_cwd(str(real) + "/"), real)
        with mock.patch.dict(os.environ, {"HOME": str(real)}):
            self.assertEqual(cr.normalize_cwd("~"), real)

    def test_normalize_cwd_rejects_file(self):
        f = self.root / "f.txt"
        f.write_text("x", encoding="utf-8")
        with self.assertRaises(cr.CodexError):
            cr.normalize_cwd(str(f))

    def test_normalize_cwd_unknown_user_is_codex_error(self):
        with self.assertRaises(cr.CodexError) as ctx:
            cr.normalize_cwd("~no_such_user_ai_crew_test/project")
        self.assertIn("~", str(ctx.exception))

    def test_check_write_target(self):
        with self.assertRaises(cr.CodexError):
            cr.check_write_target(Path("/"))
        with self.assertRaises(cr.CodexError):
            cr.check_write_target(Path.home().resolve())
        with self.assertRaises(cr.CodexError):
            cr.check_write_target(Path.home().resolve().parent)
        plain = self.root / "plain"
        plain.mkdir()
        with self.assertRaises(cr.CodexError) as ctx:
            cr.check_write_target(plain)
        self.assertIn("git", str(ctx.exception))
        repo = helpers.make_git_repo(self.root / "repo")
        sub = repo / "sub"
        sub.mkdir()
        self.assertEqual(cr.check_write_target(sub), repo)


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = helpers.make_git_repo(Path(self.tmp.name) / "repo")

    def test_snapshot_and_changed_files(self):
        (self.repo / "空 格.txt").write_text("a", encoding="utf-8")
        (self.repo / "中文.md").write_text("zh", encoding="utf-8")
        before = cr.snapshot(self.repo)
        (self.repo / "a.txt").write_text("changed content\n", encoding="utf-8")
        (self.repo / "空 格.txt").write_text("a much longer content", encoding="utf-8")
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        after = cr.snapshot(self.repo)
        self.assertEqual(cr.changed_files(before, after), sorted(["a.txt", "new.py", "空 格.txt"]))
        self.assertNotIn("中文.md", cr.changed_files(before, after))

    def test_snapshot_handles_rename(self):
        before = cr.snapshot(self.repo)
        _git(self.repo, "mv", "a.txt", "b.txt")
        after = cr.snapshot(self.repo)
        self.assertIn("b.txt", cr.changed_files(before, after))

    def test_snapshot_marks_deleted_as_gone(self):
        (self.repo / "a.txt").unlink()
        snap = cr.snapshot(self.repo)
        self.assertTrue(snap["a.txt"].endswith(":gone"))

    def test_snapshot_paths_relative_to_toplevel(self):
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "x.txt").write_text("x", encoding="utf-8")
        (self.repo / "outside.txt").write_text("o", encoding="utf-8")
        snap = cr.snapshot(sub)
        self.assertIn("sub/x.txt", snap)
        self.assertNotIn("outside.txt", snap)

    def test_snapshot_git_status_takes_no_optional_locks(self):
        with mock.patch.object(cr.subprocess, "run", wraps=subprocess.run) as run:
            cr.snapshot(self.repo)
        status_calls = [c.args[0] for c in run.call_args_list if "status" in c.args[0]]
        self.assertEqual(len(status_calls), 1, run.call_args_list)
        argv = status_calls[0]
        self.assertIn("--no-optional-locks", argv)
        self.assertLess(argv.index("--no-optional-locks"), argv.index("status"))


class EventTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "events.jsonl"

    def test_parse_events(self):
        usage = {"input_tokens": 10, "output_tokens": 5}
        events = [
            {"type": "thread.started", "thread_id": "t-123"},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "ls", "exit_code": 0}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}},
            {"type": "item.completed", "item": {"type": "command_execution", "command": "pwd", "exit_code": 0}},
            {"type": "item.started", "item": {"type": "file_change", "changes": [{"path": "/w/skipped.py"}]}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [
                {"path": "/w/a.py", "kind": "add"}, {"path": "/w/b.py", "kind": "update"}]}},
            {"type": "item.completed", "item": {"type": "file_change", "changes": [
                {"path": "/w/b.py", "kind": "update"}]}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "second"}},
            {"type": "turn.completed", "usage": usage},
        ]
        lines = [json.dumps(e) for e in events]
        lines.insert(3, "this is not json")
        lines.append(json.dumps({"type": "error", "message": "boom"}))
        self.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        got = cr.parse_events(self.path)
        self.assertEqual(got["session"], "t-123")
        self.assertEqual(got["usage"], usage)
        self.assertEqual(got["commands"], 2)
        self.assertEqual(got["file_changes"], ["/w/a.py", "/w/b.py"])
        self.assertEqual(got["errors"], ["boom"])
        self.assertEqual(got["last_agent_message"], "second")

    def test_parse_events_skips_unapplied_file_changes(self):
        events = [
            {"type": "item.completed", "item": {"type": "file_change", "status": "failed",
                                                "changes": [{"path": "/outside/denied.py", "kind": "add"}]}},
            {"type": "item.completed", "item": {"type": "file_change", "status": "declined",
                                                "changes": [{"path": "/w/declined.py", "kind": "add"}]}},
            {"type": "item.completed", "item": {"type": "file_change", "status": "completed",
                                                "changes": [{"path": "/w/ok.py", "kind": "update"}]}},
            {"type": "item.completed", "item": {"type": "file_change",
                                                "changes": [{"path": "/w/no_status.py", "kind": "add"}]}},
        ]
        self.path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        self.assertEqual(cr.parse_events(self.path)["file_changes"], ["/w/ok.py", "/w/no_status.py"])

    def test_parse_events_error_variants(self):
        events = [
            {"type": "turn.failed", "error": {"message": "failed1"}},
            {"type": "item.completed", "item": {"type": "error", "message": "m2"}},
            {"type": "item.completed", "item": {"type": "error", "text": "t3"}},
        ]
        self.path.write_text("\n".join(json.dumps(e) for e in events), encoding="utf-8")
        self.assertEqual(cr.parse_events(self.path)["errors"], ["failed1", "m2", "t3"])

    def test_parse_events_missing_file(self):
        self.assertEqual(cr.parse_events(Path(self.tmp.name) / "none.jsonl"), {
            "session": None, "usage": None, "file_changes": [], "commands": 0,
            "errors": [], "last_agent_message": None})

    def test_parse_status_line(self):
        self.assertEqual(cr.parse_status_line("说明\nSTATUS: DONE\nFILES: a\n"), "DONE")
        self.assertIsNone(cr.parse_status_line("没有状态行"))
        self.assertEqual(cr.parse_status_line("STATUS: partial\n中间\nSTATUS:  blocked  \n"), "blocked")

    def test_parse_status_line_empty_value_does_not_take_next_line(self):
        self.assertIsNone(cr.parse_status_line("说明\nSTATUS:\nFILES: a.py\n"))
        self.assertIsNone(cr.parse_status_line("STATUS: \t \nFILES: a.py"))
        self.assertEqual(cr.parse_status_line("STATUS: done\nSTATUS:\nFILES: none\n"), "done")
        self.assertEqual(cr.parse_status_line("STATUS:done\r\nFILES: none\r\n"), "done")


class AtomicWriteTests(unittest.TestCase):
    def test_concurrent_atomic_writers_do_not_collide(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        target = root / "result.json"
        errors: list[BaseException] = []

        def writer(n: int) -> None:
            for i in range(200):
                try:
                    cr._write_json_atomic(target, {"writer": n, "i": i})
                except BaseException as exc:  # noqa: BLE001 - 收集起来在主线程断言
                    errors.append(exc)
                    return

        threads = [threading.Thread(target=writer, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertIsInstance(json.loads(target.read_text(encoding="utf-8")), dict)
        self.assertEqual(sorted(p.name for p in root.iterdir()), ["result.json"])  # 没有残留临时文件


class ConfigTests(unittest.TestCase):
    def test_jobs_dir_and_timeout(self):
        with mock.patch.dict(os.environ, {"AI_CREW_CODEX_JOBS_DIR": "/tmp/jobs-x", "AI_CREW_CODEX_TIMEOUT": "12"}):
            self.assertEqual(cr.jobs_dir(), Path("/tmp/jobs-x"))
            self.assertEqual(cr.job_timeout(), 12)
        env = {k: v for k, v in os.environ.items() if k not in ("AI_CREW_CODEX_JOBS_DIR", "AI_CREW_CODEX_TIMEOUT")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(cr.jobs_dir(), Path.home() / ".claude" / "reviews" / "codex_jobs")
            self.assertEqual(cr.job_timeout(), 3600)


if __name__ == "__main__":
    unittest.main()
