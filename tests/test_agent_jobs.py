"""后台任务覆盖真实监督进程和本地假 CLI。"""
import concurrent.futures
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import make_fake_cli, make_git_repo, read_calls, set_behavior as configure_fake
import agent_runner as runner


def set_behavior(fake, **behavior):
    answer = behavior.pop("last_message", None)
    if answer is not None:
        behavior.setdefault("events", []).extend([
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": answer}},
            {"type": "turn.completed", "usage": behavior.pop("usage", {})},
        ])
    configure_fake(fake, **behavior)


class JobTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.fake = make_fake_cli(self.root / "bin", "codex")
        self.repo = make_git_repo(self.root / "repo with space")
        self.data = self.root / "data"
        env = patch.dict(os.environ, CLI_AGENT_RUNNER_DATA_DIR=str(self.data), CODEX_BIN=str(self.fake))
        env.start()
        self.addCleanup(env.stop)
        self.jobs = []
        self.addCleanup(self.cancel_jobs)

    def cancel_jobs(self):
        for job_id in self.jobs:
            runner.cancel_job(job_id)

    def launch(self, mode=None, session=None, worktree=False, cwd=None, cli="codex"):
        request = runner.resolve_request(cli, "做测试", str(cwd or self.repo), mode, None, None, session)
        job_id = runner.start(request, worktree=worktree)
        self.jobs.append(job_id)
        return job_id

    def until(self, predicate):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.05)
        self.fail("条件等待超时")

    def test_timeout_config_precedence_and_legacy_fallback(self):
        for env, expected in [
            ({}, 3600),
            ({"AI_CREW_TIMEOUT": "23"}, 23),
            ({"CLI_AGENT_RUNNER_TIMEOUT": "", "AI_CREW_TIMEOUT": "23"}, 23),
            ({"CLI_AGENT_RUNNER_TIMEOUT": "17", "AI_CREW_TIMEOUT": "23"}, 17),
            ({"CLI_AGENT_RUNNER_TIMEOUT": "invalid", "AI_CREW_TIMEOUT": "23"}, 3600),
            ({"CLI_AGENT_RUNNER_TIMEOUT": "0"}, 3600),
        ]:
            with self.subTest(env=env), patch.dict(os.environ, env, clear=True):
                self.assertEqual(runner._timeout(), expected)

    def test_legacy_root_is_passed_to_worker_with_canonical_key(self):
        set_behavior(self.fake, events=[{"type": "thread.started", "thread_id": "legacy-env-session"}],
                     last_message="完成")
        with patch.dict(os.environ, AI_CREW_DATA_DIR=str(self.data / ".." / "data")):
            del os.environ["CLI_AGENT_RUNNER_DATA_DIR"]
            with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as launches:
                job = self.launch("read")
            worker_env = next(call.kwargs["env"] for call in launches.call_args_list if "--run-job" in call.args[0])
            self.assertEqual(worker_env.get("CLI_AGENT_RUNNER_DATA_DIR"), str(self.data))
            self.assertNotIn("AI_CREW_DATA_DIR", worker_env)
            self.assertEqual(runner.wait_job(job, 10)["state"], "done")
            self.assertIn("legacy-env-session", json.loads((self.data / "sessions.json").read_text())["codex"])

    def test_resume_and_secret_filter(self):
        secret = "fake-opaque-credential-for-checks"
        answer = f"完成 {secret}\nSTATUS: done"
        set_behavior(self.fake, events=[
            {"type": "thread.started", "thread_id": "session-test", "account": {"email": "hidden@example.invalid"}}],
            last_message=answer, stderr=secret)
        with patch.dict(os.environ, OPENAI_API_KEY=secret):
            job_id = self.launch("read")
            status = runner.wait_job(job_id, 10)
        self.assertEqual(status["state"], "done", status)
        for file in self.data.rglob("*"):
            if file.is_file():
                self.assertNotIn(secret.encode(), file.read_bytes(), file)
                self.assertNotIn(b"hidden@example.invalid", file.read_bytes(), file)
        text = runner.format_status(status)
        self.assertNotIn(secret, text)
        self.assertIn("session-test", text)
        self.assertEqual(runner.resolve_request("codex", "继续", str(self.repo), None, None, None, "session-test").mode, "read")
        for cli, cwd, mode, session in [
            ("claude", self.repo, None, "session-test"), ("codex", self.root, None, "session-test"),
            ("codex", self.repo, "full", "session-test"), ("codex", self.repo, None, "missing")
        ]:
            with self.subTest(cli=cli, cwd=cwd, mode=mode, session=session), self.assertRaises(ValueError):
                runner.resolve_request(cli, "继续", str(cwd), mode, None, None, session)

    def test_resume_requires_reported_session_identity(self):
        original = "original-session"
        set_behavior(self.fake, events=[{"type": "thread.started", "thread_id": original}], last_message="原答复")
        first = runner.wait_job(self.launch("read"), 10)
        self.assertEqual(first["result"]["session_id"], original)

        for native_id in (None, "different-session"):
            with self.subTest(native_id=native_id):
                events = [] if native_id is None else [{"type": "thread.started", "thread_id": native_id}]
                set_behavior(self.fake, events=events, last_message="无法确认归属的答复")
                status = runner.wait_job(self.launch(session=original), 10)
                self.assertEqual(status["state"], "failed")
                self.assertIn("没有返回预期的会话号", status["result"]["error"])
                self.assertIsNone(status["result"]["answer"])
                self.assertIsNone(status["result"]["session_id"])
                self.assertNotIn("会话号：", runner.format_status(status))
                self.assertEqual(set(runner._sessions()["codex"]), {original})

        set_behavior(self.fake, events=[{"type": "thread.started", "thread_id": original}], last_message="续聊完成")
        resumed = runner.wait_job(self.launch(session=original), 10)
        self.assertEqual(resumed["state"], "done")
        self.assertEqual(resumed["result"]["session_id"], original)

    def test_full_git_probe_failure_never_launches_unlocked_job(self):
        fake_git = self.fake.parent / "git"
        fake_git.write_text("#!/bin/sh\necho 'fatal: permission denied' >&2\nexit 128\n")
        fake_git.chmod(0o700)
        with patch.dict(os.environ, PATH=str(fake_git.parent) + os.pathsep + os.environ["PATH"]):
            with self.assertRaisesRegex(ValueError, "Git"):
                self.launch("full")
        self.assertFalse(self.data.exists())
        self.assertFalse(read_calls(self.fake))

    def test_read_succeeds_in_plain_directory(self):
        set_behavior(self.fake, last_message="完成")
        self.assertEqual(runner.wait_job(self.launch("read", cwd=self.root), 10)["state"], "done")

    def test_opaque_tokens_filtered_from_logs_and_results(self):
        secrets = {"accessTokens": ["opaque-access"], "refresh_tokens": {"value": "opaque-refresh"},
                   "customTokenCount": "opaque-custom", "completion_tokens": {"value": "opaque-nested"},
                   "total_tokens": ["opaque-list"], "thinkingTokens": "opaque-thinking"}
        usage = {"input_tokens": 7, "outputTokens": 4, "cachedContentTokenCount": 3, **secrets}
        set_behavior(self.fake, last_message="ok", usage=usage, stderr=json.dumps(secrets))
        status = runner.wait_job(self.launch("read"), 10)
        self.assertEqual(status["result"]["usage"], {"input_tokens": 7, "outputTokens": 4, "cachedContentTokenCount": 3})
        self.assertNotIn("opaque-", runner.format_status(status))
        for file in self.data.rglob("*"):
            if file.is_file():
                self.assertNotIn(b"opaque-", file.read_bytes(), file)
        redactor = runner.Redactor({})
        self.assertNotIn("opaque-", redactor.text('登录错误：refresh_tokens={"r": "opaque-value"}'))
        self.assertEqual(redactor.clean({"input_tokens": 7, "accessTokens": 19}), {})
        self.assertEqual(redactor.clean({"usage": {"input_tokens": True, "output_tokens": -3}}), {"usage": {}})

    def test_timeout_and_cancel_keep_side_effects(self):
        for name, seconds in [("cancelled", "30"), ("timeout", "2")]:
            with self.subTest(name=name), patch.dict(os.environ, CLI_AGENT_RUNNER_TIMEOUT=seconds):
                set_behavior(self.fake, sleep=20, write_files={name: "test"}, last_message="STATUS: done")
                job_id = self.launch()
                self.assertEqual(runner.wait_job(job_id, 0)["state"], "running")
                self.until(lambda: (self.repo / name).exists())
                status = runner.cancel_job(job_id) if name == "cancelled" else runner.wait_job(job_id, 10)
                self.assertEqual(status["state"], name, status)
                self.assertIn(name, status["changed"])
                self.assertEqual(runner.cancel_job(job_id)["state"], name)

    def test_isolated_worktrees_and_resume(self):
        sub = self.repo / "子 dir"
        sub.mkdir()
        (sub / "seed").write_text("committed")
        subprocess.run(["git", "-C", self.repo, "add", "."], check=True)
        subprocess.run(["git", "-C", self.repo, "-c", "commit.gpgsign=false", "-c", "user.name=test",
                        "-c", "user.email=test@example.invalid", "commit", "-qm", "seed"], check=True)
        (sub / "dirty").write_text("local")
        set_behavior(self.fake, sleep=1, last_message="ok", write_files={"../outside-cwd": "done"})
        jobs = [self.launch("write", cwd=sub, worktree=True) for _ in range(2)]
        for job in jobs:
            status = runner.wait_job(job, 15)
            self.assertEqual(status["state"], "done", status)
            metadata = status["job"]
            actual = Path(metadata["cwd"])
            self.assertEqual(actual.name, sub.name)
            self.assertEqual(metadata["branch"], "cli-agent-runner/" + job)
            self.assertTrue((actual / "seed").exists())
            self.assertFalse((actual / "dirty").exists())
            self.assertEqual(status["changed"], ["outside-cwd"])
        self.assertFalse((self.repo / "outside-cwd").exists())
        set_behavior(self.fake, last_message="ok", events=[{"type": "thread.started", "thread_id": "worktree-session"}])
        original = self.launch("write", cwd=sub, worktree=True)
        first = runner.wait_job(original, 10)
        resumed = runner.wait_job(self.launch(session="worktree-session", cwd=sub), 10)
        self.assertEqual(first["job"]["cwd"], resumed["job"]["cwd"])
        self.assertEqual(first["job"]["branch"], resumed["job"]["branch"])

    def test_legacy_job_and_worktree_session_survive_rename(self):
        job = "ag-20261208-123456-123456"
        session = "legacy-session"
        directory = self.data / "jobs" / job
        directory.mkdir(parents=True)
        tree = directory / "worktree"
        legacy_branch = "ai-crew/" + job
        subprocess.run(["git", "-C", self.repo, "worktree", "add", "-b", legacy_branch, tree, "HEAD"],
                       check=True, capture_output=True)
        binding = {"original_cwd": str(self.repo), "cwd": str(tree), "top": str(tree),
                   "branch": legacy_branch, "mode": "write"}
        # 改名前写入的任务记录与会话绑定；查询和续聊都从持久数据入口进入。
        metadata = {**binding, "id": job, "cli": "codex", "display_name": "Codex",
                    "model": None, "effort": None, "created_at": 1}
        result = {"state": "done", "finished_at": 2, "session_id": session, "answer": "旧任务结果", "changed": []}
        (directory / "job.json").write_text(json.dumps(metadata))
        (directory / "result.json").write_text(json.dumps(result))
        (self.data / "sessions.json").write_text(json.dumps({"codex": {session: binding}}))

        previous = runner.job_status(job)
        self.assertIn("旧任务结果", runner.format_status(previous))
        self.assertIn(f"会话号：{session}", runner.format_status(previous))
        previous["job"]["session"] = session
        previous["result"].pop("session_id")
        self.assertNotIn("会话号：", runner.format_status(previous))
        set_behavior(self.fake, events=[{"type": "thread.started", "thread_id": session}], last_message="已续聊")
        resumed = runner.wait_job(self.launch(session=session), 10)
        self.assertEqual(resumed["state"], "done", resumed)
        self.assertEqual({key: resumed["job"][key] for key in binding}, binding)
        argv = read_calls(self.fake)[0]["argv"]
        self.assertIn("resume", argv)
        self.assertIn('sandbox_mode="workspace-write"', argv)

    def test_orphan_without_job_in_argv(self):
        set_behavior(self.fake, sleep=20)
        job = self.launch("full")
        directory = self.data / "jobs" / job
        self.until(lambda: (directory / "cli.json").exists() and read_calls(self.fake))
        self.assertNotIn(str(directory), " ".join(read_calls(self.fake)[0]["argv"]))
        cli_pid = json.loads((directory / "cli.json").read_text())["pid"]
        os.kill(json.loads((directory / "supervisor.json").read_text())["pid"], signal.SIGKILL)
        self.until(lambda: runner.job_status(job).get("orphaned"))
        self.assertEqual(runner.cancel_job(job)["state"], "cancelled")
        self.until(lambda: runner.core._process_table().get(cli_pid) is None)

    def test_reused_pid_and_wrong_pgid_do_not_signal_other_process(self):
        with subprocess.Popen(["sleep", "30"], start_new_session=True) as other:
            try:
                live = runner.identity(other.pid, runner.core._process_table())
                for key, mismatch in (("lstart", "旧的启动时间"), ("pgid", other.pid + 1)):
                    with self.subTest(key=key):
                        job = runner.new_job_id()
                        directory = runner.job_dir(job)
                        directory.mkdir(parents=True)
                        metadata = {"id": job, "cli": "codex", "cwd": str(self.repo), "mode": "read",
                                    "lock": None, "created_at": time.time()}
                        (directory / "job.json").write_text(json.dumps(metadata))
                        stale = {**live, key: mismatch}
                        (directory / "cli.json").write_text(json.dumps(stale))
                        (directory / "descendants.json").write_text(json.dumps([stale]))
                        self.assertEqual(runner.job_status(job)["state"], "lost")
                        runner.cancel_job(job)
                        self.assertIsNone(other.poll())
            finally:
                other.terminate()

    def test_cancel_stopped_supervisor_and_observed_grandchild(self):
        set_behavior(self.fake, grandchild_sleep=25, sleep=25, write_files={"partial": "edited"})
        job = self.launch("write")
        directory = runner.job_dir(job)
        grandchildren = self.fake.parent / "grandchild.pid"
        self.until(lambda: grandchildren.exists() and (directory / "descendants.json").exists())
        grandchild = int(grandchildren.read_text())
        self.until(lambda: any(row["pid"] == grandchild for row in
                               json.loads((directory / "descendants.json").read_text())))
        supervisor = json.loads((directory / "supervisor.json").read_text())
        os.kill(supervisor["pid"], signal.SIGSTOP)
        with patch.object(runner, "CANCEL_GRACE_SEC", .15):
            status = runner.cancel_job(job)
        self.assertEqual(status["state"], "cancelled", status)
        self.assertIn("partial", status["changed"])
        self.until(lambda: runner.core._process_table().get(grandchild) is None)

    def test_normal_exit_reaps_grandchild_in_separate_group(self):
        set_behavior(self.fake, grandchild_sleep=25, sleep=2, last_message="完成")
        job = self.launch("read")
        status = runner.wait_job(job, 12)
        self.assertEqual(status["state"], "done", status)
        grandchild = int((self.fake.parent / "grandchild.pid").read_text())
        self.until(lambda: runner.core._process_table().get(grandchild) is None)

    def test_account_metadata_filtered_from_pretty_json_while_running(self):
        marker = "private-account-marker"
        event = {"type": "thread.started", "thread_id": "pretty-session", "account": {"displayName": marker}}
        set_behavior(self.fake, stdout=json.dumps(event, indent=2) + "\n", sleep=1.5, last_message="完成")
        req = runner.resolve_request("codex", "开始", str(self.repo), "read")
        job = runner.start(req, notices=("调用方旁注",))
        self.jobs.append(job)
        directory = runner.job_dir(job)
        events = directory / "attempt-1" / "events.jsonl"
        self.until(lambda: events.exists() and "pretty-session" in events.read_text())
        self.assertNotIn(marker, events.read_text())
        self.assertIn("调用方旁注", runner.format_status(runner.job_status(job)))
        status = runner.wait_job(job, 10)
        self.assertIn("调用方旁注", runner.format_status(status))
        for path in directory.rglob("*"):
            if path.is_file():
                self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    def test_read_retry_uses_single_deadline_and_preserves_request(self):
        fake = make_fake_cli(self.root / "agy-bin", "agy")
        denied = json.dumps({"status": "SUCCESS", "response": "partial",
                             "denied_actions": [{"action": "command", "display_name": "Bash"}]})
        ok = json.dumps({"status": "SUCCESS", "response": "final answer"})
        for timeout, expect_retry in [("60", False), ("75", True)]:
            with self.subTest(timeout=timeout), patch.dict(os.environ, AGY_BIN=str(fake), CLI_AGENT_RUNNER_TIMEOUT=timeout):
                (fake.parent / "calls.jsonl").unlink(missing_ok=True)
                set_behavior(fake, sequence=[{"stdout": denied}, {"stdout": ok}])
                req = runner.resolve_request("antigravity", "original text", str(self.repo), "read", "model-one", "high")
                job = runner.start(req)
                self.jobs.append(job)
                status = runner.wait_job(job, 10)
                calls = read_calls(fake)
                self.assertEqual(len(calls), 2 if expect_retry else 1)
                if expect_retry:
                    self.assertEqual(status["state"], "done", status)
                    self.assertEqual(calls[0]["cwd"], calls[1]["cwd"])
                    first = calls[0]["argv"]
                    second = calls[1]["argv"]
                    pos = first.index("-p") + 1
                    self.assertEqual(first[:pos] + first[pos+1:], second[:pos] + second[pos+1:])
                    self.assertIn("Bash", second[pos])
                    self.assertTrue(second[pos].startswith(first[pos]))
                else:
                    self.assertEqual(status["state"], "failed", status)
                    self.assertIn("没有自动重试", runner.format_status(status))

    def test_failed_status_and_non_git(self):
        set_behavior(self.fake, exit_code=9, last_message="STATUS: done", stderr="真实错误")
        status = runner.wait_job(self.launch(cwd=self.root), 10)
        self.assertEqual(status["state"], "failed", status)
        self.assertIn("无法统计", runner.format_status(status))
        self.assertIn("真实错误", runner.format_status(status))

    def test_cross_process_lock_and_detached_lifetime(self):
        set_behavior(self.fake, sleep=2, last_message="ok")
        program = ("import sys, agent_runner as r; "
                   "print(r.start(r.resolve_request('codex','测试',sys.argv[1],'write')))")
        def dispatch():
            return subprocess.run([sys.executable, "-c", program, str(self.repo)],
                                  cwd=Path(runner.__file__).parent, capture_output=True, text=True)
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(lambda _: dispatch(), range(2)))
        self.assertEqual(sorted(p.returncode for p in outcomes), [0, 1], outcomes)
        job = next(p.stdout.strip() for p in outcomes if p.returncode == 0)
        self.jobs.append(job)
        self.assertEqual(runner.wait_job(job, 10)["state"], "done")

    def test_worktree_failed_initialization_preserves_preexisting_branch(self):
        job = "ag-20261208-123456-123456"
        branch = "cli-agent-runner/" + job
        subprocess.run(["git", "-C", self.repo, "branch", branch], check=True)
        with patch.object(runner, "new_job_id", return_value=job), self.assertRaises(ValueError):
            self.launch("write", worktree=True)
        subprocess.run(["git", "-C", self.repo, "rev-parse", "--verify", branch], check=True, capture_output=True)
        self.assertFalse((self.data / "jobs" / job).exists())
