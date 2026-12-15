#!/usr/bin/env bash
# 打包 Claude 桌面端可以安装的 CLI Agent Runner MCPB 扩展。
set -euo pipefail
cd "$(dirname "$0")"

if [[ "$#" -gt 1 ]]; then
    printf 'Usage: bash build-mcpb.sh [output-directory]\n' >&2
    exit 2
fi
output_dir=${1:-dist}

archive_name=$(python3 - <<'PY'
import json
import tomllib
from pathlib import Path

manifest = json.loads(Path("mcpb/manifest.json").read_text())
project = tomllib.loads(Path("pyproject.toml").read_text())["project"]
if (manifest["name"], manifest["version"]) != (project["name"], project["version"]):
    raise SystemExit("The MCPB manifest and Python project must have matching names and versions.")
print(f'{manifest["name"]}-{manifest["version"]}.mcpb')
PY
)
output="$output_dir/$archive_name"
if [[ -e "$output" || -L "$output" ]]; then
    printf 'Output already exists: %s. Use a different directory or bump the version.\n' "$output" >&2
    exit 1
fi

mkdir -p build "$output_dir"
build_stage=$(mktemp -d "$PWD/build/mcpb.XXXXXXXX")
trap 'rm -rf "$build_stage"' EXIT
package_dir="$build_stage/package"
mkdir "$package_dir"

python3 stage_mcp_server.py "$package_dir"
cp mcpb/manifest.json "$package_dir/manifest.json"
cp README.md SSH-NODES.md USAGE.md "$package_dir/"

archive="$build_stage/$archive_name"
(cd "$package_dir" && zip -Xqr "$archive" .)
# 即使两个进程同时生成同一个目标，也保留先写出的产物。
mv -n "$archive" "$output"
if [[ -e "$archive" ]]; then
    printf 'Output already exists: %s\n' "$output" >&2
    exit 1
fi
unzip -l "$output"
