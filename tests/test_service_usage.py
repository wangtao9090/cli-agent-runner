"""分钟刷新和跨节点合并按真实数据目录协调，网络请求使用替身。"""
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

import agent_service as service
import agent_usage


class ServiceUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_watch_shares_tick_and_deducts_refresh_duration(self):
        self.assertEqual(service.INTERVAL, 60)
        with patch.object(service, "time") as clock, patch.object(service, "refresh") as refresh:
            for instant, count, delay in ((1000, 1, 57), (1010, 1, 50), (1060, 2, 57)):
                clock.monotonic.side_effect = (instant, instant + 3)
                clock.time.return_value = instant + 10000
                stop = threading.Event()
                with patch.object(stop, "wait", side_effect=lambda _: stop.set()) as wait:
                    service.watch(self.root, stop)
                wait.assert_called_once_with(delay)
                self.assertEqual(refresh.call_count, count)

    def test_shutdown_does_not_wait_for_unavailable_ssh_host(self):
        stop = threading.Event()
        connected = threading.Event()
        unblock = threading.Event()
        def stalled(*args):
            connected.set()
            unblock.wait(5)
        with (patch.object(service.agent_nodes, "enabled", return_value=["slow"]),
              patch.object(service.agent_ssh, "call", side_effect=stalled),
              patch.object(agent_usage, "refresh_due")):
            thread = threading.Thread(target=service.refresh, args=(self.root, stop))
            thread.start()
            try:
                self.assertTrue(connected.wait(2))
                stop.set()
                thread.join(2)
                self.assertFalse(thread.is_alive())
            finally:
                unblock.set()
                thread.join()

    def test_one_quota_per_group_but_independent_usage_and_errors(self):
        def report(count, status, stamp):
            return {"entries": [{"cli": "codex", "usage": {"jobs": count}, "account_group": "team",
                                 "quota": {"status": status, "observed_at": stamp}}]}
        def remote(root, name, *args):
            if name == "down":
                raise ValueError("离线")
            return report(1, "ok", 50) if name == "first" else report(2, "stale", 60)
        with (patch.object(service.agent_nodes, "enabled", return_value=["first", "down", "second"]),
              patch.object(service.agent_ssh, "call", side_effect=remote),
              patch.object(agent_usage, "report", return_value=report(3, "ok", 40))):
            result = service.usage(self.root, {"node": "all", "cli": "codex"})
        self.assertEqual(list(result["accounts"]), ["codex/team"])
        self.assertEqual(result["accounts"]["codex/team"]["node"], "first")
        self.assertEqual(result["nodes"]["down"], {"error": "离线"})
        for node, count in (("first", 1), ("second", 2), ("local", 3)):
            entry, = result["nodes"][node]["entries"]
            self.assertNotIn("quota", entry)
            self.assertEqual(entry["quota_ref"], "codex/team")
            self.assertEqual(entry["usage"]["jobs"], count)
