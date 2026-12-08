"""codex_runner 任务生命周期的测试：后台任务、监督进程、写入锁、取消、超时、结果排版。

全部用假命令（CODEX_BIN 指向 helpers.make_fake_cli 造的脚本），不调用真实的 codex。
每个测试结束时 _reap 会杀掉它留下的所有监督进程、假命令和 sleep 子进程。
"""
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
        """杀掉本测试留下的一切：监督进程、codex 进程组、假命令的 sleep 子进程。"""
        for directory in self.job_dirs():
            for name in ("codex.pid", "supervisor.pid"):
                pid = read_pid(directory / name)
                if pid and cr._pid_belongs(pid, directory):
                    try:
                        os.killpg(pid, signal.SIGKILL)
                    except OSError:
                        pass
        for pid_file in (self.tmp / "bin").glob("child.pid"):
            pid = read_pid(pid_file)
            if pid:
                cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                                     capture_output=True, text=True).stdout.strip()
                if cmd.startswith("sleep "):
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass

    def manual_job(self, job_id, *, created_ago, pids):
        """手工造一个没有结果的任务目录；pids 是写进 supervisor.pid / codex.pid 的进程号。"""
        directory = cr.jobs_dir() / job_id
        directory.mkdir(parents=True)
        job = {"id": job_id, "kind": "exec", "tool": "codex", "cwd": str(self.tmp), "top": None,
               "mode": "read", "sandbox": "read-only", "model": None, "effort": "medium",
               "session": None, "target": None, "ref": None, "argv": [], "has_prompt": True,
               "created_at": time.time() - created_ago, "timeout_sec": 3600}
        (directory / "job.json").write_text(json.dumps(job), encoding="utf-8")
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


class JobEndToEndTests(JobsTestBase):
    def test_read_job_end_to_end(self):
        repo = self.repo()
        self.behave(events=[
            {"type": "thread.started", "thread_id": "0199-test"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "答案"}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}},
        ])
        out = cr.handle_codex({"prompt": "问题", "cwd": str(repo), "wait_sec": 20})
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
        self.assertIn("0199-test", argv)
        self.assertNotIn("-s", argv)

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
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 20})
        self.assertLess(len(out.splitlines()), 80)
        self.assertIn("全文见", out)
        self.assertIn("last_message.txt", out)


class FailureTests(JobsTestBase):
    def test_failed_job_surfaces_error_text(self):
        repo = self.repo()
        self.behave(exit_code=1, last_message=None, events=[{"type": "error", "message": "model not found"}])
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("退出码 1", out)
        self.assertIn("model not found", out)
        self.behave(exit_code=1, last_message=None, stderr="auth expired\n")
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 20})
        self.assertIn("auth expired", out)

    def test_exit_zero_without_message_is_failure(self):
        repo = self.repo()
        self.behave(last_message=None)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 20})
        self.assertIn("❌ Codex 失败", out)
        self.assertIn("没有产出", out)

    def test_write_rejected_for_bad_targets(self):
        plain = self.tmp / "plain"
        plain.mkdir()
        for cwd in (plain, Path.home(), Path("/")):
            out = cr.handle_codex({"prompt": "p", "cwd": str(cwd), "mode": "write", "wait_sec": 5})
            self.assertTrue(out.startswith("❌"), (cwd, out))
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
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo)})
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
        cr.wait_job(first_id, 20)
        self.behave()
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "mode": "write", "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_read_jobs_do_not_take_lock(self):
        repo = self.repo()
        self.behave(sleep=3)
        first = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 0})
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
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 0})
        self.assertIn("⏳ Codex 还在运行", out)
        job_id = self.job_id_of(out)
        out = cr.handle_codex({"job": job_id, "wait_sec": 20})
        self.assertIn("✅ Codex 完成", out)

    def test_timeout_kills_job(self):
        repo = self.repo()
        os.environ["AI_CREW_CODEX_TIMEOUT"] = "1"
        self.behave(sleep=30, child_sleep=30)
        out = cr.handle_codex({"prompt": "p", "cwd": str(repo), "wait_sec": 20})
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


if __name__ == "__main__":
    unittest.main()
