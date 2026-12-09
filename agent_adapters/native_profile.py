"""在专用 CLI 数据目录内原子建立只读配置。"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from agent_types import AdapterError


def ensure_policy(home: Path, relative: str, content: bytes, client: str) -> None:
    path = home / relative
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.parent.resolve().is_relative_to(home.resolve()):
        raise AdapterError(f"{client} 的专用配置路径超出预期目录")
    if not path.exists() and not path.is_symlink():
        # 不覆盖本机已有文件，并让并发派发只能看到完整配置。
        with NamedTemporaryFile(dir=path.parent) as staged:
            staged.write(content)
            staged.flush()
            try:
                os.link(staged.name, path)
            except FileExistsError:
                pass
    if path.is_symlink() or not path.is_file() or path.stat().st_size != len(content) or path.read_bytes() != content:
        raise AdapterError(f"{client} 的 Runner 专用配置不符合只读策略：{path.name}")
