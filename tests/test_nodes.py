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
                       lambda: self.manage("discover"), lambda: self.manage("check", node="test"),
                       lambda: self.manage("register", node="added")):
                with self.assertRaisesRegex(ValueError, "目录版"):
                    fn()
        self.assertEqual(nodes.enabled(self.root), ["test"])
