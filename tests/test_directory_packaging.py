"""确认两套目录版插件和 MCPB 使用同一份依赖锁。"""
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from zipfile import ZipFile


ROOT = Path(__file__).resolve().parent.parent
NAME = "cli-agent-runner"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]


class DirectoryPackageTests(unittest.TestCase):
    def test_both_plugins_package_the_locked_read_only_service(self):
        with tempfile.TemporaryDirectory(prefix="runner package ") as temp:
            output = Path(temp) / "plugins"
            subprocess.run(
                [sys.executable, str(ROOT / "build-directory-plugins.py"), str(output)],
                cwd=ROOT, check=True, capture_output=True, text=True,
            )
            for client, manifest_file, mcp_file in (
                ("claude", ".claude-plugin/plugin.json", ".mcp.json"),
                ("codex", "plugin.json", "mcp.json"),
            ):
                with self.subTest(client=client):
                    plugin = output / client
                    for name in ("uv.lock", "pyproject.toml", "server.py", "LICENSE"):
                        self.assertEqual((ROOT / name).read_bytes(), (plugin / name).read_bytes())
                    manifest = json.loads((plugin / manifest_file).read_bytes())
                    self.assertEqual(manifest["version"], VERSION)
                    config = json.loads((plugin / mcp_file).read_bytes())["mcpServers"][NAME]
                    self.assertEqual(config["command"], "uv")
                    self.assertIn("--locked", config["args"])
                    self.assertEqual(config["args"][-1], "--directory-mode")
            catalog = json.loads((output / ".agents/plugins/marketplace.json").read_bytes())
            self.assertEqual(catalog["plugins"][0]["source"]["path"], "./codex")

    def test_mcpb_contains_the_lock_and_keeps_its_ordinary_entry_point(self):
        with tempfile.TemporaryDirectory(prefix="runner MCPB ") as temp:
            subprocess.run(
                ["bash", str(ROOT / "build-mcpb.sh"), temp], cwd=ROOT,
                check=True, capture_output=True, text=True,
            )
            with ZipFile(Path(temp) / f"{NAME}-{VERSION}.mcpb") as archive:
                self.assertEqual(archive.read("uv.lock"), (ROOT / "uv.lock").read_bytes())
                setup = json.loads(archive.read("manifest.json"))["server"]["mcp_config"]
                self.assertIn("--locked", setup["args"])
                self.assertNotIn("--directory-mode", setup["args"])
