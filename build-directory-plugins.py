"""从同一份源码构建 Claude 与 Codex 的目录版插件。"""
from __future__ import annotations

import argparse
import json
import shutil
import tempfile
import tomllib
from pathlib import Path

from stage_mcp_server import ROOT, stage_server

PACKAGING = ROOT / "packaging"
PLUGIN_NAME = "cli-agent-runner"


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def build(destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"输出目录已存在，请选择一个新目录：{destination}")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".directory-plugins-", dir=destination.parent) as temp:
        package = Path(temp) / "plugins"
        for client, manifest_path, mcp_path in (
            ("claude", ".claude-plugin/plugin.json", ".mcp.json"),
            ("codex", "plugin.json", "mcp.json"),
        ):
            target = package / client
            stage_server(target)
            for name in ("README.md", "README.zh-CN.md"):
                shutil.copy2(PACKAGING / name, target / name)
            shutil.copy2(PACKAGING / client / mcp_path, target / mcp_path)
            template = PACKAGING / client / manifest_path
            metadata = json.loads(template.read_text(encoding="utf-8"))
            manifest = target / manifest_path
            manifest.parent.mkdir(parents=True, exist_ok=True)
            write_json(manifest, {**metadata, "version": version})

        catalog = package / ".agents" / "plugins"
        catalog.mkdir(parents=True)
        write_json(catalog / "marketplace.json", {
            "name": "cli-agent-runner-local",
            "interface": {"displayName": "CLI Agent Runner"},
            "plugins": [{
                "name": PLUGIN_NAME,
                "source": {"source": "local", "path": "./codex"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
                "category": "Productivity",
            }],
        })
        package.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?", default=ROOT / "build" / "directory-plugins")
    args = parser.parse_args()
    try:
        build(args.output.absolute())
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
