"""在监督进程内处理单个 ACP 回合。"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Callable, TextIO


_MAX_FILE_BYTES = 1024 * 1024
_MAX_LINE_BYTES = 16 * 1024 * 1024


class AcpError(ValueError):
    """没有完成可用的 ACP 回合。"""


class AcpClient:
    def __init__(self, stdin: TextIO, stdout: TextIO, display_name: str):
        self.stdin = stdin
        self.stdout = stdout
        self.display_name = display_name
        self.cwd: Path | None = None
        self.session: str | None = None
        self.answer: list[str] = []
        self.collecting = False
        self._request_id = 0

    def _send(self, message: dict) -> None:
        self.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        self.stdin.flush()

    def initialize(self, client_capabilities: dict | None = None) -> dict:
        result = self.call("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "CLI Agent Runner", "version": "1"},
            "clientCapabilities": client_capabilities or {},
        })
        if result.get("protocolVersion") != 1:
            raise AcpError(f"{self.display_name} 未协商到支持的 ACP 协议版本")
        return result

    def open_session(self, cwd: str | Path, session: str | None, capabilities: dict, *, metadata: dict | None = None) -> dict:
        self.cwd = Path(cwd).resolve()
        params = {"cwd": str(self.cwd), "mcpServers": []}
        if metadata is not None:
            params["_meta"] = metadata
        if session is not None:
            if not isinstance(capabilities, dict) or capabilities.get("loadSession") is not True:
                raise AcpError(f"当前 {self.display_name} ACP 不支持按会话号续聊")
            self.session = session
            opened = self.call("session/load", {**params, "sessionId": session})
        else:
            opened = self.call("session/new", params)
        opened_id = opened.get("sessionId", session)
        if not isinstance(opened_id, str) or not opened_id or session is not None and opened_id != session:
            raise AcpError(f"{self.display_name} ACP 未返回预期的会话号")
        self.session = opened_id
        return opened

    def workspace_path(self, value: object) -> Path:
        if self.cwd is None or not isinstance(value, str) or not Path(value).is_absolute():
            raise AcpError("ACP 读取路径必须是工作目录内的绝对路径")
        file_path = Path(value).resolve(strict=True)
        if not file_path.is_relative_to(self.cwd):
            raise AcpError("ACP 读取路径超出工作目录")
        return file_path

    def _read_file(self, params: dict) -> dict:
        file_path = self.workspace_path(params.get("path"))
        line = params.get("line")
        limit = params.get("limit")
        if any(value is not None and (type(value) is not int or value < 1) for value in (line, limit)):
            raise AcpError("ACP 读取范围无效")
        # 从根逐级打开已解析的路径，避免检查后父目录被换成符号链接。
        directory_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        parent = os.open(file_path.anchor, directory_flags)
        try:
            for part in file_path.parts[1:-1]:
                child = os.open(part, directory_flags, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(file_path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise AcpError("ACP 只读取普通文本文件")
            data = stream.read(_MAX_FILE_BYTES + 1)
        if len(data) > _MAX_FILE_BYTES:
            raise AcpError("ACP 文本超过读取上限")
        text = data.decode("utf-8")
        if line is not None or limit is not None:
            start = (line or 1) - 1
            end = None if limit is None else start + limit
            text = "".join(text.splitlines(keepends=True)[start:end])
        return {"content": text}

    def reply_to_request(self, method: str, params: dict) -> dict:
        current_turn = self.collecting and self.session is not None and params.get("sessionId") == self.session
        if method == "fs/read_text_file" and current_turn:
            try:
                return {"result": self._read_file(params)}
            except (OSError, RuntimeError, UnicodeError, ValueError) as exc:
                detail = str(exc) if isinstance(exc, AcpError) else "ACP 无法读取此工作目录文件"
                return {"error": {"code": -32602, "message": detail}}
        if method == "session/request_permission":
            return {"result": {"outcome": {"outcome": "cancelled"}}}
        # 告知远端不提供写文件、终端和其他需要执行的调用。
        return {"error": {"code": -32601, "message": "CLI Agent Runner read mode does not offer this callback"}}

    def handle_notification(self, method: str, params: dict) -> None:
        if method != "session/update" or self.session is None or params.get("sessionId") != self.session:
            return
        update = params.get("update")
        if self.collecting and isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content")
            if isinstance(content, dict) and content.get("type") == "text" and isinstance(content.get("text"), str):
                self.answer.append(content["text"])

    def call(self, method: str, params: dict, *, collect_answer: bool = False) -> dict:
        self._request_id += 1
        ident = self._request_id
        self.collecting = collect_answer
        try:
            self._send({"id": ident, "method": method, "params": params})
            while line := self.stdout.readline(_MAX_LINE_BYTES + 1):
                if len(line) > _MAX_LINE_BYTES:
                    raise AcpError(f"{self.display_name} ACP 应答超过大小限制")
                try:
                    message = json.loads(line)
                except ValueError:
                    raise AcpError(f"{self.display_name} ACP 返回了无效 JSON") from None
                if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                    raise AcpError(f"{self.display_name} ACP 返回了无效消息")
                if "method" in message:
                    self._receive_call(message)
                elif type(message.get("id")) is int and message["id"] == ident:
                    return self._response(method, message)
            raise AcpError(f"{self.display_name} ACP 在 {method} 完成前退出")
        finally:
            self.collecting = False

    def _receive_call(self, message: dict) -> None:
        method = message["method"]
        if not isinstance(method, str):
            raise AcpError(f"{self.display_name} ACP 返回了无效方法")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" in message:
            self._send({"id": message["id"], **self.reply_to_request(method, params)})
        else:
            self.handle_notification(method, params)

    def _response(self, method: str, message: dict) -> dict:
        if "error" in message:
            error = message["error"]
            code = error.get("code") if isinstance(error, dict) else None
            if code == -32000:
                raise AcpError(f"{self.display_name} ACP 需要登录或账户授权")
            detail = error.get("message") if isinstance(error, dict) else None
            raise AcpError(f"{self.display_name} ACP {method} 失败，{detail or code or '未知错误'}")
        result = message.get("result")
        if not isinstance(result, dict):
            raise AcpError(f"{self.display_name} ACP {method} 缺少有效结果")
        return result

    def prompt(self, text: str) -> dict:
        return self.call("session/prompt", {
            "sessionId": self.session,
            "prompt": [{"type": "text", "text": text}],
        }, collect_answer=True)

    def configure(self, option: str, value: str) -> None:
        result = self.call("session/set_config_option", {
            "sessionId": self.session, "configId": option, "value": value,
        })
        options = result.get("configOptions")
        if not isinstance(options, list) or not any(
            isinstance(row, dict) and row.get("id") == option and row.get("currentValue") == value
            for row in options
        ):
            raise AcpError(f"{self.display_name} ACP 未确认设置 {option}={value}")


def run_acp(command: list[str], client_type: type[AcpClient], display_name: str,
            turn: Callable[[AcpClient], dict]) -> tuple[dict, int]:
    envelope = {"type": "result"}
    client = None
    forced_shutdown = False
    try:
        # 不建立新的进程组，交给外层任务监督器处理超时和取消。
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", errors="replace",
        ) as child:
            try:
                assert child.stdin is not None and child.stdout is not None
                client = client_type(child.stdin, child.stdout, display_name)
                outcome = turn(client)
                answer = "".join(client.answer).strip()
                if outcome.get("stopReason") != "end_turn":
                    raise AcpError(f"{display_name} ACP 未完成回合（{outcome.get('stopReason') or '缺少结束原因'}）")
                if not answer:
                    raise AcpError(f"{display_name} ACP 没有返回最终答复")
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
                    forced_shutdown = True
        if child.returncode and not forced_shutdown:
            raise AcpError(f"{display_name} ACP 进程退出码 {child.returncode}")
        envelope.update(subtype="success", is_error=False, session_id=client.session, result=answer)
        if isinstance(outcome.get("usage"), dict):
            envelope["usage"] = outcome["usage"]
        return envelope, 0
    except (AcpError, OSError) as error:
        envelope.update(subtype="error", is_error=True, errors=[str(error)])
        if client is not None and client.session is not None:
            envelope["session_id"] = client.session
        return envelope, 1


def worker_main(run: Callable[..., tuple[dict, int]], description: str) -> int:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("binary")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--session")
    parser.add_argument("--mode", choices=("read", "write", "full"), default="read")
    args = parser.parse_args()
    result, status = run(args.binary, args.model, args.effort, args.session, sys.stdin.read(), mode=args.mode)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return status
