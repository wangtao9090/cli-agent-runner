"""用量端到端、历史回填、脱敏和策略。只运行离线替身。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import REPO_ROOT, make_fake_cli, set_behavior
import agent_runner
import agent_usage as api
import usage_store as store


class UsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.folder = self.root / "attempt-1"
        self.folder.mkdir()

    def entry(self, cli="codex", **kwargs):
        entry, = api.report(self.root, cli, **kwargs)["entries"]
        return entry

    def record(self, cli="codex", job="j1", attempt=1, mode="read", usage=None, events=(), **extra):
        record = dict(id=job, cli=cli, mode=mode, **extra)
        (self.folder / "events.jsonl").write_text("\n".join(map(json.dumps, events)))
        api.record_attempt(self.root, record, attempt, self.folder, usage)

    def test_normalization_and_unknown_coverage(self):
        self.record(usage={"input_tokens": 50, "cached_input_tokens": 30, "output_tokens": 20,
                           "reasoning_output_tokens": 15, "apiKey": 55, "cost_usd": -22},
                    model="model-a", created_at=1700000000, session="session-A")
        self.record(job="j2", usage={"output_tokens": -3, "input_tokens": True}, model="model-b")
        summary = self.entry()["usage"]
        self.assertEqual((summary["jobs"], summary["unknown_attempts"]), (2, 1))
        self.assertEqual(summary["observed_attempts"]["tokens"], 1)
        self.assertEqual(summary["metrics"]["tokens"], 70)
        self.assertEqual(summary["metrics"]["cache_read_tokens"], 30)
        self.assertEqual(summary["metrics"]["reasoning_tokens"], 15)
        self.assertIsNone(summary["metrics"]["cost_usd"])
        self.assertIsNone(self.entry(model="model-b")["usage"]["metrics"]["tokens"])
        self.assertEqual(self.entry(job="j1", session="session-A", since=1700000000,
                                    until="2023-11-15T00:00:00Z")["usage"]["jobs"], 1)
        self.assertEqual(self.entry(job="j1", until=1700000000)["usage"]["jobs"], 0)
        self.assertEqual(self.entry(session="other")["usage"]["jobs"], 0)
        self.assertNotIn(b"session-A", (self.root / store.DB_NAME).read_bytes())

    def test_native_counts_survive_log_redaction(self):
        from agent_job_io import Redactor
        cases = [
            ("copilot", {"type": "assistant.usage", "data": {
                "inputTokens": 15, "outputTokens": 5, "cacheReadTokens": 4,
                "cacheWriteTokens": 3, "authToken": "PRIVATE", "reasoningTokens": "PRIVATE"}}),
            ("opencode", {"type": "step_finish", "part": {"tokens": {
                "input": 8, "output": 5, "cache": {"read": 4, "write": 3, "key": "PRIVATE"},
                "access_token": "PRIVATE", "reasoning": "PRIVATE"}}}),
        ]
        for cli, event in cases:
            with self.subTest(cli=cli):
                line = Redactor({}).line(json.dumps(event).encode())
                self.assertNotIn("PRIVATE", line)
                self.record(cli, job=cli, events=[json.loads(line)])
                counts = self.entry(cli)["usage"]["metrics"]
                self.assertEqual(counts["tokens"], 20)
                self.assertEqual(counts["cache_read_tokens"], 4)
                self.assertEqual(counts["cache_write_tokens"], 3)

    def test_retry_backfill_once_after_restart(self):
        name = "ag-20260101-000000-abcdef"
        job_dir = self.root / "jobs" / name
        (job_dir / "attempt-1").mkdir(parents=True)
        (job_dir / "attempt-2").mkdir()
        (job_dir / "job.json").write_text(json.dumps(dict(id=name, cli="antigravity", created_at=100)))
        (job_dir / "attempt-1" / "events.jsonl").write_text(json.dumps({
            "event": "result", "result": {"usage": {"total_tokens": 40}, "response": "DO_NOT_STORE"},
        }))
        self.assertEqual(self.entry("antigravity")["usage"]["jobs"], 0)
        (job_dir / "result.json").write_text(json.dumps({
            "state": "failed", "attempts": 2, "usage": {"total_tokens": 20}, "answer": "DO_NOT_STORE"}))
        # 正常进程已写入首轮，重试回执写库时进程退出。
        api.record_attempt(self.root, dict(cli="antigravity", id=name), 1, job_dir / "attempt-1", None)
        for _ in range(2):
            summary = self.entry("antigravity")["usage"]
            self.assertEqual((summary["jobs"], summary["attempts"]), (1, 2))
            self.assertEqual(summary["metrics"]["tokens"], 60)
        self.assertNotIn(b"DO_NOT_STORE", (self.root / store.DB_NAME).read_bytes())

    def test_concurrent_processes_are_idempotent(self):
        script = """
import agent_usage, sys
from pathlib import Path
root = Path(sys.argv[1])
for index in range(10):
    agent_usage.record_attempt(root, dict(cli="codex", id=str(index)), 1, root, {"total_tokens": 4})
"""
        processes = [subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root)], cwd=REPO_ROOT)
                     for _ in range(5)]
        for p in processes:
            self.assertEqual(p.wait(timeout=15), 0)
        summary = self.entry()["usage"]
        self.assertEqual((summary["jobs"], summary["attempts"], summary["metrics"]["tokens"]), (10, 10, 40))

    def test_claude_per_model_and_cost(self):
        event = {"type": "result", "total_cost_usd": .0032,
                 "usage": {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 20,
                           "cache_read_input_tokens": 35, "account_id": "NO_PRIVATE_DATA"},
                 "modelUsage": {"m-one": {"inputTokens": 6, "outputTokens": 2, "costUSD": .002},
                                "m-two": {"inputTokens": 4, "outputTokens": 3, "costUSD": .0012}}}
        self.record("claude", events=[event])
        self.assertEqual(self.entry("claude")["usage"]["metrics"]["tokens"], 70)
        self.assertEqual(self.entry("claude")["usage"]["metrics"]["cost_usd"], .0032)
        self.assertEqual(self.entry("claude", model="m-one")["usage"]["metrics"]["cost_usd"], .002)
        self.assertNotIn(b"NO_PRIVATE_DATA", (self.root / store.DB_NAME).read_bytes())

    def test_step_cost_and_premium_requests_are_distinct(self):
        self.record("opencode", events=[{"type": "step_finish", "part": {"cost": .01, "tokens": {
            "input": 2, "output": 4, "cache": {"read": 7, "write": 3}, "reasoning": 2}}}] * 2)
        row = self.entry("opencode")["usage"]["metrics"]
        self.assertEqual((row["tokens"], row["cache_read_tokens"], row["cost_usd"]), (36, 14, .02))
        self.record("copilot", events=[{"type": "result", "usage": {
            "totalPremiumRequestCost": 1.5, "totalNanoAiu": 350000000}}])
        row = self.entry("copilot")["usage"]["metrics"]
        self.assertEqual((row["requests"], row["ai_credits"]), (1.5, .35))
        self.assertIsNone(row["cost_usd"])
        self.assertIsNone(row["tokens"])

    def test_structured_errors_are_signals_never_account_wide(self):
        self.record("opencode", job="j1", events=[{"type": "error", "error": {"data": {"statusCode": 429}}}] * 2)
        self.record("opencode", job="j2", events=[{"type": "error", "error": {"code": "insufficient_quota"}}])
        self.record("opencode", job="j3", events=[{"type": "text", "text": "quota_exceeded"}])
        entry = self.entry("opencode")
        self.assertEqual(entry["usage"]["limit_signals"], {"rate_limited": 1, "quota_rejected": 1})
        self.assertEqual(entry["usage"]["unknown_attempts"], 3)
        self.assertEqual(entry["quota"]["status"], "unsupported")
        self.assertFalse(api.check_policy(self.root, "opencode", "full"))

    def test_cancelled_real_worker_still_accounts_observed_usage(self):
        binary = make_fake_cli(self.root / "bin", "codex")
        set_behavior(binary, events=[{"type": "turn.completed", "usage": {"input_tokens": 7, "output_tokens": 3}}],
                     sleep=20)
        with patch.dict(os.environ, CODEX_BIN=str(binary), CLI_AGENT_RUNNER_DATA_DIR=str(self.root)):
            request = agent_runner.resolve_request("codex", "测试", str(self.root), "read")
            job = agent_runner.start(request)
            try:
                path = agent_runner.job_dir(job) / "attempt-1" / "events.jsonl"
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if path.exists() and "turn.completed" in path.read_text():
                        break
                    time.sleep(.05)
            finally:
                status = agent_runner.cancel_job(job)
        self.assertEqual(status["state"], "cancelled")
        self.assertEqual(self.entry(job=job)["usage"]["metrics"]["tokens"], 10)

    def test_management_and_utc_budget_boundaries(self):
        params = dict(metric="tokens", limit=100, window="month")
        api.manage(self.root, "codex", action="set_budget", **params)
        self.record(usage={"total_tokens": 100}, created_at=2)
        self.assertEqual(api.check_policy(self.root, "codex", "read"), [])
        self.record(job="j2", usage={"total_tokens": 80})
        self.assertTrue(api.check_policy(self.root, "codex", "read"))
        self.record(job="j3", usage={"total_tokens": 20})
        with self.assertRaisesRegex(ValueError, "预算"):
            api.check_policy(self.root, "codex", "full")
        api.manage(self.root, "codex", action="pause")
        api.manage(self.root, "codex", action="resume")
        with self.assertRaisesRegex(ValueError, "预算"):
            api.check_policy(self.root, "codex", "read")
        api.manage(self.root, "codex", action="clear_budget")
        self.assertFalse(api.check_policy(self.root, "codex", "read"))

    def test_profile_specific_and_global_policies(self):
        self.record("kimi", usage={"inputTokens": 4, "outputTokens": 1})
        self.record("kimi", mode="write", usage={"total_tokens": 30})
        self.assertEqual(self.entry("kimi", profile="read")["usage"]["metrics"]["tokens"], 5)
        self.assertEqual(self.entry("kimi")["usage"]["metrics"]["tokens"], 35)
        api.manage(self.root, "kimi", action="pause", profile="read")
        self.assertFalse(api.check_policy(self.root, "kimi", "write"))
        api.manage(self.root, "kimi", action="pause")
        with self.assertRaises(ValueError):
            api.check_policy(self.root, "kimi", "full")
        api.manage(self.root, "kimi", action="resume")
        with self.assertRaises(ValueError):
            api.check_policy(self.root, "kimi", "read")
        with self.assertRaises(ValueError):
            api.manage(self.root, "grok", action="pause", profile="write")
        with self.assertRaises(ValueError):
            api.manage(self.root, "kimi", action="pause", profile="default")

    def test_bad_filters_and_directory_mode(self):
        for args in (dict(since=3, until=3), dict(since="bad"), dict(profile="write")):
            with self.assertRaises(ValueError):
                self.entry(**args)
        for value in (0, -1, True, float("nan"), float("inf"), 1.5):
            with self.assertRaises(ValueError):
                api.manage(self.root, "codex", action="set_budget", metric="jobs", limit=value)
        with patch.object(api, "directory_policy", return_value=True), patch.object(api, "_refresh") as refresh:
            with self.assertRaises(ValueError):
                self.entry(refresh=True)
            api.refresh_due(self.root)
            refresh.assert_not_called()
        self.assertFalse((self.root / store.DB_NAME).exists())
