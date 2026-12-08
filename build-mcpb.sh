#!/usr/bin/env bash
# 打包 Claude 桌面端可以安装的 AI Crew MCPB 扩展。
set -euo pipefail
cd "$(dirname "$0")"

mkdir -p build dist
build_stage=$(mktemp -d "$PWD/build/mcpb.XXXXXXXX")
trap 'rm -rf "$build_stage"' EXIT
package_dir="$build_stage/package"
mkdir -p "$package_dir/agent_adapters"

cp mcpb/manifest.json "$package_dir/manifest.json"
cp README.md requirements.txt server.py cli_env.py     agent_types.py agent_runner.py agent_job_io.py agent_catalog.py agent_probes.py     agent_runtime.py "$package_dir/"
cp agent_adapters/*.py "$package_dir/agent_adapters/"

version=$(python3 - "$package_dir" <<'PY'
import json
import sys
from pathlib import Path

root = Path(sys.argv[1])
manifest = json.loads((root / "manifest.json").read_text())
dependencies = [
    line.strip() for line in (root / "requirements.txt").read_text().splitlines()
    if line.strip() and not line.lstrip().startswith("#")
]
version = manifest["version"]
(root / "pyproject.toml").write_text(
    f'[project]\nname = "ai-crew"\nversion = {json.dumps(version)}\n'
    f'requires-python = ">=3.11"\ndependencies = {json.dumps(dependencies)}\n',
    encoding="utf-8",
)
print(version)
PY
)
archive="$build_stage/ai-crew-$version.mcpb"
(cd "$package_dir" && zip -qr "$archive" .)
mv "$archive" "dist/ai-crew-$version.mcpb"
unzip -l "dist/ai-crew-$version.mcpb"
