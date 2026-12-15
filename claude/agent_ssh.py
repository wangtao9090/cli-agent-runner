"""一次 SSH 连接只传递一条 Runner JSON 请求。任何操作都不自动重发。"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shlex
import subprocess
import time

import agent_nodes
from agent_job_io import Redactor

_ACTIONS = {"hello", "models", "usage", "manage", "start", "status", "cancel", "result", "lookup", "refresh"}
_SSH = (str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/OpenSSH/ssh.exe")
        if os.name == "nt" else "/usr/bin/ssh")
_MAX_REQUEST = 4 * 1024 * 1024
_MAX_RESPONSE = 16 * 1024 * 1024


class _TransportError(ValueError):
    """只包含本地生成的诊断，不携带远端 stderr、命令参数或任务书。"""


def _command(config):
    program = [config["python"], "-E", "-X", "utf8", "-u", config["runner"]]
    if config["runtime"] == "posix":
        return shlex.join(program)
    if config["runtime"] == "wsl":
        program = ["wsl.exe", "--distribution", config["distro"], "--cd", "~", "--exec", *program]
    # Windows OpenSSH 默认交给 cmd.exe 解析，路径在登记和读取时已排除 shell 元字符。
    return subprocess.list2cmdline(program)


def _invoke(config, request, timeout):
    command = [_SSH, "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oUpdateHostKeys=no",
               "-oConnectionAttempts=1", f"-oConnectTimeout={min(math.ceil(timeout), 15)}",
               "-oForwardAgent=no", "-oForwardX11=no", "-oClearAllForwardings=yes",
               "-oPermitLocalCommand=no", "-oRemoteCommand=none", "-oControlPath=none",
               "--", config["host"], _command(config)]
    # 只允许本机 SSH 使用身份代理，不把密钥、令牌、CLI 配置或本机任务环境交给远端。
    env = {k: os.environ[k] for k in ("HOME", "USER", "LOGNAME", "SSH_AUTH_SOCK", "SystemRoot",
                                      "USERPROFILE", "LOCALAPPDATA", "APPDATA") if k in os.environ}
    env["PATH"] = os.defpath
    try:
        proc = subprocess.run(command, input=request, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise _TransportError("SSH 请求超时") from None
    except OSError:
        raise _TransportError("系统 OpenSSH 客户端启动失败") from None
    if proc.returncode:
        stderr = proc.stderr.lower()
        if b"host key verification failed" in stderr or b"remote host identification has changed" in stderr:
            raise _TransportError("SSH 主机密钥未验证或已更改")
        if b"permission denied" in stderr:
            raise _TransportError("SSH 身份验证或访问权限检查失败")
        if proc.returncode == 255:
            raise _TransportError("SSH 连接失败或已中断")
        raise _TransportError(f"远端 Runner 启动或运行失败（退出码 {proc.returncode}），请检查解释器和脚本路径")
    if len(proc.stdout) > _MAX_RESPONSE:
        raise _TransportError("SSH 响应超过大小限制")
    try:
        response = json.loads(proc.stdout.decode("utf-8"))
    except (ValueError, RecursionError):
        raise _TransportError("远端 Runner 未返回有效 JSON") from None
    if not isinstance(response, dict) or type(response.get("version")) is not int or response["version"] != 1:
        raise _TransportError("远端 Runner 协议版本不兼容")
    if config["node_id"] is not None and response.get("node_id") != config["node_id"]:
        raise _TransportError("远端节点身份已更改，拒绝使用响应")
    if response.get("ok") is False and isinstance(response.get("error"), str):
        raise ValueError(Redactor.for_runner().text(response["error"])[:1024] or "远端拒绝了请求")
    if response.get("ok") is not True or not isinstance(response.get("result"), dict):
        raise _TransportError("远端 Runner 响应格式错误")
    return response


def _exchange(root, config, action, data, timeout):
    request = {"version": 1, "expected_node_id": config["node_id"], "action": action, "payload": data}
    if action == "usage" and "_scope_nonce" in data:
        # 旧执行端忽略信封扩展，仍能原样处理查询参数。
        request["scope_nonce"] = data.pop("_scope_nonce")
    message = (json.dumps(request, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8")
    if len(message) > _MAX_REQUEST:
        raise ValueError("SSH 请求超过大小限制")
    try:
        response = _invoke(config, message, timeout)
    except _TransportError as exc:
        try:
            agent_nodes.remember(root, config, node_id=config["node_id"], error=str(exc))
        except (OSError, ValueError):
            # 回执丢失的诊断优先，不能被缓存写入失败覆盖。
            pass
        if action == "start":
            raise ValueError(f"{exc}。任务受理状态未知，请按原请求号查询，勿重复派发") from None
        raise
    if action in ("hello", "refresh"):
        agent_nodes.remember(root, config, node_id=response.get("node_id"), hello=response["result"])
    return response


def call(root: Path, node: str, action: str, payload: dict, timeout: float) -> dict:
    """首次访问先绑定远端标识。远端也必须在执行前核对 expected_node_id。"""
    if not isinstance(action, str) or action not in _ACTIONS or not isinstance(payload, dict):
        raise ValueError("无效的远端操作或参数")
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("SSH 超时时间必须是正数")
    config = agent_nodes.get(root, node)
    data = dict(payload)
    bound = data.pop("_bound_node_id", None)
    if action == "start" and data.get("mode") not in config["modes"]:
        raise ValueError("远端任务必须显式指定该节点允许的 mode")
    if action in ("status", "cancel", "result", "lookup"):
        data["_allowed_modes"] = config["modes"]
    if action == "manage" and not config["allow_manage"]:
        raise ValueError("节点未授权远程修改管理策略")
    if bound is not None and (not isinstance(bound, str) or bound != config["node_id"]):
        raise ValueError("节点绑定与原任务或会话不符")
    if config["node_id"] is None and action != "hello":
        deadline = time.monotonic() + timeout
        handshake = _exchange(root, config, "hello", {}, timeout)
        updated = agent_nodes.get(root, node)
        if updated["node_id"] != handshake["node_id"] or any(updated[k] != config[k] for k in agent_nodes._SETTINGS):
            raise ValueError("登记信息已更新，请重新检查节点")
        config = updated
        timeout = deadline - time.monotonic()
        if timeout <= 0:
            raise ValueError("SSH 握手耗时过长，未发出请求")
    return _exchange(root, config, action, data, timeout)["result"]
