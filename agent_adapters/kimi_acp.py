"""通过 Kimi Code 原生 ACP 运行单个任务回合。"""
from __future__ import annotations

import os
import stat
from collections import Counter
from contextlib import suppress
from pathlib import Path
from typing import TextIO
from uuid import uuid4

if __package__:
    from .acp import AcpClient, AcpError, run_acp, worker_main
else:
    from acp import AcpClient, AcpError, run_acp, worker_main


class KimiClient(AcpClient):
    mode_id = "plan"

    def __init__(self, stdin: TextIO, stdout: TextIO, display_name: str):
        super().__init__(stdin, stdout, display_name)
        self._write_grants: Counter[Path] = Counter()

    def _editable_path(self, value: object) -> Path:
        if self.cwd is None or not isinstance(value, str):
            raise AcpError("Kimi Code ACP 写入缺少有效路径")
        path = Path(value)
        if not path.is_absolute() or path == self.cwd or not path.is_relative_to(self.cwd) or ".." in path.parts:
            raise AcpError("Kimi Code ACP 写入必须位于工作目录内")
        if path.resolve() != path:
            raise AcpError("Kimi Code ACP 写入不接受符号链接")
        relative = path.relative_to(self.cwd)
        protected = {".git", ".kimi-code", ".agents"}
        if any(part.casefold() in protected for part in relative.parts):
            raise AcpError("Kimi Code ACP 不写入 Git 或代理配置路径")
        profile = os.environ.get("KIMI_CODE_HOME")
        if profile and path.is_relative_to(Path(profile).resolve().parent.parent):
            raise AcpError("Kimi Code ACP 不写入 Runner 数据目录")
        return path

    def _write_file(self, params: dict) -> dict:
        target = self._editable_path(params.get("path"))
        if not self._write_grants[target]:
            raise AcpError("Kimi Code ACP 写入缺少此路径的一次性许可")
        self._write_grants[target] -= 1
        content = params.get("content")
        if not isinstance(content, str):
            raise AcpError("Kimi Code ACP 写入只接受文本")
        data = content.encode("utf-8")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(target.anchor, flags)
        try:
            for part in target.parts[1:-1]:
                try:
                    child = os.open(part, flags, dir_fd=parent)
                except FileNotFoundError:
                    with suppress(FileExistsError):
                        os.mkdir(part, mode=0o700, dir_fd=parent)
                    child = os.open(part, flags, dir_fd=parent)
                os.close(parent)
                parent = child
            try:
                existing = os.stat(target.name, dir_fd=parent, follow_symlinks=False)
            except FileNotFoundError:
                mode = 0o600
            else:
                if not stat.S_ISREG(existing.st_mode):
                    raise AcpError("Kimi Code ACP 只写入普通文本文件")
                mode = existing.st_mode & 0o777
            # 在打开的真实目录内创建替换文件，原子落盘且不修改目标的其他硬链接。
            temporary = f".runner-kimi-{uuid4().hex}"
            with os.fdopen(os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=parent), "wb") as stream:
                try:
                    stream.write(data)
                    stream.flush()
                    os.fchmod(stream.fileno(), mode)
                    os.replace(temporary, target.name, src_dir_fd=parent, dst_dir_fd=parent)
                finally:
                    with suppress(FileNotFoundError):
                        os.unlink(temporary, dir_fd=parent)
        finally:
            os.close(parent)
        return {}

    def reply_to_request(self, method: str, params: dict) -> dict:
        write_turn = (self.mode_id == "default" and self.collecting and self.session is not None
                      and params.get("sessionId") == self.session)
        if write_turn and method == "fs/write_text_file":
            try:
                return {"result": self._write_file(params)}
            except (OSError, ValueError, RuntimeError) as exc:
                detail = str(exc) if isinstance(exc, AcpError) else "Kimi Code ACP 无法写入此工作目录文件"
                return {"error": {"code": -32602, "message": detail}}
        if write_turn and method == "session/request_permission":
            tool = params.get("toolCall")
            locations = tool.get("locations") if isinstance(tool, dict) and tool.get("title") in ("Write", "Edit") else None
            if isinstance(locations, list) and len(locations) == 1 and isinstance(locations[0], dict):
                try:
                    target = self._editable_path(locations[0].get("path"))
                except (OSError, ValueError, RuntimeError):
                    pass
                else:
                    options = params.get("options")
                    for option in options if isinstance(options, list) else ():
                        if isinstance(option, dict) and option.get("kind") == "allow_once":
                            value = option.get("optionId")
                            if isinstance(value, str) and value:
                                self._write_grants[target] += 1
                                return {"result": {"outcome": {"outcome": "selected", "optionId": value}}}
        return super().reply_to_request(method, params)

    def prompt(self, text: str) -> dict:
        try:
            return super().prompt(text)
        finally:
            self._write_grants.clear()

    def handle_notification(self, method: str, params: dict) -> None:
        if self.collecting and method == "session/update" and params.get("sessionId") == self.session:
            update = params.get("update")
            if isinstance(update, dict):
                kind = update.get("sessionUpdate")
                if kind == "current_mode_update" and update.get("currentModeId") != self.mode_id:
                    self._mode_changed()
                if kind == "config_option_update":
                    options = update.get("configOptions")
                    if isinstance(options, list) and any(
                        isinstance(row, dict) and row.get("id") == "mode" and row.get("currentValue") != self.mode_id
                        for row in options
                    ):
                        self._mode_changed()
        super().handle_notification(method, params)

    def _mode_changed(self) -> None:
        label = {"plan": "只读 Plan", "default": "逐次审批", "auto": "全权限 Auto"}[self.mode_id]
        raise AcpError(f"Kimi Code ACP 离开了{label}模式")


def run(binary: str, model: str | None, effort: str | None, session: str | None, prompt: str, *,
        mode: str = "read") -> tuple[dict, int]:
    def turn(client: KimiClient) -> dict:
        client.mode_id = {"read": "plan", "write": "default", "full": "auto"}[mode]
        # Auto 以原生文件系统和进程执行；仅受限档要求 CLI 回调客户端。
        capabilities = {} if mode == "full" else {
            "fs": {"readTextFile": True, "writeTextFile": True},
            "terminal": True,
        }
        initialized = client.initialize(capabilities)
        client.open_session(Path.cwd(), session, initialized.get("agentCapabilities") or {})
        client.configure("mode", client.mode_id)
        if model is not None:
            client.configure("model", model)
        if effort is not None:
            client.configure("thinking", effort)
        return client.prompt(prompt)

    return run_acp([binary, "acp"], KimiClient, "Kimi Code", turn)


if __name__ == "__main__":
    raise SystemExit(worker_main(run, __doc__))
