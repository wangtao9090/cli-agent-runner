"""codex_runner 任务生命周期的测试：后台任务、监督进程、写入锁、取消、超时、进程清理、结果排版。

全部用假命令（CODEX_BIN 指向 helpers.make_fake_cli 造的脚本），不调用真实的 codex。
每个测试结束时 _reap 会杀掉它留下的所有监督进程、假命令和 sleep 子孙进程。
"""
import itertools
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import helpers
import codex_runner as cr

OK_MESSAGE = "答案\nSTATUS: done\nFILES: none\nTESTS: none\nNOTES: none"


def alive(pid: int) -> bool:
    """进程还在（僵尸不算）。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(out) and not out.startswith("Z")


def read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


class JobsTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)  # 先注册，所以最后执行
        self.tmp = Path(self._tmp.name).resolve()
        self.fake = helpers.make_fake_cli(self.tmp / "bin", "codex")
        patcher = mock.patch.dict(os.environ, {
            "AI_CREW_CODEX_JOBS_DIR": str(self.tmp / "jobs"),
            "CODEX_BIN": str(self.fake),
            "CODEX_HOME": str(self.tmp / "codex_home"),
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("AI_CREW_CODEX_TIMEOUT", None)
        self.addCleanup(self._reap)  # 后注册，先执行：在临时目录消失之前杀干净
        self.behave()

    def behave(self, **kw):
        kw.setdefault("last_message", OK_MESSAGE)
        helpers.set_behavior(self.fake, **kw)

    def repo(self, name="repo") -> Path:
        return helpers.make_git_repo(self.tmp / name)

    def calls(self):
        return helpers.read_calls(self.fake)

    def wait_for(self, cond, what, timeout=20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if cond():
                return
            time.sleep(0.05)
        self.fail(f"等待超时：{what}")

    def job_dirs(self):
        root = cr.jobs_dir()
        if not root.exists():
            return []
        return sorted(p for p in root.iterdir() if p.is_dir() and p.name.startswith("cx-"))

    def only_job_dir(self) -> Path:
        dirs = self.job_dirs()
        self.assertEqual(len(dirs), 1, dirs)
        return dirs[0]

    @staticmethod
    def job_id_of(text: str) -> str:
        match = re.search(r"任务号：(cx-[0-9]{8}-[0-9]{6}-[0-9a-f]{6})", text)
        assert match, text
        return match.group(1)

    def assertAdjacent(self, argv, first, second):
        pairs = list(zip(argv, argv[1:]))
        self.assertIn((first, second), pairs, argv)

    def _reap(self):
        """杀掉本测试留下的一切：监督进程、codex 进程组、假命令起的 sleep 子进程和孙进程。"""
        for directory in self.job_dirs():
            for name in ("codex.pid", "supervisor.pid"):
                pid = read_pid(directory / name)
                if pid and cr._pid_belongs(pid, directory):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except OSError:
                        pass
        for name in ("child.pid", "grandchild.pid"):
            pid = read_pid(self.tmp / "bin" / name)
            if pid:
                cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                                     capture_output=True, text=True).stdout.strip()
                if cmd.startswith("sleep "):
                    try:
                        os.kill(pid, signal.SIGKILL)  # 孙进程一死，等它的中间进程也随之退出
                    except OSError:
                        pass

    def manual_job(self, job_id, *, created_ago, pids, **overrides):
        """手工造一个没有结果的任务目录；pids 是写进 supervisor.pid / codex.pid 的进程号（None 不写）。"""
        directory = cr.jobs_dir() / job_id
        directory.mkdir(parents=True)
        job = {"id": job_id, "kind": "exec", "tool": "codex", "cwd": str(self.tmp), "top": None,
               "mode": "read", "sandbox": "read-only", "model": None, "effort": "medium",
               "session": None, "target": None, "ref": None, "argv": [], "has_prompt": True,
               "created_at": time.time() - created_ago, "timeout_sec": 3600}
        job.update(overrides)
        (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
        if pids is not None:
            (directory / "supervisor.pid").write_text(str(pids), encoding="utf-8")
            (directory / "codex.pid").write_text(str(pids), encoding="utf-8")
        return directory

    def foreign_sleep(self) -> subprocess.Popen:
        proc = subprocess.Popen(["sleep", "30"], start_new_session=True)  # 自成进程组组长，才能验证 killpg 防线

        def stop():
            proc.kill()
            proc.wait()
        self.addCleanup(stop)
        return proc

    def start_with_grandchild(self, repo: Path, **args):
        """发一个任务（wait_sec=0），等假命令起好另立会话的孙进程。返回 (任务号, 孙进程号, codex 进程号)。"""
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 0, **args})
        job_id = self.job_id_of(out)
        pid_file = self.fake.parent / "grandchild.pid"
        self.wait_for(pid_file.exists, "grandchild.pid 出现")
        grandchild = read_pid(pid_file)
        codex_pid = read_pid(cr.job_dir(job_id) / "codex.pid")
        self.assertTrue(grandchild and codex_pid)
        # 孙进程自成进程组，不在 codex 的组里：只对 codex 的组发信号够不着它
        self.assertEqual(os.getpgid(grandchild), grandchild)
        self.assertNotEqual(os.getpgid(grandchild), os.getpgid(codex_pid))
        return job_id, grandchild, codex_pid


class JobEndToEndTests(JobsTestBase):
    def test_read_job_end_to_end(self):
        repo = self.repo()
        self.behave(events=[
            {"type": "thread.started", "thread_id": "0199-test"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "答案"}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}},
        ])
        out = cr.handle_codex({"prompt": "问题", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        self.assertIn("会话号：0199-test", out)
        self.assertIn("答案", out)
        self.assertIn("状态：done", out)
        call = self.calls()[0]
        self.assertAdjacent(call["argv"], "-s", "read-only")
        self.assertTrue(call["stdin"].startswith(cr.build_preamble("read")))
        self.assertTrue(call["stdin"].endswith("问题"))
        self.assertEqual(call["cwd"], str(repo))
        extra = set(call["env_keys"]) - {"__CF_USER_TEXT_ENCODING"}
        self.assertTrue(extra <= set(cr.ENV_KEEP), extra - set(cr.ENV_KEEP))

    def test_write_job_reports_changed_files(self):
        repo = self.repo()
        elsewhere = self.tmp / "other" / "elsewhere.txt"
        self.behave(
            write_files={"new.py": "print(1)\n", "a.txt": "changed\n"},
            events=[{"type": "item.completed", "item": {"type": "file_change", "changes": [
                {"path": str(repo / "new.py"), "kind": "add"},
                {"path": str(elsewhere), "kind": "add"}]}}],
            last_message="完成\nSTATUS: done\nFILES: none\nTESTS: none\nNOTES: none")
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("改动文件（3）", out)
        self.assertIn("a.txt", out)
        self.assertIn(str(elsewhere), out)
        self.assertEqual(out.count("new.py"), 1, out)
        self.assertIn("workspace-write", self.calls()[0]["argv"])

    def test_write_job_without_changes_warns_plan_only(self):
        repo = self.repo()
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("可能只给了方案", out)

    def test_resume_uses_config_sandbox(self):
        repo = self.repo()
        cr.handle_codex({"session": "0199-test", "prompt": "继续", "cwd": str(repo), "mode": "write",
                         "wait_sec": 20})
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[1:3], ["exec", "resume"])
        self.assertIn('sandbox_mode="workspace-write"', argv)
        self.assertAdjacent(argv, "-c", "sandbox_workspace_write.exclude_slash_tmp=true")
        self.assertIn("0199-test", argv)
        self.assertNotIn("-s", argv)

    def test_failed_file_change_not_counted(self):
        repo = self.repo()
        denied = self.tmp / "other" / "denied.txt"
        self.behave(
            write_files={"new.py": "print(1)\n"},
            events=[
                {"type": "item.completed", "item": {"type": "file_change", "status": "failed", "changes": [
                    {"path": str(denied), "kind": "add"}]}},
                {"type": "item.completed", "item": {"type": "file_change", "status": "completed", "changes": [
                    {"path": str(repo / "new.py"), "kind": "add"}]}}])
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        self.assertIn("改动文件（1）：new.py", out)
        self.assertNotIn(str(denied), out)
        status = cr.job_status(self.job_id_of(out))
        self.assertEqual(status["events"]["file_changes"], [str(repo / "new.py")])

    def test_write_job_uses_private_tmpdir(self):
        repo = self.repo()
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        directory = self.only_job_dir()
        call = self.calls()[0]
        self.assertEqual(call["tmpdir"], str(directory / "tmp"))
        self.assertTrue(call["tmpdir_exists"])  # 启动 codex 之前已经建好
        self.assertFalse((directory / "tmp").exists())  # 任务结束后已删除
        self.assertAdjacent(call["argv"], "-c", "sandbox_workspace_write.exclude_slash_tmp=true")

    def test_read_job_keeps_tmp_settings(self):
        repo = self.repo()
        user_tmp = self.tmp / "user-tmp"
        user_tmp.mkdir()
        with mock.patch.dict(os.environ, {"TMPDIR": str(user_tmp)}):
            out = cr.handle_codex({"prompt": "看", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        call = self.calls()[0]
        self.assertEqual(call["tmpdir"], str(user_tmp))
        self.assertFalse([a for a in call["argv"] if "exclude_slash_tmp" in a], call["argv"])
        self.assertFalse((self.only_job_dir() / "tmp").exists())

    def test_review_targets_and_prompt_conflict(self):
        repo = self.repo()
        cr.handle_review({"cwd": str(repo), "target": "commit", "ref": "HEAD", "wait_sec": 20})
        call = self.calls()[0]
        self.assertAdjacent(call["argv"], "--commit", "HEAD")
        self.assertEqual(call["stdin"], "")
        out = cr.handle_review({"cwd": str(repo), "target": "uncommitted", "prompt": "x"})
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("不允许同时", out)
        self.assertEqual(len(self.calls()), 1)
        cr.handle_review({"cwd": str(repo), "target": "custom", "prompt": "只看并发", "wait_sec": 20})
        call = self.calls()[1]
        self.assertEqual(call["argv"][-1], "-")
        self.assertIn("只看并发", call["stdin"])

    def test_long_answer_truncated_with_path(self):
        repo = self.repo()
        self.behave(last_message="\n".join(f"行{i}" for i in range(200)) + "\nSTATUS: done")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertLess(len(out.splitlines()), 80)
        self.assertIn("全文见", out)
        self.assertIn("last_message.txt", out)


class FailureTests(JobsTestBase):
    def test_failed_job_surfaces_error_text(self):
        repo = self.repo()
        self.behave(exit_code=1, last_message=None, events=[{"type": "error", "message": "model not found"}])
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("退出码 1", out)
        self.assertIn("model not found", out)
        self.behave(exit_code=1, last_message=None, stderr="auth expired\n")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("auth expired", out)

    def test_exit_zero_without_message_is_failure(self):
        repo = self.repo()
        self.behave(last_message=None)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("没有产出", out)

    def test_failed_write_job_reports_changed_files(self):
        repo = self.repo()
        self.behave(write_files={"a.txt": "broken\n"}, exit_code=1, last_message=None, stderr="boom\n")
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("改动文件（1）：a.txt", out)
        self.assertIn("boom", out)
        self.assertNotIn("可能只给了方案", out)
        self.behave(exit_code=1, last_message=None)
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("改动文件（0）：无", out)
        self.assertNotIn("可能只给了方案", out)

    def test_read_job_failure_has_no_changed_files_line(self):
        repo = self.repo()
        self.behave(exit_code=1, last_message=None)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertNotIn("改动文件", out)

    def test_done_write_job_without_after_snapshot_says_unknown(self):
        repo = self.repo()
        job_id = "cx-20200101-000009-abcdef"
        directory = self.manual_job(job_id, created_ago=60, pids=None, cwd=str(repo), top=str(repo),
                                    mode="write", sandbox="workspace-write")
        (directory / "before.json").write_text("{}", encoding="utf-8")
        (directory / "last_message.txt").write_text(OK_MESSAGE, encoding="utf-8")
        (directory / "result.json").write_text(json.dumps({
            "exit_code": 0, "timed_out": False, "cancelled": False, "started_at": 1.0, "finished_at": 2.0,
            "error": "收尾快照失败：git status 失败：boom"}), encoding="utf-8")
        out = cr.format_status(cr.job_status(job_id))
        self.assertIn("✅ Codex 完成", out)
        self.assertIn("改动文件：无法统计（收尾快照失败：git status 失败：boom）", out)
        self.assertNotIn("改动文件（", out)
        self.assertNotIn("可能只给了方案", out)

    def test_write_rejected_for_bad_targets(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        for cwd in (plain, Path.home(), Path("/")):
            out = cr.handle_codex({"prompt": "p", "cwd": str(cwd), "mode": "write", "wait_sec": 5})
            self.assertTrue(out.startswith("❌"), (cwd, out))
            self.assertIn('mode="read"', out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.job_dirs(), [])

    def test_invalid_job_id_rejected(self):
        self.assertTrue(cr.handle_codex({"job": "../../etc"}).startswith("❌"))

    def test_unknown_job_id_rejected(self):
        out = cr.handle_codex({"job": "cx-20200101-000000-abcdef"})
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("没有这个任务号", out)

    def test_missing_codex_binary_message(self):
        repo = self.repo()
        os.environ["CODEX_BIN"] = str(self.tmp / "no-such-codex")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read"})
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("找不到 codex", out)

    def test_missing_prompt_or_cwd_message(self):
        repo = self.repo()
        out = cr.handle_codex({"cwd": str(repo)})
        self.assertTrue(out.startswith("❌") and "prompt" in out, out)
        out = cr.handle_codex({"prompt": "p"})
        self.assertTrue(out.startswith("❌") and "cwd" in out, out)

    def test_option_like_session_rejected(self):
        repo = self.repo()
        out = cr.handle_codex({"session": "--dangerously-bypass-approvals-and-sandbox", "prompt": "p",
                               "cwd": str(repo)})
        self.assertTrue(out.startswith("❌"), out)
        self.assertEqual(self.calls(), [])


class DefaultModeTests(JobsTestBase):
    """没写 mode 时按写入跑（用户 2026-12-07 定的）；不改文件的任务要显式传 read。"""

    def test_mode_defaults_to_write(self):
        repo = self.repo()
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        self.assertIn("改动文件（0）：无", out)  # 只有写入任务才列改动文件
        call = self.calls()[0]
        self.assertAdjacent(call["argv"], "-s", "workspace-write")
        self.assertTrue(call["stdin"].startswith(cr.build_preamble("write")))
        job = json.loads((self.only_job_dir() / "job.json").read_text(encoding="utf-8"))
        self.assertEqual((job["mode"], job["sandbox"]), ("write", "workspace-write"))

    def test_resume_also_defaults_to_write(self):
        repo = self.repo()
        cr.handle_codex({"session": "0199-test", "prompt": "继续", "cwd": str(repo), "wait_sec": 20})
        argv = self.calls()[0]["argv"]
        self.assertEqual(argv[1:3], ["exec", "resume"])
        self.assertIn('sandbox_mode="workspace-write"', argv)

    def test_default_outside_git_points_to_read(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        out = cr.handle_codex({"prompt": "看看", "cwd": str(plain), "wait_sec": 5})
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn("git 仓库", out)
        self.assertIn('mode="read"', out)
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.job_dirs(), [])
        # 照提示改成只读就能跑
        out = cr.handle_codex({"prompt": "看看", "cwd": str(plain), "mode": "read", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        self.assertAdjacent(self.calls()[0]["argv"], "-s", "read-only")


class LockTests(JobsTestBase):
    def test_second_write_job_same_repo_rejected(self):
        repo = self.repo()
        (repo / "sub").mkdir()
        self.behave(sleep=3)
        first = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 0})
        first_id = self.job_id_of(first)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo / "sub"), "mode": "write", "wait_sec": 0})
        self.assertTrue(out.startswith("❌"), out)
        self.assertIn(first_id, out)
        self.assertIn("cancel=true", out)
        self.assertIn('mode="read"', out)  # 默认写入，冲突时告诉调用方不改文件的任务可以改用只读
        cr.wait_job(first_id, 20)
        self.behave()
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_read_jobs_do_not_take_lock(self):
        repo = self.repo()
        self.behave(sleep=3)
        first = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 0})
        self.wait_for(lambda: len(self.calls()) >= 1, "第一个假命令已启动")
        self.behave()
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)
        cr.wait_job(self.job_id_of(first), 20)

    def _plant_lock(self, repo: Path, content: str):
        path = cr.lock_path(repo)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def test_stale_lock_is_stolen(self):
        repo = self.repo()
        self._plant_lock(repo, "cx-20200101-000000-abcdef")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_stale_lock_with_garbage_content_is_stolen(self):
        repo = self.repo()
        self._plant_lock(repo, "not-a-job-id")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_job_survives_without_server_and_releases_lock(self):
        repo = self.repo()
        self.behave(sleep=1)
        job_id = cr.start("exec", prompt="p", cwd=str(repo), mode="write")
        code = ("import sys, time\n"
                f"sys.path.insert(0, {str(helpers.REPO_ROOT)!r})\n"
                "import codex_runner as cr\n"
                "deadline = time.monotonic() + 30\n"
                "while time.monotonic() < deadline:\n"
                "    state = cr.job_status(sys.argv[1])['state']\n"
                "    if state != 'running':\n"
                "        break\n"
                "    time.sleep(0.2)\n"
                "print(state)\n")
        done = subprocess.run([sys.executable, "-c", code, job_id], env=dict(os.environ),
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.stdout.strip(), "done", done.stderr)
        self.assertFalse(cr.lock_path(repo).exists())


class LongRunningTests(JobsTestBase):
    def test_long_job_returns_running_then_result(self):
        repo = self.repo()
        self.behave(sleep=3)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 0})
        self.assertIn("⏳ Codex 还在运行", out)
        job_id = self.job_id_of(out)
        out = cr.handle_codex({"job": job_id, "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_timeout_kills_job(self):
        repo = self.repo()
        os.environ["AI_CREW_CODEX_TIMEOUT"] = "1"
        self.behave(sleep=30, child_sleep=30)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn("⏱ Codex 超时", out)
        directory = self.only_job_dir()
        codex_pid = read_pid(directory / "codex.pid")
        child_pid = read_pid(self.fake.parent / "child.pid")
        self.assertTrue(codex_pid and child_pid)
        self.wait_for(lambda: not alive(codex_pid), "codex 进程已退出")
        self.wait_for(lambda: not alive(child_pid), "sleep 子进程已退出")

    def test_cancel_running_job(self):
        repo = self.repo()
        self.behave(sleep=30, child_sleep=30)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 0})
        job_id = self.job_id_of(out)
        child_file = self.fake.parent / "child.pid"
        self.wait_for(child_file.exists, "child.pid 出现")
        self.wait_for(lambda: bool(child_file.read_text().strip()), "child.pid 有内容")
        out = cr.handle_codex({"job": job_id, "cancel": True})
        self.assertIn("🛑 已取消", out)
        self.assertFalse(cr.lock_path(repo).exists())
        directory = cr.job_dir(job_id)
        codex_pid = read_pid(directory / "codex.pid")
        child_pid = read_pid(child_file)
        self.wait_for(lambda: not alive(codex_pid), "codex 进程已退出")
        self.wait_for(lambda: not alive(child_pid), "sleep 子进程已退出")

    def test_timeout_write_job_reports_changed_files(self):
        repo = self.repo()
        os.environ["AI_CREW_CODEX_TIMEOUT"] = "2"
        self.behave(write_files={"half.py": "x = 1\n"}, sleep=30)
        out = cr.handle_codex({"prompt": "改", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("⏱ Codex 超时", out)
        self.assertIn("改动文件（1）：half.py", out)
        self.assertNotIn("可能只给了方案", out)

    def test_timeout_measured_with_monotonic_clock(self):
        """墙钟往前跳（改系统时间、睡眠唤醒）不能让任务误判超时。直接在本进程里跑监督进程的主体。"""
        repo = self.repo()
        self.behave(sleep=1)
        job_id = "cx-20200101-000011-abcdef"
        last_message = cr.jobs_dir() / job_id / "last_message.txt"
        argv = cr.build_exec_argv(str(self.fake), sandbox="read-only", model=None, effort="low",
                                  last_message=last_message)
        directory = self.manual_job(job_id, created_ago=0, pids=None, cwd=str(repo), argv=argv,
                                    has_prompt=False, timeout_sec=3600)
        self.addCleanup(signal.signal, signal.SIGTERM, signal.getsignal(signal.SIGTERM))
        real_time = time.time
        ticks = itertools.count()
        with mock.patch.object(cr.time, "time", side_effect=lambda: real_time() + 7200 * next(ticks)):
            self.assertEqual(cr.run_job(directory), 0)
        # run_job 把"监督进程"记成了本测试进程自己；删掉这个记录，免得收尾的 _reap 去碰它
        self.assertEqual(int((directory / "supervisor.pid").read_text(encoding="utf-8")), os.getpid())
        (directory / "supervisor.pid").unlink()
        result = json.loads((directory / "result.json").read_text(encoding="utf-8"))
        self.assertFalse(result["timed_out"], result)
        self.assertEqual(result["exit_code"], 0, result)
        self.assertEqual(cr.job_status(job_id)["state"], "done")


class ProcessCleanupTests(JobsTestBase):
    """任务以任何方式结束，都要收掉 Codex 替任务起的进程，包括另立会话的；不能碰别的进程。"""

    def test_timeout_kills_grandchild_in_own_session(self):
        repo = self.repo()
        foreign = self.foreign_sleep()
        os.environ["AI_CREW_CODEX_TIMEOUT"] = "2"
        self.behave(sleep=30, grandchild_sleep=30)
        job_id, grandchild, codex_pid = self.start_with_grandchild(repo)
        out = cr.handle_codex({"job": job_id, "wait_sec": 20})
        self.assertIn("⏱ Codex 超时", out)
        self.wait_for(lambda: not alive(grandchild), "另立会话的孙进程已退出")
        self.wait_for(lambda: not alive(codex_pid), "codex 进程已退出")
        self.assertIsNone(foreign.poll())

    def test_cancel_kills_grandchild_in_own_session(self):
        repo = self.repo()
        foreign = self.foreign_sleep()
        self.behave(sleep=30, grandchild_sleep=30)
        job_id, grandchild, codex_pid = self.start_with_grandchild(repo, mode="write")
        out = cr.handle_codex({"job": job_id, "cancel": True})
        self.assertIn("🛑 已取消", out)
        self.assertFalse(cr.lock_path(repo).exists())
        self.wait_for(lambda: not alive(grandchild), "另立会话的孙进程已退出")
        self.wait_for(lambda: not alive(codex_pid), "codex 进程已退出")
        self.assertIsNone(foreign.poll())

    def test_normal_exit_kills_leftover_grandchild(self):
        repo = self.repo()
        foreign = self.foreign_sleep()
        self.behave(sleep=2, grandchild_sleep=30)
        job_id, grandchild, codex_pid = self.start_with_grandchild(repo)
        self.assertTrue(alive(grandchild))  # 孙进程要睡 30 秒，codex 2 秒后就正常退出
        status = cr.wait_job(job_id, 20)
        self.assertEqual(status["state"], "done")
        self.wait_for(lambda: not alive(grandchild), "任务结束后孙进程已退出")
        records = json.loads((cr.job_dir(job_id) / "descendants.json").read_text(encoding="utf-8"))
        self.assertIn(grandchild, [r["pid"] for r in records])
        self.assertIsNone(foreign.poll())

    def test_cancel_fallback_kills_recorded_descendants_only(self):
        """监督进程不在时，取消凭 descendants.json 收拾；按 (进程号, 启动时间) 认人。"""
        foreign = self.foreign_sleep()
        victim = self.foreign_sleep()
        impostor = self.foreign_sleep()
        table = cr._process_table()
        self.assertIn(victim.pid, table)
        job_id = "cx-20200101-000004-abcdef"
        directory = self.manual_job(job_id, created_ago=0, pids=foreign.pid)
        records = [{"pid": victim.pid, "lstart": table[victim.pid].lstart, "pgid": victim.pid},
                   # 进程号对得上、启动时间对不上：说明进程号已被别的程序复用，不能动
                   {"pid": impostor.pid, "lstart": "Thu Jan  1 00:00:00 2015", "pgid": impostor.pid}]
        (directory / "descendants.json").write_text(json.dumps(records), encoding="utf-8")
        with mock.patch.object(cr, "CANCEL_GRACE_SEC", 0.5):
            status = cr.cancel_job(job_id)
        self.assertEqual(status["state"], "cancelled")
        self.wait_for(lambda: victim.poll() is not None, "记录过的子孙已被结束")
        self.assertEqual(victim.returncode, -signal.SIGTERM)  # 先礼后兵：SIGTERM 就够了
        self.assertIsNone(impostor.poll())
        self.assertIsNone(foreign.poll())


class OrphanedCodexTests(JobsTestBase):
    def test_killed_supervisor_keeps_job_running_until_cancelled(self):
        repo = self.repo()
        self.behave(sleep=30, grandchild_sleep=30)
        job_id, grandchild, codex_pid = self.start_with_grandchild(repo, mode="write")
        supervisor = read_pid(cr.job_dir(job_id) / "supervisor.pid")
        os.kill(supervisor, signal.SIGKILL)
        self.wait_for(lambda: not alive(supervisor), "监督进程已被杀掉")
        self.assertTrue(alive(codex_pid))
        with mock.patch.object(cr, "_STARTUP_GRACE_SEC", 0):  # 排除"刚建好"的宽限期，只靠 codex 还活着判断
            status = cr.job_status(job_id)
            self.assertEqual(status["state"], "running")
            self.assertTrue(status["orphaned"])
            self.assertIn("⚠️ 监督进程已不在，Codex 仍在运行，超时不再自动生效；可以用 cancel=true 结束它。",
                          cr.format_status(status))
            out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 0})
            self.assertTrue(out.startswith("❌"), out)
            self.assertIn(job_id, out)
            out = cr.handle_codex({"job": job_id, "cancel": True})
        self.assertIn("🛑 已取消", out)
        self.assertIn("改动文件（0）：无", out)  # 兜底路径也补拍了收尾快照
        self.wait_for(lambda: not alive(codex_pid), "假命令进程已退出")
        self.wait_for(lambda: not alive(grandchild), "孙进程已退出")
        self.assertFalse(cr.lock_path(repo).exists())
        self.assertEqual(cr.job_status(job_id)["state"], "cancelled")
        self.assertEqual(len(self.calls()), 1)  # 被拒的第二个写入任务没有起进程


class ArgumentTests(JobsTestBase):
    def test_cancel_without_job_rejected_and_starts_nothing(self):
        repo = self.repo()
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "cancel": True})
        self.assertEqual(out, "❌ 取消需要提供 job（任务号）")
        out = cr.handle_review({"cwd": str(repo), "cancel": "TRUE"})
        self.assertEqual(out, "❌ 取消需要提供 job（任务号）")
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.job_dirs(), [])
        self.assertFalse(cr.lock_path(repo).exists())

    def test_cancel_must_be_boolean(self):
        job = "cx-20200101-000000-abcdef"
        for value in ("yes", "1", "", 1, 0, [], {}):
            for handler in (cr.handle_codex, cr.handle_review):
                self.assertEqual(handler({"job": job, "cancel": value}), "❌ cancel 只能是 true 或 false",
                                 (handler.__name__, value))

    def test_cancel_string_false_does_not_cancel(self):
        repo = self.repo()
        self.behave(sleep=3)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 0})
        job_id = self.job_id_of(out)
        out = cr.handle_codex({"job": job_id, "cancel": "False", "wait_sec": 0})
        self.assertIn("⏳ Codex 还在运行", out)
        self.assertEqual(cr.job_status(job_id)["state"], "running")
        out = cr.handle_codex({"job": job_id, "cancel": "TRUE"})
        self.assertIn("🛑 已取消", out)

    def test_job_with_prompt_or_session_rejected(self):
        message = "❌ 带 job 是取已有任务的结果或取消它；要发新任务请去掉 job"
        job = "cx-20200101-000000-abcdef"
        self.assertEqual(cr.handle_codex({"job": job, "prompt": "新任务"}), message)
        self.assertEqual(cr.handle_codex({"job": job, "session": "0199-x", "cancel": True}), message)
        self.assertEqual(cr.handle_review({"job": job, "prompt": "只看并发"}), message)
        self.assertEqual(self.calls(), [])

    def test_job_ignores_other_parameters(self):
        repo = self.repo()
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        job_id = self.job_id_of(out)
        out = cr.handle_codex({"job": job_id, "cwd": "relative", "mode": "bogus", "model": "--x",
                               "effort": "huge", "prompt": "  ", "wait_sec": 5})
        self.assertIn("✅ Codex 完成", out)
        out = cr.handle_review({"job": job_id, "target": "bogus", "ref": "-x"})
        self.assertIn("✅ Codex 完成", out)
        self.assertEqual(len(self.calls()), 1)

    def test_wait_sec_must_be_integer(self):
        repo = self.repo()
        for bad in ("abc", "1.5", 1.5, True, [], {}):
            for handler in (cr.handle_codex, cr.handle_review):
                out = handler({"prompt": "p", "cwd": str(repo), "wait_sec": bad})
                self.assertEqual(out, "❌ wait_sec 必须是 0 到 1500 之间的整数", (handler.__name__, bad))
        self.assertEqual(self.calls(), [])
        self.assertEqual(self.job_dirs(), [])
        self.assertEqual(cr._wait_seconds({"wait_sec": 99999}), 1500.0)
        self.assertEqual(cr._wait_seconds({"wait_sec": -5}), 0.0)
        self.assertEqual(cr._wait_seconds({"wait_sec": 20.0}), 20.0)
        self.assertEqual(cr._wait_seconds({"wait_sec": " 12 "}), 12.0)
        self.assertEqual(cr._wait_seconds({}), float(cr.DEFAULT_WAIT_SEC))

    def test_wait_sec_numeric_string_accepted(self):
        repo = self.repo()
        self.behave(sleep=2)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": "0"})
        self.assertIn("⏳ Codex 还在运行", out)
        job_id = self.job_id_of(out)
        out = cr.handle_codex({"job": job_id, "wait_sec": "20"})
        self.assertIn("✅ Codex 完成", out)


class PidIdentityTests(JobsTestBase):
    def test_reused_pid_is_not_treated_as_running(self):
        foreign = self.foreign_sleep()
        job_id = "cx-20200101-000000-abcdef"
        self.manual_job(job_id, created_ago=60, pids=foreign.pid)
        self.assertEqual(cr.job_status(job_id)["state"], "lost")

    def test_pid_belongs_false_on_permission_error(self):
        directory = self.tmp / "jobs" / "cx-20200101-000002-abcdef"
        # 命令行里带着任务目录的真进程：正常情况下认得
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(directory)])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        self.wait_for(lambda: cr._pid_belongs(proc.pid, directory), "进程被认作任务进程")
        # os.kill(pid, 0) 报 EPERM（别的用户的进程）时必须不认
        with mock.patch.object(cr.os, "kill", side_effect=PermissionError):
            self.assertFalse(cr._pid_belongs(proc.pid, directory))

    def test_lost_job_still_shows_error_text(self):
        foreign = self.foreign_sleep()
        job_id = "cx-20200101-000003-abcdef"
        directory = self.manual_job(job_id, created_ago=60, pids=foreign.pid)
        (directory / "stderr.log").write_text("boom happened\n", encoding="utf-8")
        out = cr.format_status(cr.job_status(job_id))
        self.assertIn("任务中断", out)
        self.assertIn("错误：", out)
        self.assertIn("boom happened", out)

    def test_cancel_never_signals_foreign_process(self):
        foreign = self.foreign_sleep()
        job_id = "cx-20200101-000001-abcdef"
        self.manual_job(job_id, created_ago=0, pids=foreign.pid)
        with mock.patch.object(cr, "CANCEL_GRACE_SEC", 0.5):
            status = cr.cancel_job(job_id)
        self.assertEqual(status["state"], "cancelled")
        time.sleep(0.2)
        self.assertIsNone(foreign.poll())

    def test_pid_belongs_with_c_locale_and_non_ascii_path(self):
        directory = self.tmp / "jobs" / "中文 目录" / "cx-20200101-000005-abcdef"
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", str(directory)])
        self.addCleanup(lambda: (proc.kill(), proc.wait()))
        with mock.patch.dict(os.environ, {"LC_ALL": "C", "LANG": "C", "LC_CTYPE": "C"}):
            self.wait_for(lambda: cr._pid_belongs(proc.pid, directory), "C 区域下仍认得出带中文路径的任务进程",
                          timeout=5)

    def test_lost_job_shows_supervisor_log_tail(self):
        foreign = self.foreign_sleep()
        job_id = "cx-20200101-000010-abcdef"
        directory = self.manual_job(job_id, created_ago=60, pids=foreign.pid)
        lines = [f"第{i}行" for i in range(30)] + ["Traceback: boom"]
        (directory / "supervisor.log").write_text("\n".join(lines) + "\n", encoding="utf-8")
        out = cr.format_status(cr.job_status(job_id))
        self.assertIn("任务中断", out)
        self.assertIn("错误：", out)
        self.assertIn("监督进程日志：", out)
        self.assertIn("Traceback: boom", out)
        self.assertIn("第16行", out)
        self.assertNotIn("第15行", out)  # 只附末尾 15 行

    def test_job_id_collision_never_touches_existing_dir(self):
        repo = self.repo()
        existing = "cx-20200101-000006-abcdef"
        other = cr.jobs_dir() / existing
        other.mkdir(parents=True)
        (other / "marker.txt").write_text("别人的任务", encoding="utf-8")
        fresh = "cx-20200101-000007-abcdef"
        with mock.patch.object(cr, "new_job_id", side_effect=[existing, fresh]):
            out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "read", "wait_sec": 20})
        self.assertIn(f"任务号：{fresh}", out)
        self.assertIn("✅ Codex 完成", out)
        with mock.patch.object(cr, "new_job_id", return_value=existing) as fake_id:
            out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 0})
        self.assertTrue(out.startswith("❌"), out)
        self.assertEqual(fake_id.call_count, 1 + cr._JOB_ID_RETRIES)
        self.assertEqual(sorted(p.name for p in other.iterdir()), ["marker.txt"])
        self.assertFalse(cr.lock_path(repo).exists())
        self.assertEqual(len(self.calls()), 1)


if __name__ == "__main__":
    unittest.main()
