"""先核对 OpenCode 本地会话，再启动指定会话的续聊。"""
from __future__ import annotations

import json
import os
import subprocess
import sys


def main(session: str, command: list[str]) -> int:
    # --session 找不到旧会话时会创建同号新会话。先确认旧会话可查，丢弃导出内容。
    existing = subprocess.run(
        [command[0], "session", "export", "--standalone", session],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
    )
    if existing.returncode:
        print(json.dumps({"type": "error", "error": "OpenCode 原会话不存在或无法读取，已停止续聊"},
                         ensure_ascii=False), flush=True)
        return 1
    os.execv(command[0], command)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2:]))
