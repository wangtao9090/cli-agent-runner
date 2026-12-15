"""账号探测使用替身 RPC，确保不会创建原生会话、发送推理或暴露凭据。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from helpers import REPO_ROOT
import agent_usage as api
import usage_probes as probes


def sample(percent):
    return probes._codex({"rateLimits": {"primary": {"usedPercent": percent, "windowDurationMins": 300}},
                          "ordinaryUsageAllowed": percent < 100, "accountId": "SENSITIVE"})


class QuotaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def query(self, cli="codex", **opts):
        entry, = api.report(self.root, cli, **opts)["entries"]
        return entry["quota"]

    def test_quota_thresholds_failure_and_recovery(self):
        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe") as provider:
            for amount, state in ((79, "ok"), (80, "warning"), (95, "critical"), (100, "exhausted")):
                provider.return_value = sample(amount)
                result = self.query(refresh=True)
                self.assertEqual(result["status"], state)
                if amount in (80, 95):
                    self.assertIn(str(amount), api.check_policy(self.root, "codex", "read")[0])
            with self.assertRaisesRegex(ValueError, "耗尽"):
                api.check_policy(self.root, "codex", "read")
            provider.side_effect = probes.ProbeError("SENSITIVE")
            result = self.query(refresh=True)
            self.assertEqual(result["status"], "stale")
            self.assertEqual(result["stale_reason"], "refresh_failed")
            self.assertNotIn("windows", result)
            self.assertFalse(api.check_policy(self.root, "codex", "write"))
            provider.side_effect = None
            provider.return_value = sample(0)
            self.assertEqual(self.query(refresh=True)["status"], "ok")
        self.assertNotIn(b"SENSITIVE", (self.root / "usage.sqlite3").read_bytes())

    def test_reset_already_passed_is_advisory_only(self):
        value = sample(100)
        value["windows"][0]["resets_at"] = time.time() - 1
        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe", return_value=value):
            result = self.query(refresh=True)
        self.assertEqual(result["status"], "stale")
        self.assertEqual(result["stale_reason"], "reset_passed")
        self.assertEqual(api.check_policy(self.root, "codex", "read"), [])

    def test_auto_interval_and_remote_scope(self):
        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe", return_value=sample(90)) as provider:
            for second, expected in ((200.1, 1), (250, 1), (260.09, 2)):
                with patch.object(time, "time", return_value=second):
                    api.refresh_due(self.root, enabled_clis=["codex"])
                    self.assertEqual(provider.call_count, expected)
            with patch.object(time, "time", return_value=321):
                self.assertEqual(self.query()["status"], "stale")
            self.assertEqual(len(api.report(self.root, enabled_clis=["codex"])["entries"]), 1)
            with self.assertRaises(ValueError):
                api.report(self.root, "claude", enabled_clis=["codex"])

    def test_manual_refresh_does_not_suppress_scheduled_tick(self):
        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe", return_value=sample(20)) as p:
            with patch.object(time, "time", return_value=1000):
                api.refresh_due(self.root, enabled_clis=["codex"])
            with patch.object(time, "time", return_value=1002):
                self.query(refresh=True)
            with patch.object(time, "time", return_value=1060):
                api.refresh_due(self.root, enabled_clis=["codex"])
            with patch.object(time, "time", return_value=1117):
                api.refresh_due(self.root, enabled_clis=["codex"])
            self.assertEqual(p.call_count, 4)

    def test_concurrent_probe_deduplication(self):
        script = """
import sys, time
from pathlib import Path
import agent_usage as api
root = Path(sys.argv[1])
def probe(cli, **kwargs):
    with (root / "probe-count").open("a") as f:
        f.write("probe\\n")
    time.sleep(.2)
    return {"windows":[],"credits":1}
api.probes.enabled = lambda *args: True
api.probes.probe = probe
api.refresh_due(root, enabled_clis=["codex"])
"""
        processes = [subprocess.Popen([sys.executable, "-B", "-c", script, str(self.root)], cwd=REPO_ROOT)
                     for _ in range(4)]
        for p in processes:
            self.assertEqual(p.wait(timeout=15), 0)
        self.assertEqual((self.root / "probe-count").read_text().splitlines(), ["probe"])

    def test_claude_structured_event_and_expiry(self):
        event = {"type": "rate_limit_event", "rate_limit_info": {
            "rateLimitType": "five_hour", "utilization": 1.0, "status": "rejected", "resetsAt": 1001}}
        (self.root / "events.jsonl").write_text(json.dumps(event))
        with patch.object(time, "time", return_value=1000):
            api.record_attempt(self.root, dict(id="j1", cli="claude"), 1, self.root, None)
            self.assertEqual(self.query("claude")["status"], "exhausted")
        with patch.object(time, "time", return_value=1002):
            api.record_attempt(self.root, dict(id="j1", cli="claude"), 1, self.root, None)
            self.assertEqual(self.query("claude")["observed_at"], 1000)
            self.assertEqual(self.query("claude")["status"], "stale")
        self.assertIsNone(probes.event_quota("claude", {"type": "result", "result": "quota exceeded"}))
        self.assertEqual(self.query("kimi")["status"], "unsupported")

    def test_paid_overage_and_per_model_windows_do_not_block(self):
        self.assertFalse(probes._claude({"rate_limits": {
            "five_hour": {"utilization": 100}, "extra_usage": {"is_enabled": True}}})["exhausted"])
        self.assertFalse(probes._codex({"ordinaryUsageAllowed": False, "rateLimits": {
            "primary": {"usedPercent": 100}, "credits": {"hasCredits": True}}})["exhausted"])
        self.assertFalse(probes._copilot({"quotaSnapshots": {"premium_interactions": {
            "remainingPercentage": 0, "usageAllowedWithExhaustedQuota": True}}})["exhausted"])
        self.assertFalse(probes._claude({"rate_limits": {
            "model_scoped": [{"display_name": "m", "utilization": 100}]}})["exhausted"])

    def test_zero_inference_rpcs(self):
        body = r'''
import json, sys
from pathlib import Path
name = Path(sys.argv[0]).name.split(".")[0]
def send(data):
    value = json.dumps(data).encode()
    if name == "copilot":
        value = ("Content-Length: %d\r\n\r\n" % len(value)).encode() + value
    sys.stdout.buffer.write(value+b"\n")
    sys.stdout.flush()
if name == "copilot":
    assert "--server" in sys.argv and "--stdio" in sys.argv
    size = int(sys.stdin.readline().split(":")[1])
    sys.stdin.readline()
    msg = json.loads(sys.stdin.read(size))
    assert msg["method"] == "account.getQuota" and msg["params"] == {}
    send({"id":1,"result":{"quotaSnapshots":{"premium_interactions":{"remainingPercentage":20}}}})
else:
    for expected in ("initialize", "account/rateLimits/read" if name == "codex" else "get_usage"):
        msg = json.loads(sys.stdin.readline())
        if name == "codex":
            assert msg["method"] == expected
            send({"id":msg["id"],"result":{"rateLimits":{"primary":{"usedPercent":80}}}})
        else:
            assert msg["type"] == "control_request"
            assert msg["request"]["subtype"] == expected
            if expected == "get_usage":
                assert msg["request"]["skip_behaviors"]
            send({"type":"control_response","response":{"subtype":"success","request_id":msg["request_id"],
                                                        "response":{"rate_limits":{"five_hour":{"utilization":80}}}}})
'''
        for cli in ("claude", "codex", "copilot"):
            binary = self.root / cli
            binary.write_text(f"#!{sys.executable}\n" + body)
            binary.chmod(0o700)
            with self.subTest(cli=cli), patch.dict(os.environ, {cli.upper()+"_BIN": str(binary),
                                                               "CLI_AGENT_RUNNER_USAGE_PROBES": "1"}):
                with patch.dict(os.environ, CLI_AGENT_RUNNER_USAGE_PROBES=""):
                    self.assertFalse(probes.enabled(cli))
                self.assertTrue(probes.enabled(cli))
                result = self.query(cli, refresh=True)
                self.assertEqual(result["status"], "warning", result)
                self.assertEqual(result["windows"][0]["remaining_percent"], 20)
        with patch.dict(os.environ, CLI_AGENT_RUNNER_USAGE_PROBES="0"):
            self.assertFalse(probes.enabled("codex", manual=True))

    def test_deepseek_balance_fixed_https_and_no_redirect(self):
        with patch.dict(os.environ, DEEPSEEK_API_KEY="SENSITIVE"), \
                patch.object(probes.http.client, "HTTPSConnection") as connection:
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = json.dumps({"is_available": False, "balance_infos": [
                {"currency": "CNY", "total_balance": "0.00"}, {"currency": "USD", "total_balance": "0"}]})
            value = probes.probe("deepseek")
            self.assertEqual(value["balances"], {"CNY": 0, "USD": 0})
            self.assertTrue(value["exhausted"])
            connection.assert_called_once_with("api.deepseek.com", timeout=18)
            self.assertEqual(connection.return_value.request.call_args.args, ("GET", "/user/balance"))
            self.assertNotIn("SENSITIVE", json.dumps(value))
            response.status = 302
            with self.assertRaises(probes.ProbeError):
                probes.probe("deepseek")
            self.assertEqual(connection.return_value.request.call_count, 2)
