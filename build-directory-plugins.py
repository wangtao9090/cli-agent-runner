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
MARKETPLACE_NAME = "cli-agent-runner-local"
REPOSITORY = "wangtao9090/cli-agent-runner"
GUIDES = ("README.md", "README.zh-CN.md", "PRIVACY.md", "HOSTS.md", "HOSTS.zh-CN.md")


def write_json(path: Path, data: dict) -> None:
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def write_install_guide(package: Path, version: str) -> None:
    tag = f"plugins-v{version}"
    (package / "README.md").write_text(f"""# CLI Agent Runner plugins

Version `{version}` · [中文安装说明](claude/README.zh-CN.md) · [Source](https://github.com/{REPOSITORY})

These plugins run on macOS and require `uv` and Python 3.11 or later.
They dispatch read-only tasks to the local CLIs you enable.
Follow the setup guide after installation to select a CLI.

## Claude Code

```sh
claude plugin marketplace add '{REPOSITORY}#{tag}'
claude plugin install {PLUGIN_NAME}@{MARKETPLACE_NAME}
```

[Setup and examples](claude/README.md) · [Privacy](claude/PRIVACY.md)

## Codex

```sh
codex plugin marketplace add {REPOSITORY} --ref {tag}
codex plugin add {PLUGIN_NAME}@{MARKETPLACE_NAME}
```

[Setup and examples](codex/README.md) · [Privacy](codex/PRIVACY.md)

## Other local MCP hosts

Clone this version and point your host at the `stdio/` directory.

```sh
git clone --branch {tag} --depth 1 https://github.com/{REPOSITORY}.git cli-agent-runner-mcp
```

[Host setup](stdio/HOSTS.md) · [其他宿主安装说明](stdio/HOSTS.zh-CN.md)
""", encoding="utf-8")


def build(destination: Path) -> None:
    if destination.exists() or destination.is_symlink():
        raise ValueError(f"输出目录已存在，请选择一个新目录：{destination}")
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".directory-plugins-", dir=destination.parent) as temp:
        package = Path(temp) / "plugins"
        for client in ("claude", "codex", "stdio"):
            target = package / client
            stage_server(target)
            for name in GUIDES:
                shutil.copy2(PACKAGING / name, target / name)

        for client, manifest_path, mcp_path in (
            ("claude", ".claude-plugin/plugin.json", ".mcp.json"),
            ("codex", "plugin.json", "mcp.json"),
        ):
            target = package / client
            shutil.copy2(PACKAGING / client / mcp_path, target / mcp_path)
            template = PACKAGING / client / manifest_path
            metadata = json.loads(template.read_text(encoding="utf-8"))
            manifest = target / manifest_path
            manifest.parent.mkdir(parents=True, exist_ok=True)
            write_json(manifest, {**metadata, "version": version})

        shutil.copy2(PACKAGING / "claude" / "icon.png", package / "claude" / ".claude-plugin" / "icon.png")
        claude_catalog = package / ".claude-plugin"
        claude_catalog.mkdir()
        write_json(claude_catalog / "marketplace.json", {
            "name": MARKETPLACE_NAME,
            "description": "CLI Agent Runner's read-only Claude Code plugin.",
            "owner": {"name": "wangtao9090", "url": "https://github.com/wangtao9090"},
            "plugins": [{"name": PLUGIN_NAME, "source": "./claude", "version": version}],
        })

        catalog = package / ".agents" / "plugins"
        catalog.mkdir(parents=True)
        write_json(catalog / "marketplace.json", {
            "name": MARKETPLACE_NAME,
            "interface": {"displayName": "CLI Agent Runner"},
            "plugins": [{
                "name": PLUGIN_NAME,
                "source": {"source": "local", "path": "./codex"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_USE"},
                "category": "Productivity",
            }],
        })
        write_install_guide(package, version)
        package.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, nargs="?", default=ROOT / "build" / "directory-plugins")
    args = parser.parse_args()
    try:
        build(args.output.absolute())
    except ValueError as exc:
        parser.exit(1, f"{exc}\n")
