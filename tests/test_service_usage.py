"""分钟刷新和跨节点合并按真实数据目录协调，网络请求使用替身。"""
from pathlib import Path
import json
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

    def test_old_client_claims_quota_tick_new_client_only_fills_missing_inventory(self):
        stamp = self.root / "usage-tick.json"
        stamp.write_text(json.dumps({"time": 11000, "tick": 1000}))
        with (patch.object(service, "time") as clock,
              patch.object(service.agent_probes, "inventory", return_value={}) as scan,
              patch.object(service.agent_nodes, "enabled", return_value=["desk"]),
              patch.object(service.agent_ssh, "call") as ssh, patch.object(agent_usage, "refresh_due") as usage):
            for instant, delay in ((1000, 5), (1005, 55), (1007, 53)):
                stop = threading.Event()
                clock.monotonic.return_value = instant
                clock.time.return_value = instant + 10000
                with patch.object(stop, "wait", side_effect=lambda _: stop.set()) as wait:
                    service.watch(self.root, stop)
                wait.assert_called_once_with(delay)
            scan.assert_called_once()
            usage.assert_not_called()
            ssh.assert_called_once_with(self.root, "desk", "hello", {}, 45)
            self.assertEqual(json.loads(stamp.read_text())["tick"], 1000)

    def test_shutdown_does_not_wait_for_unavailable_ssh_host(self):
        stop = threading.Event()
        connected = threading.Event()
        unblock = threading.Event()
        inventory_done = threading.Event()
        local_inventory = service._local_inventory

        def inventory(*args):
            try:
                return local_inventory(*args)
            finally:
                inventory_done.set()

        def stalled(*args):
            connected.set()
            unblock.wait(5)
        with (patch.object(service.agent_nodes, "enabled", return_value=["slow"]),
              patch.object(service.agent_ssh, "call", side_effect=stalled),
              patch.object(service, "_local_inventory", side_effect=inventory),
              patch.object(service.agent_probes, "inventory", return_value={}),
              patch.object(agent_usage, "refresh_due")):
            thread = threading.Thread(target=service.refresh, args=(self.root, stop))
            thread.start()
            try:
                self.assertTrue(connected.wait(2))
                # 确认本机已释放 inventory.lock，避免 Windows 在异步清理之前删除临时目录。
                self.assertTrue(inventory_done.wait(2))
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

    def test_tick_updates_inventory_after_install_and_removal(self):
        changed = {"codex": {"installed": True, "runnable": True, "auth": "logged_in", "path": "SECRET"}}
        with (patch.object(service.agent_probes, "inventory", side_effect=[{}, changed, {}]) as scan,
              patch.object(agent_usage, "refresh_due") as usage, patch.object(service.agent_ssh, "call") as ssh):
            for expected in ([], ["codex"], []):
                service.refresh(self.root, threading.Event())
                local, = service.inventory(self.root)["nodes"]
                self.assertEqual(local["clis"], expected)
                self.assertNotIn("SECRET", (self.root / "inventory.json").read_text())
                self.assertFalse(local["stale"])
            ssh.assert_not_called()
            self.assertEqual(scan.call_count, 3)
            self.assertEqual(usage.call_count, 3)

    def test_inventory_does_not_contact_disabled_or_unregistered_hosts(self):
        nodes = service.agent_nodes
        for name in ("off", "old", "down"):
            nodes.manage(self.root, action="register", node=name)
        nodes.manage(self.root, action="disable", node="off")
        with (patch.object(service.agent_ssh, "call") as ssh,
              patch.object(service.agent_probes, "inventory", return_value={})):
            nodes.remember(self.root, nodes.get(self.root, "old"), node_id="old-1", hello={"clis": ["codex"]})
            nodes.remember(self.root, nodes.get(self.root, "down"), error="离线")
            entries = service.inventory(self.root, node="all")["nodes"]
            self.assertEqual([i["node"] for i in entries], ["local", "down", "old"])
            self.assertEqual(entries[1]["status"], "unreachable")
            self.assertTrue(entries[2]["stale"])
            self.assertIsNone(entries[2]["inventory"]["codex"]["runnable"])
            for name in ("off", "unregistered"):
                with self.assertRaises(ValueError):
                    service.inventory(self.root, node=name, refresh=True)
            ssh.assert_not_called()

    def test_stale_local_inventory_is_renewed_and_directory_mode_refuses(self):
        path = self.root / "inventory.json"
        path.write_text(json.dumps({"checked_at": 1, "inventory": {"codex": {"installed": True}}}))
        with patch.object(service.agent_probes, "inventory", return_value={}) as scan:
            self.assertEqual(service.inventory(self.root)["nodes"][0]["clis"], [])
            with patch.object(service, "directory_policy", return_value=True):
                with self.assertRaises(ValueError):
                    service.inventory(self.root, node="all", refresh=True)
                with self.assertRaises(ValueError):
                    service.refresh(self.root, threading.Event())
            scan.assert_called_once()
