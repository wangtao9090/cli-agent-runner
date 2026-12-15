"""账号探测使用替身 RPC，确保不会创建原生会话、发送推理或暴露凭据。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, call, patch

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

    def test_copilot_reset_marker_and_real_expiry(self):
        def reply(reset, remaining):
            return dict(probes._copilot({"quotaSnapshots": {"premium_interactions": {
                "remainingPercentage": remaining, "entitlementRequests": 500, "usedRequests": 450,
                "resetDate": reset, "usageAllowedWithExhaustedQuota": False,
                "overageAllowedWithExhaustedQuota": False}}}), source=probes.SOURCES["copilot"])

        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe") as provider:
            provider.return_value = reply(998, 10)
            with patch.object(time, "time", return_value=1000):
                result = self.query("copilot", refresh=True)
                self.assertEqual(result["status"], "warning")
                window, = result["windows"]
                self.assertEqual(window["reset_status"], "unreliable")
                self.assertIsNone(window["resets_at"])
                self.assertEqual(window["remaining_percent"], 10)
            with patch.object(time, "time", return_value=1061):
                result = self.query("copilot")
                self.assertEqual(result["stale_reason"], "expired")
                self.assertNotIn("windows", result)
                provider.return_value = reply(1061, 0)
                self.assertEqual(self.query("copilot", refresh=True)["status"], "critical")
                self.assertTrue(api.check_policy(self.root, "copilot", "read"))
            with patch.object(time, "time", return_value=1062):
                provider.return_value = reply(1065, 0)
                self.assertEqual(self.query("copilot", refresh=True)["status"], "exhausted")
            with patch.object(time, "time", return_value=1065):
                self.assertEqual(self.query("copilot")["stale_reason"], "reset_passed")
                self.assertFalse(api.check_policy(self.root, "copilot", "read"))

    def test_antigravity_scopes_validation_and_zero_inference(self):
        data = {"status": "SUCCESS", "response": "PRIVATE", "num_turns": 0, "command": {
            "name": "usage", "data": {"groups": [
                {"name": "First models", "description": "PRIVATE", "buckets": [
                    {"id": "one-weekly", "window": "weekly", "remaining_fraction": .456,
                     "reset_time": "2026-01-01T00:00:00Z"},
                    {"id": "one-5h", "window": "5h", "remaining_fraction": 0}]},
                {"name": "Other models", "buckets": [{"id": "two-5h", "window": "5h", "remaining_fraction": 1},
                    {"id": "invalid", "remaining_fraction": True}, {"id": "invalid", "remaining_fraction": 1.1}]}
            ]}}}
        replies = ["  usage    Show account quota usage", json.dumps(data)]
        with (patch.dict(os.environ, AGY_BIN=sys.executable, CLI_AGENT_RUNNER_USAGE_PROBES=""),
              patch.object(probes._Commands, "run", side_effect=replies) as run):
            self.assertFalse(probes.enabled("antigravity"))
            self.assertTrue(probes.enabled("antigravity", manual=True))
            with patch.object(time, "time", return_value=1000):
                result = self.query("antigravity", refresh=True)
                self.assertEqual(result["status"], "critical", result)
                self.assertTrue(api.check_policy(self.root, "antigravity", "read"))
            self.assertEqual(run.call_args_list, [call("--help"), call("usage", "--json")])
            windows = result["windows"]
            self.assertEqual([w["remaining_percent"] for w in windows], [45.6, 0, 100])
            self.assertEqual([w["window_minutes"] for w in windows], [10080, 300, 300])
            self.assertEqual(windows[0]["resets_at"], 1767225600)
            self.assertEqual(windows[2]["group"], "Other models")
            self.assertNotIn("PRIVATE", json.dumps(result))
            self.assertFalse(result["exhausted"])
        for invalid in (dict(data, status="ERROR"), dict(data, num_turns=1), {"status": "SUCCESS"}):
            with self.assertRaises(probes.ProbeError):
                probes._antigravity(invalid)
        with patch.object(probes._Commands, "run", return_value="models  Show models") as run:
            with self.assertRaises(probes.ProbeError):
                probes.probe("antigravity")
            run.assert_called_once_with("--help")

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

    def test_codex_scope_binds_user_and_workspace_and_never_returns_identity(self):
        def snapshot(user="PRIVATE-user", workspace="PRIVATE-group", primary="PRIVATE-group",
                     origin="https://example.invalid", fail=False):
            cmd = Mock()
            def exchange(args, messages, read):
                self.assertEqual(args, ["app-server", "--stdio"])
                replies = [{"ok": True}, {"rateLimits": {"primary": {"usedPercent": 2}}, "accountId": primary},
                           {"account": {"type": "chatgpt", "email": "PRIVATE@example.invalid"}, "userId": user,
                            "workspaceRouting": {"chatgptAccountId": workspace, "backendOrigin": origin}}]
                for m in messages:
                    self.assertIn(m["method"], ("initialize", "account/rateLimits/read", "account/read"))
                    if m["method"] == "account/read":
                        self.assertIs(m["params"]["refreshToken"], False)
                        if fail:
                            raise probes.ProbeError("不支持获取账号信息")
                    read({"id": m["id"], "result": replies[m["id"] - 1]}, m)
            cmd.exchange.side_effect = exchange
            return probes._read_codex(cmd)
        quota = snapshot()
        self.assertEqual(quota["_scope"], snapshot()["_scope"])
        for other in [snapshot(user="different"), snapshot(origin="other"), snapshot(workspace="w", primary="w")]:
            self.assertNotEqual(quota["_scope"], other["_scope"])
        for other in [snapshot(user=""), snapshot(workspace="different"), snapshot(fail=True), snapshot(primary=None)]:
            self.assertNotIn("_scope", other)
            self.assertEqual(other["windows"][0]["remaining_percent"], 98)
        with patch.object(probes, "enabled", return_value=True), patch.object(probes, "probe", return_value=quota):
            self.query(refresh=True)
        def entry(**kwargs):
            return api.report(self.root, "codex", **kwargs)["entries"][0]
        self.assertNotIn("_scope", json.dumps(entry()))
        first = entry(_scope_nonce="a"*32)["_scope_match"]
        self.assertNotEqual(first, entry(_scope_nonce="b"*32)["_scope_match"])
        self.assertNotIn(b"PRIVATE", (self.root / "usage.sqlite3").read_bytes())
        with patch.object(time, "time", return_value=time.time()+61):
            self.assertNotIn("_scope", json.dumps(entry(_scope_nonce="a"*32)))
        # 不能把上次探测的身份套在后来的无身份任务事件上。
        event = {"method": "account/rateLimits/updated", "params": {"rateLimits": {"primary": {"usedPercent": 8}}}}
        (self.root / "events.jsonl").write_text(json.dumps(event))
        api.record_attempt(self.root, {"cli": "codex", "id": "job"}, 1, self.root, None)
        self.assertNotIn("_scope_match", entry(_scope_nonce="a"*32))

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
