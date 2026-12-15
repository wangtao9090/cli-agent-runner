"""确认目录版插件、通用 stdio 包和 MCPB 使用同一份依赖锁。"""
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
from zipfile import ZipFile

from stage_mcp_server import ADAPTERS, SERVER_FILES


ROOT = Path(__file__).resolve().parent.parent
NAME = "cli-agent-runner"
VERSION = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
NEW_ADAPTERS = ("acp", "deepseek", "grok", "kimi", "kimi_acp", "kiro", "kiro_acp", "native_profile", "opencode", "opencode_resume", "qwen", "trae")


class DirectoryPackageTests(unittest.TestCase):
    def test_user_configuration_never_enters_packages(self):
        # 在隔离的源码副本中模拟用户把数据根设到了仓库内。禁止读取真实 SSH 配置。
        with tempfile.TemporaryDirectory(prefix="runner privacy ") as temp:
            repo = Path(temp) / "repo"
            repo.mkdir()
            for name in (*SERVER_FILES, "stage_mcp_server.py", "build-mcpb.sh", "build-directory-plugins.py",
                         "README.md", "SSH-NODES.md", "USAGE.md", ".gitignore"):
                shutil.copyfile(ROOT / name, repo / name)
            for folder in ("agent_adapters", "packaging", "mcpb"):
                shutil.copytree(ROOT / folder, repo / folder, ignore=shutil.ignore_patterns("__pycache__"))
            marker = "private-environment-7e4d9036"
            private = ["nodes.json", "node-id", "node-setup.json", "inventory.json", "node-inventory.json",
                       "remote-policy.json", "settings.json",
                       "usage.sqlite3", "usage.sqlite3-wal", ".inventory.json.random.tmp", ".node-id.random.tmp",
                       "sessions.json", "catalog.json", "jobs/job.json",
                       "dispatch/receipt.json", "outbound/request.json", "profiles/cli/settings.json"]
            for name in private:
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(marker)
            env = {**os.environ, "CLI_AGENT_RUNNER_DATA_DIR": str(repo), "CODEX_BIN": marker}
            def run(*args):
                return subprocess.run(args, cwd=repo, env=env, capture_output=True, text=True, check=True)
            run("git", "init", "-q")
            self.assertEqual(set(run("git", "check-ignore", "--", *private).stdout.splitlines()), set(private))
            run("bash", "build-mcpb.sh")
            run(sys.executable, "build-directory-plugins.py", "build/plugins")
            with ZipFile(repo / "dist" / f"{NAME}-{VERSION}.mcpb") as archive:
                expected = {*SERVER_FILES, "manifest.json", "README.md", "USAGE.md", "SSH-NODES.md",
                            *(f"agent_adapters/{m}.py" for m in ADAPTERS)}
                self.assertEqual({e.filename for e in archive.infolist() if not e.is_dir()}, expected)
                for info in archive.infolist():
                    self.assertNotIn(marker.encode(), archive.read(info))
                    self.assertEqual(info.extra, b"")
            for path in (repo / "build/plugins").rglob("*"):
                if path.is_file():
                    self.assertNotIn(marker.encode(), path.read_bytes())
                    self.assertNotIn(path.name, private)

    def test_all_directory_packages_share_the_same_service(self):
        with tempfile.TemporaryDirectory(prefix="runner package ") as temp:
            output = Path(temp) / "plugins"
            subprocess.run(
                [sys.executable, str(ROOT / "build-directory-plugins.py"), str(output)],
                cwd=ROOT, check=True, capture_output=True, text=True,
            )
            for client in ("claude", "codex", "stdio"):
                with self.subTest(client=client):
                    plugin = output / client
                    self.assertFalse((plugin / "README.zh-CN.md").exists())
                    for name in ("uv.lock", "pyproject.toml", "server.py", "LICENSE"):
                        self.assertEqual((ROOT / name).read_bytes(), (plugin / name).read_bytes())
                    for name in NEW_ADAPTERS:
                        path = Path("agent_adapters") / f"{name}.py"
                        self.assertEqual((ROOT / path).read_bytes(), (plugin / path).read_bytes())
                    self.assertFalse((plugin / "HOSTS.zh-CN.md").exists())
                    for name in ("README.md", "PRIVACY.md", "HOSTS.md"):
                        self.assertEqual((ROOT / "packaging" / name).read_bytes(), (plugin / name).read_bytes())

            for client, manifest_file, mcp_file in (
                ("claude", ".claude-plugin/plugin.json", ".mcp.json"),
                ("codex", "plugin.json", "mcp.json"),
            ):
                with self.subTest(client=client):
                    plugin = output / client
                    manifest = json.loads((plugin / manifest_file).read_bytes())
                    self.assertEqual(manifest["version"], VERSION)
                    config = json.loads((plugin / mcp_file).read_bytes())["mcpServers"][NAME]
                    self.assertEqual(config["command"], "uv")
                    if client == "claude":
                        self.assertEqual(config["args"], [
                            "run", "--directory", "${CLAUDE_PLUGIN_ROOT}",
                            "--project", "${CLAUDE_PLUGIN_ROOT}", "--frozen", "--isolated",
                            "--no-dev", "--no-build", "--no-config", "--no-python-downloads",
                            "${CLAUDE_PLUGIN_ROOT}/server.py", "--directory-mode",
                        ])
                    else:
                        self.assertIn("--locked", config["args"])
                    self.assertEqual(config["args"][-1], "--directory-mode")
            catalog = json.loads((output / ".agents/plugins/marketplace.json").read_bytes())
            self.assertEqual(catalog["plugins"][0]["source"]["path"], "./codex")
            claude_catalog = json.loads((output / ".claude-plugin/marketplace.json").read_bytes())
            self.assertEqual(claude_catalog["name"], catalog["name"])
            self.assertEqual(claude_catalog["plugins"], [
                {"name": NAME, "source": "./claude", "version": VERSION},
            ])
            claude_manifest = json.loads((output / "claude/.claude-plugin/plugin.json").read_bytes())
            icon = output / "claude" / claude_manifest["icon"]
            self.assertEqual(icon, output / "claude/.claude-plugin/icon.png")
            self.assertEqual(icon.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")
            guide = (output / "README.md").read_text(encoding="utf-8")
            self.assertIn(f"plugins-v{VERSION}", guide)
            self.assertIn("stdio/HOSTS.md", guide)

    def test_mcpb_contains_the_lock_and_keeps_its_ordinary_entry_point(self):
        with tempfile.TemporaryDirectory(prefix="runner MCPB ") as temp:
            subprocess.run(
                ["bash", str(ROOT / "build-mcpb.sh"), temp], cwd=ROOT,
                check=True, capture_output=True, text=True,
            )
            with ZipFile(Path(temp) / f"{NAME}-{VERSION}.mcpb") as archive:
                self.assertEqual(archive.read("uv.lock"), (ROOT / "uv.lock").read_bytes())
                for name in ("README.md", "SSH-NODES.md", "USAGE.md", "agent_service.py", "agent_remote.py",
                             "agent_nodes.py", "agent_ssh.py", "agent_windows.py", "agent_locks.py",
                             "agent_usage.py", "usage_probes.py", "usage_store.py"):
                    self.assertEqual(archive.read(name), (ROOT / name).read_bytes())
                self.assertNotIn("README.zh-CN.md", archive.namelist())
                for name in NEW_ADAPTERS:
                    path = f"agent_adapters/{name}.py"
                    self.assertEqual(archive.read(path), (ROOT / path).read_bytes())
                manifest = json.loads(archive.read("manifest.json"))
                self.assertEqual({t["name"] for t in manifest["tools"]},
                                 {"agent", "agent_models", "agent_usage", "agent_manage", "agent_nodes"})
                setup = manifest["server"]["mcp_config"]
                self.assertIn("--locked", setup["args"])
                self.assertNotIn("--directory-mode", setup["args"])
