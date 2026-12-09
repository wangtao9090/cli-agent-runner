"""快照、路径、原子写入和回复状态的回归测试。"""
import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import helpers
import agent_runtime as runtime


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(repo),
         "-c", "user.name=test", "-c", "user.email=test@example.invalid",
         "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
        check=True, capture_output=True, text=True,
    )


class CwdTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()

    def test_normalize_cwd(self):
        with self.assertRaises(runtime.WorkspaceError) as ctx:
            runtime.normalize_cwd("relative/dir")
        self.assertIn("绝对路径", str(ctx.exception))
        with self.assertRaises(runtime.WorkspaceError):
            runtime.normalize_cwd(str(self.root / "nope"))
        real = self.root / "real"
        real.mkdir()
        link = self.root / "link"
        link.symlink_to(real)
        self.assertEqual(runtime.normalize_cwd(str(link)), real)
        self.assertEqual(runtime.normalize_cwd(str(real) + "/"), real)
        with mock.patch.dict(os.environ, {"HOME": str(real)}):
            self.assertEqual(runtime.normalize_cwd("~"), real)

    def test_normalize_cwd_rejects_file(self):
        f = self.root / "f.txt"
        f.write_text("x", encoding="utf-8")
        with self.assertRaises(runtime.WorkspaceError):
            runtime.normalize_cwd(str(f))

    def test_normalize_cwd_unknown_user_is_codex_error(self):
        with self.assertRaises(runtime.WorkspaceError) as ctx:
            runtime.normalize_cwd("~no_such_user_cli_agent_runner_test/project")
        self.assertIn("~", str(ctx.exception))




class GitProbeTests(unittest.TestCase):
    def test_real_plain_directory_and_invalid_git_marker(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertIsNone(runtime._git_toplevel(root))
            (root / ".git").mkdir()
            with self.assertRaisesRegex(runtime.WorkspaceError, "Git"):
                runtime._git_toplevel(root)

    def test_git_probe_errors_never_mean_non_git(self):
        for fault in (FileNotFoundError("git"), PermissionError("git"), subprocess.TimeoutExpired(["git"], 30)):
            with self.subTest(fault=fault), mock.patch("agent_runtime.subprocess.run", side_effect=fault):
                with self.assertRaisesRegex(runtime.WorkspaceError, "Git"):
                    runtime._git_toplevel(Path.cwd())
        for code, stdout, stderr in [
            (128, "", "fatal: detected dubious ownership in repository"),
            (128, "", "fatal: not a git repository: /unavailable/linked-worktree"),
            (128, "", "fatal: not a git repository (or any of the parent directories): .git\nerror: permission denied"),
            (0, "", ""), (0, "relative/path", ""), (0, "/unrelated-location", ""),
        ]:
            result = subprocess.CompletedProcess([], code, stdout, stderr)
            with self.subTest(result=result), mock.patch("agent_runtime.subprocess.run", return_value=result):
                with self.assertRaisesRegex(runtime.WorkspaceError, "Git"):
                    runtime._git_toplevel(Path.cwd())


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = helpers.make_git_repo(Path(self.tmp.name) / "repo")

    def test_snapshot_and_changed_files(self):
        (self.repo / "空 格.txt").write_text("a", encoding="utf-8")
        (self.repo / "中文.md").write_text("zh", encoding="utf-8")
        before = runtime.snapshot(self.repo)
        (self.repo / "a.txt").write_text("changed content\n", encoding="utf-8")
        (self.repo / "空 格.txt").write_text("a much longer content", encoding="utf-8")
        (self.repo / "new.py").write_text("x = 1\n", encoding="utf-8")
        after = runtime.snapshot(self.repo)
        self.assertEqual(runtime.changed_files(before, after), sorted(["a.txt", "new.py", "空 格.txt"]))
        self.assertNotIn("中文.md", runtime.changed_files(before, after))

    def test_snapshot_handles_rename(self):
        before = runtime.snapshot(self.repo)
        _git(self.repo, "mv", "a.txt", "b.txt")
        after = runtime.snapshot(self.repo)
        self.assertIn("b.txt", runtime.changed_files(before, after))

    def test_snapshot_marks_deleted_as_gone(self):
        (self.repo / "a.txt").unlink()
        snap = runtime.snapshot(self.repo)
        self.assertTrue(snap["a.txt"].endswith(":gone"))

    def test_snapshot_paths_relative_to_toplevel(self):
        sub = self.repo / "sub"
        sub.mkdir()
        (sub / "x.txt").write_text("x", encoding="utf-8")
        (self.repo / "outside.txt").write_text("o", encoding="utf-8")
        snap = runtime.snapshot(sub)
        self.assertIn("sub/x.txt", snap)
        self.assertNotIn("outside.txt", snap)

    def test_snapshot_git_status_takes_no_optional_locks(self):
        with mock.patch.object(runtime.subprocess, "run", wraps=subprocess.run) as run:
            runtime.snapshot(self.repo)
        status_calls = [c.args[0] for c in run.call_args_list if "status" in c.args[0]]
        self.assertEqual(len(status_calls), 1, run.call_args_list)
        argv = status_calls[0]
        self.assertIn("--no-optional-locks", argv)
        self.assertLess(argv.index("--no-optional-locks"), argv.index("status"))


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
                    runtime._write_json_atomic(target, {"writer": n, "i": i})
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


class StatusTests(unittest.TestCase):
    def test_parse_status_line(self):
        self.assertEqual(runtime.parse_status_line("说明\nSTATUS: DONE\nFILES: a\n"), "DONE")
        self.assertIsNone(runtime.parse_status_line("没有状态行"))
        self.assertEqual(runtime.parse_status_line("STATUS: partial\n中间\nSTATUS:  blocked  \n"), "blocked")

    def test_parse_status_line_empty_value_does_not_take_next_line(self):
        self.assertIsNone(runtime.parse_status_line("说明\nSTATUS:\nFILES: a.py\n"))
        self.assertIsNone(runtime.parse_status_line("STATUS: \t \nFILES: a.py"))
        self.assertEqual(runtime.parse_status_line("STATUS: done\nSTATUS:\nFILES: none\n"), "done")
        self.assertEqual(runtime.parse_status_line("STATUS:done\r\nFILES: none\r\n"), "done")
