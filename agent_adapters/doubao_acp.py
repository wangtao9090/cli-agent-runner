"""在豆包 ACP 的默认权限模式下处理读取和文件编辑授权。"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import TextIO


class AcpError(Exception):
    """可以报告给调用方的 ACP 协议错误。"""


class AcpClient:
    def __init__(self, stdin: TextIO, stdout: TextIO, *, allow_edits: bool = False):
        self.stdin = stdin
        self.stdout = stdout
        self.session: str | None = None
        self.approvals_ready = False
        self.allow_edits = allow_edits
        self.answer: list[str] = []
        self.request_id = 0

    def _send(self, message: dict) -> None:
        self.stdin.write(json.dumps({"jsonrpc": "2.0", **message}, ensure_ascii=False) + "\n")
        self.stdin.flush()

    def _permission(self, params: dict, *, active_turn: bool) -> dict:
        tool = params.get("toolCall")
        kind = tool.get("kind") if isinstance(tool, dict) else None
        allowed = (
            self.approvals_ready
            and self.session is not None
            and params.get("sessionId") == self.session
            and (kind == "read" or (kind == "edit" and self.allow_edits and active_turn))
        )
        # 只批准当前会话中明确标注的原生操作，授权只对本次调用有效。
        choice = "allow_once" if allowed else "reject_once"
        options = params.get("options")
        for option in options if isinstance(options, list) else ():
            if not isinstance(option, dict) or option.get("kind") != choice:
                continue
            option_id = option.get("optionId")
            if isinstance(option_id, str) and option_id:
                return {"outcome": {"outcome": "selected", "optionId": option_id}}
        return {"outcome": {"outcome": "cancelled"}}

    def _handle_message(self, message: dict, collect_answer: bool) -> None:
        method = message.get("method")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        if "id" in message:
            if method == "session/request_permission":
                reply = {"result": self._permission(params, active_turn=collect_answer)}
            else:
                # 文件写入、终端和不明回调均由客户端拒绝。
                reply = {"error": {"code": -32601, "message": "CLI Agent Runner does not offer this ACP callback"}}
            self._send({"id": message["id"], **reply})
        elif method == "session/update" and params.get("sessionId") == self.session:
            update = params.get("update")
            if not isinstance(update, dict):
                return
            kind = update.get("sessionUpdate")
            if kind == "current_mode_update" and update.get("currentModeId") != "default":
                raise AcpError("豆包 ACP 会话离开了可验证的默认权限模式")
            content = update.get("content")
            if collect_answer and kind == "agent_message_chunk" and isinstance(content, dict):
                if content.get("type") == "text" and isinstance(content.get("text"), str):
                    self.answer.append(content["text"])

    def call(self, method: str, params: dict, *, collect_answer: bool = False) -> dict:
        self.request_id += 1
        ident = self.request_id
        self._send({"id": ident, "method": method, "params": params})
        for line in self.stdout:
            try:
                message = json.loads(line)
            except ValueError:
                raise AcpError(f"豆包 ACP 在 {method} 返回了无效 JSON") from None
            if not isinstance(message, dict):
                raise AcpError(f"豆包 ACP 在 {method} 返回了无效消息")
            if "method" in message:
                self._handle_message(message, collect_answer)
            elif message.get("id") == ident:
                error = message.get("error")
                if isinstance(error, dict):
                    raise AcpError(f"豆包 ACP {method} 失败，{error.get('message') or error.get('code')}")
                result = message.get("result")
                if isinstance(result, dict):
                    return result
                raise AcpError(f"豆包 ACP {method} 缺少有效结果")
        raise AcpError(f"豆包 ACP 在 {method} 完成前退出")

    def turn(self, cwd: str, prompt: str, session: str | None) -> dict:
        start = self.call("initialize", {
            "protocolVersion": 1,
            "clientInfo": {"name": "CLI Agent Runner", "version": "1"},
            "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
        })
        if start.get("protocolVersion") != 1:
            raise AcpError("豆包 ACP 未协商到支持的协议版本")
        params = {"cwd": cwd, "mcpServers": []}
        if session is not None:
            capabilities = start.get("agentCapabilities")
            if not isinstance(capabilities, dict) or capabilities.get("loadSession") is not True:
                raise AcpError("当前豆包 ACP 不支持重新加载会话")
            self.session = session
            opened = self.call("session/load", {**params, "sessionId": session})
            loaded_id = opened.get("sessionId", session)
        else:
            opened = self.call("session/new", params)
            loaded_id = opened.get("sessionId")
        if not isinstance(loaded_id, str) or not loaded_id or (session is not None and loaded_id != session):
            raise AcpError("豆包 ACP 未返回预期的会话号")
        modes = opened.get("modes")
        if isinstance(modes, dict) and modes.get("currentModeId") != "default":
            raise AcpError("豆包 ACP 未使用已验收的默认审批模式")
        if session is None and not isinstance(modes, dict):
            raise AcpError("豆包 ACP 未报告新会话的默认审批模式")
        self.session = loaded_id
        # 恢复响应可以为空。每次发任务书前都由原生端确认回到默认审批模式。
        self.call("session/set_mode", {"sessionId": loaded_id, "modeId": "default"})
        self.approvals_ready = True
        return self.call("session/prompt", {
            "sessionId": loaded_id,
            "prompt": [{"type": "text", "text": prompt}],
        }, collect_answer=True)


def run(binary: str, model: str | None, effort: str | None, session: str | None, prompt: str,
        *, allow_edits: bool = False) -> tuple[dict, int]:
    command = [binary, "acp", "serve"]
    if model is not None:
        command += ["--model", model]
    if effort is not None:
        command += ["--effort", effort]
    envelope: dict = {"type": "result"}
    client = None
    try:
        # 和本进程共用进程组，由统一监督器执行超时和取消。
        with subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, encoding="utf-8", errors="replace",
        ) as child:
            try:
                assert child.stdin is not None and child.stdout is not None
                client = AcpClient(child.stdin, child.stdout, allow_edits=allow_edits)
                outcome = client.turn(str(Path.cwd()), prompt, session)
                answer = "".join(client.answer).strip()
                if outcome.get("stopReason") != "end_turn":
                    raise AcpError(f"豆包 ACP 未完成回合（{outcome.get('stopReason') or '缺少结束原因'}）")
                if not answer:
                    raise AcpError("豆包 ACP 没有返回最终答复")
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
        envelope.update(subtype="success", is_error=False, session_id=client.session,
                        result={"type": "text", "content": answer})
        if isinstance(outcome.get("usage"), dict):
            envelope["usage"] = outcome["usage"]
        return envelope, 0
    except (AcpError, OSError) as error:
        envelope.update(subtype="error", is_error=True, errors=[str(error)])
        if client is not None and client.session is not None:
            envelope["session_id"] = client.session
        return envelope, 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("--allow-edits", action="store_true")
    parser.add_argument("--model")
    parser.add_argument("--effort")
    parser.add_argument("--session")
    args = parser.parse_args()
    result, code = run(args.binary, args.model, args.effort, args.session, sys.stdin.read(),
                       allow_edits=args.allow_edits)
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return code


if __name__ == "__main__":
    raise SystemExit(main())
