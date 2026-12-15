"""节点管理不扫描局域网，未经请求不连接任何主机。"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import helpers
import agent_nodes as nodes


class NodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "state"

    def manage(self, action="list", **params):
        return nodes.manage(self.root, action=action, **params)

    @patch("agent_ssh.call", side_effect=AssertionError("设置选择不应发起 SSH"))
    @patch("agent_nodes._candidates", side_effect=AssertionError("设置选择不应读取 SSH 配置"))
    def test_setup_persists_per_root_without_discovery_or_connections(self, *_):
        first = self.manage("setup")
        self.assertEqual(first["state"], "pending")
        self.assertIsNone(first["choice"])
        self.assertTrue(first["needs_setup"])
        self.assertIn("inventory", first["guidance"])
        self.assertFalse(self.root.exists())
        later = self.manage("setup", choice="later")
        self.assertEqual(nodes.setup(self.root), later)
        self.assertEqual(later["choice"], "later")
        self.assertFalse(later["needs_setup"])
        self.assertFalse(later["completed"])
        self.assertEqual(later["guidance"], "")
        ssh = self.manage("setup", choice="ssh")
        self.assertEqual(self.manage("setup"), ssh)
        self.assertFalse(ssh["completed"])
        self.assertTrue(ssh["needs_setup"])
        self.assertIn("discover", ssh["guidance"])
        self.assertIn("register", ssh["guidance"])
        self.assertIn("禁止自动登记", ssh["guidance"])
        self.assertEqual(self.manage(), {"nodes": []})
        local = nodes.setup(self.root, "local")
        self.assertEqual(local["state"], "local")
        self.assertTrue(local["completed"])
        self.assertFalse(local["needs_setup"])
        self.assertEqual(self.manage("setup"), local)
        self.assertEqual(nodes.setup(self.root.parent / "another-user"), first)

    def test_setup_respects_existing_nodes_without_enabling_or_disabling(self):
        self.manage("register", node="desk")
        self.manage("disable", node="desk")
        original = self.manage()
        for params in ({}, {"choice": "ssh"}, {"choice": "local"}):
            state = self.manage("setup", **params)
            self.assertTrue(state["completed"])
            self.assertEqual(state["state"], "configured")
            self.assertFalse(state["needs_setup"])
            self.assertEqual(self.manage(), original)
        self.manage("remove", node="desk")
        self.assertEqual(self.manage("setup")["choice"], "local")

    def test_invalid_choice_cannot_change_state(self):
        previous = self.manage("setup", choice="local")
        for bad in ("", "on", True, ["ssh"]):
            with self.subTest(choice=bad), self.assertRaises(ValueError):
                self.manage("setup", choice=bad)
        with self.assertRaisesRegex(ValueError, "setup"):
            self.manage("register", node="desk", choice="ssh")
        self.assertEqual(nodes.setup(self.root), previous)
        self.assertEqual(nodes.enabled(self.root), [])

    def test_clean_inventory_requires_known_allowed_installed_cli_and_valid_fields(self):
        good = dict(installed=True, runnable=False, version="0.2.3-alpha.4", supported=True, auth="unavailable")
        raw = {
            "deepseek": {**good, "path": "/sensitive", "user": "private"},
            "codex": dict(installed=True, runnable=1, supported="true", auth={"key": "private"},
                          version="1.2.3 /private"),
            "copilot": {"installed": 1}, "kimi": {"installed": False}, "kiro": {},
            "unknown": good, "claude": good,
        }
        result = nodes.clean_inventory(raw, set(raw) - {"claude"})
        self.assertEqual(result, {"deepseek": good, "codex": dict(installed=True, runnable=None,
                                                                  supported=None, auth="unknown", version=None)})
        self.assertEqual(nodes.clean_inventory([], ["codex"]), {})
        self.assertEqual(nodes.clean_inventory(raw, "codex"), {})
        self.assertEqual(nodes.clean_inventory(raw, None), {})
        self.assertEqual(nodes.clean_inventory(raw, raw.keys())["claude"], good)
        raw["codex"]["version"] = "2.0.1-sensitive"
        self.assertIsNone(nodes.clean_inventory(raw, ["codex"])["codex"]["version"])

    def test_preflight_filters_inventory_without_renewing_it_or_granting_access(self):
        snapshot = self.manage("register", node="desk")
        cli = dict(installed=True, runnable=True, version="1.2.3", auth="logged_in", supported=None)
        report = dict(clis=["codex", "claude", "unknown"], modes=["full"], allow_manage=True,
                      inventory={"codex": {**cli, "secret": "sensitive"}, "claude": cli,
                                 "copilot": cli, "unknown": cli})
        with patch("agent_nodes.time.time", return_value=1000):
            nodes.remember(self.root, snapshot, node_id="desk-1", hello=report)
            item = self.manage()["nodes"][0]
            self.assertEqual(item["health"]["inventory"], {"codex": cli, "claude": cli})
            self.assertEqual(item["health"]["inventory_checked_at"], 1000)
            self.assertEqual(item["modes"], ["read"])
            self.assertFalse(item["allow_manage"])
            self.assertNotIn("sensitive", (self.root / "nodes.json").read_text())
        with patch("agent_nodes.time.time", return_value=1100):
            preflight = {"cli": "codex", "ready": True, "runnable": True, "supported": None, "auth": "logged_in"}
            nodes.remember(self.root, item, node_id="desk-1",
                           hello={"clis": ["codex"], "preflight": {**preflight, "path": "private"}})
            health = nodes.get(self.root, "desk")["health"]
            self.assertEqual(health["preflight"], preflight)
            self.assertEqual(health["checked_at"], 1100)
            self.assertEqual(health["inventory_checked_at"], 1000)
            self.assertEqual(health["inventory"], {"codex": cli})
            self.assertNotIn("claude", (self.root / "nodes.json").read_text())
        with patch("agent_nodes.time.time", return_value=1200):
            nodes.remember(self.root, item, node_id="desk-1", hello={"clis": [], "inventory": {}})
            health = nodes.get(self.root, "desk")["health"]
            self.assertEqual(health["inventory_checked_at"], 1200)
            self.assertEqual(health["inventory"], {})
            self.assertNotIn("preflight", health)

    def test_legacy_health_update_does_not_clobber_inventory_or_expand_access(self):
        item = self.manage("register", node="desk")
        row = {"installed": True, "runnable": True, "path": "PRIVATE"}
        with patch("agent_nodes.time.time", return_value=1000):
            nodes.remember(self.root, item, node_id="old-id", hello={
                "clis": ["codex", "claude"], "inventory": {"codex": row, "claude": row}})
        path = self.root / "nodes.json"
        cache = self.root / "node-inventory.json"
        self.assertNotIn("PRIVATE", cache.read_text())
        records = json.loads(path.read_text())
        records["desk"]["health"] = {"clis": ["codex"], "status": "online", "checked_at": 1021}
        path.write_text(json.dumps(records))
        health = nodes.get(self.root, "desk")["health"]
        self.assertEqual(health["inventory_checked_at"], 1000)
        self.assertEqual(list(health["inventory"]), ["codex"])
        records["desk"]["node_id"] = "other-id"
        path.write_text(json.dumps(records))
        self.assertNotIn("inventory", nodes.get(self.root, "desk")["health"])
        self.manage("remove", node="desk")
        self.assertEqual(json.loads(cache.read_text()), {})

    def test_older_nodes_do_not_invent_inventory_or_freshness(self):
        item = self.manage("register", node="desk")
        nodes.remember(self.root, item, node_id="desk-1", hello={"clis": ["codex"]})
        health = nodes.get(self.root, "desk")["health"]
        self.assertEqual(health["clis"], ["codex"])
        self.assertNotIn("inventory", health)
        self.assertNotIn("inventory_checked_at", health)

    def test_node_file_does_not_publish_unexpected_inventory_fields(self):
        self.manage("register", node="desk")
        path = self.root / "nodes.json"
        records = json.loads(path.read_text())
        records["desk"]["health"].update(
            clis=["codex", "unknown-cli"], inventory_checked_at="not-a-timestamp",
            inventory={"codex": {"installed": True, "account": "private"}, "claude": {"installed": True}})
        path.write_text(json.dumps(records))
        report = self.manage()["nodes"][0]["health"]
        self.assertEqual(report["clis"], ["codex"])
        self.assertNotIn("inventory_checked_at", report)
        self.assertEqual(list(report["inventory"]), ["codex"])
        self.assertNotIn("private", str(report))

    @patch("agent_ssh.call", side_effect=AssertionError("仅登记和列表不应触发 SSH"))
    def test_register_and_toggle(self, _call):
        self.assertEqual(self.manage(), {"nodes": []})
        info = self.manage("register", node="win-1", host="win-pc", runtime="windows")
        self.assertEqual(info["modes"], ["read"])
        self.assertFalse(info["allow_manage"])
        self.assertTrue(info["health"]["stale"])
        self.assertEqual(info["python"], "python")
        self.assertIsNone(info["node_id"])
        self.assertEqual(self.manage()["nodes"], [info])
        self.assertEqual(nodes.enabled(self.root), ["win-1"])
        with self.assertRaisesRegex(ValueError, "已登记"):
            self.manage("register", node="win-1", host="other")
        self.manage("disable", node="win-1")
        self.assertEqual(nodes.enabled(self.root), [])
        with self.assertRaisesRegex(ValueError, "停用"):
            nodes.get(self.root, "win-1")
        self.assertFalse(self.manage(refresh=True)["nodes"][0]["enabled"])
        self.manage("enable", node="win-1")
        self.assertEqual(nodes.get(self.root, "win-1"), info)
        self.assertTrue(self.manage("remove", node="win-1")["removed"])
        self.assertEqual(nodes.enabled(self.root), [])

    def test_registration_validation(self):
        for params in (
            {"node": "LOCAL"}, {"node": "all"}, {"node": "a" * 49}, {"node": "a/b"},
            {"host": "-oClearAllForwardings=no"}, {"host": "foo x"}, {"host": "a@b"},
            {"runtime": "other"}, {"runtime": "wsl"}, {"distro": "Ubuntu"},
            {"runtime": "wsl", "distro": "ABC&XYZ"}, {"runner": "relative"},
            {"python": "/bin/sh"}, {"python": "python3 -c"}, {"python": "/tmp/a\nb/python"},
            {"runner": "/bin/name.py"}, {"runner": "/tmp/../bad"}, {"runner": "/tmp/$(x)"},
            {"runtime": "windows", "runner": r"C:\data\&run"},
            {"runtime": "windows", "python": r"C:\tmp\%PATH%\python.exe"},
            {"runtime": "windows", "runner": r"\\server\share\runner"},
            {"runtime": "windows", "runner": r"C:\proj\..\run"},
            {"modes": []}, {"modes": ["admin"]}, {"allow_manage": "false"},
        ):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.manage("register", **{"node": "test", **params})
        self.assertEqual(self.manage(), {"nodes": []})

    def test_node_file_is_validated_on_every_read(self):
        self.manage("register", node="test")
        path = self.root / "nodes.json"
        records = json.loads(path.read_text())
        records["test"]["host"] = "-tt"
        path.write_text(json.dumps(records))
        with self.assertRaisesRegex(ValueError, "校验失败"):
            nodes.get(self.root, "test")
        with self.assertRaises(ValueError):
            self.manage("register", node="second")
        self.assertEqual(json.loads(path.read_text()), records)

    def test_registration_lock(self):
        names = [f"node{x}" for x in range(12)]
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(lambda n: self.manage("register", node=n), names))
        self.assertEqual(nodes.enabled(self.root), sorted(names))

    def test_discover_only_explicit_aliases_without_executing_config_or_registering(self):
        with patch("agent_nodes.Path.home", return_value=self.root), patch("subprocess.run") as run:
            self.assertEqual(self.manage("discover"), {"candidates": []})
            ssh = self.root / ".ssh"
            ssh.mkdir(parents=True)
            (ssh / "config").write_text(
                'Host "first" dev-* second # ignored\n'
                '  HostName real.example.com\n'
                '  User private\n'
                '  IdentityFile ~/.ssh/private\n'
                'Host=* !hidden\n'
                'Match exec "do not run"\n'
                'hOSt = third first\n'
                'Host "bad syntax\n'
            )
            self.assertEqual(self.manage("discover"), {"candidates": ["first", "second", "third"]})
            self.assertFalse(run.called)
            self.assertEqual(self.manage(), {"nodes": []})

    def test_directory_mode_isolated(self):
        self.manage("register", node="test")
        with patch("agent_nodes.directory_policy", return_value=object()):
            for fn in (lambda: nodes.get(self.root, "test"), lambda: nodes.enabled(self.root),
                       lambda: nodes.setup(self.root), lambda: self.manage("setup", choice="ssh"),
                       lambda: self.manage("discover"), lambda: self.manage("check", node="test"),
                       lambda: self.manage("register", node="added")):
                with self.assertRaisesRegex(ValueError, "目录版"):
                    fn()
        self.assertEqual(nodes.enabled(self.root), ["test"])
