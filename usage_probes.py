"""零推理的原生额度查询。只返回已验证的数值与时间，不持久化原始应答。"""
from __future__ import annotations

import hashlib
import http.client
import json
import math
import os
import re
import queue
import threading
import tempfile
from datetime import datetime, timezone

from agent_probes import ProbeError, _Commands, cli_binary

SOURCES = {
    "codex": "Codex account/rateLimits/read",
    "claude": "Claude Code get_usage",
    "copilot": "Copilot account.getQuota",
    "antigravity": "Antigravity agy usage --json",
    "deepseek": "DeepSeek /user/balance",
}


def number(value):
    if type(value) in (int, float) and 0 <= value <= 10**18 and math.isfinite(value):
        return value
    return None


def _amount(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}(?:\.[0-9]{1,18})?", value):
        value = float(value)
    return number(value)


def timestamp(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value)
            value = (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
    if number(value) is not None and value < 253402300800:
        return value
    return None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _window(name, used, reset, **extra):
    used = number(used)
    if used is not None and used <= 100:
        return dict(name=name, used_percent=round(used, 4), remaining_percent=round(100 - used, 4),
                    resets_at=timestamp(reset), **extra)
    return None


def _quota(windows, exhausted=False, **details):
    windows = [w for w in windows if w]
    if not windows and not details:
        raise ProbeError("未获得可用额度数据")
    return {"windows": windows, "exhausted": bool(exhausted), **details}


def _codex(data):
    default = _dict(data.get("rateLimits"))
    buckets = _dict(data.get("rateLimitsByLimitId"))
    primary = _dict(buckets.get("codex")) or default
    windows = []
    # 其它模型额度不足不能停用整个 CLI。
    for key, row in (buckets or {"codex": primary}).items():
        if not re.fullmatch(r"codex[\w.-]{0,50}", key):
            continue
        for period in ("primary", "secondary"):
            w = _dict(_dict(row).get(period))
            windows.append(_window(f"{key}.{period}", w.get("usedPercent", w.get("used_percent")),
                                   w.get("resetsAt", w.get("resets_at")),
                                   window_minutes=number(w.get("windowDurationMins", w.get("window_minutes")))))
    credits = _dict(primary.get("credits"))
    extra = {}
    if (balance := _amount(credits.get("balance"))) is not None:
        extra["credits"] = balance
    if "ordinaryUsageAllowed" in data and isinstance(data["ordinaryUsageAllowed"], bool):
        extra["ordinary_allowed"] = data["ordinaryUsageAllowed"]
    # 即使主额度到 100%，也可能仍有积分或其它可用额度，以原生授权状态为准。
    exhausted = data.get("ordinaryUsageAllowed") is False and not (
        credits.get("hasCredits") or credits.get("unlimited")
    )
    return _quota(windows, exhausted, **extra)


def _claude(data):
    limits = _dict(data.get("rate_limits"))
    if data.get("rate_limits_available") is False:
        raise ProbeError("当前 Claude 登录未返回订阅额度")
    windows = []
    blocked = False
    for name in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet", "seven_day_cowork"):
        w = _dict(limits.get(name))
        used = w.get("utilization_precise")
        if used is None:
            used = w.get("utilization")
        win = _window(name, used, w.get("resets_at"))
        if win and name in ("five_hour", "seven_day") and used == 100:
            blocked = True
        windows.append(win)
    scoped = limits.get("model_scoped")
    for index, w in enumerate(scoped if isinstance(scoped, list) else []):
        w = _dict(w)
        label = w.get("display_name")
        if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9 .-]{1,48}", label):
            label = str(index + 1)
        windows.append(_window("model." + label, w.get("utilization_precise", w.get("utilization")),
                               w.get("resets_at")))
    # 付费超额模式开启时，基础额度用完不代表请求会失败。
    extra = _dict(limits.get("extra_usage"))
    blocked = blocked and (extra.get("is_enabled") is False or extra.get("spend_limit_reached") is True)
    return _quota(windows, blocked)


def _copilot(data):
    snapshots = _dict(data.get("quotaSnapshots"))
    windows = []
    blocked = False
    for name in ("premium_interactions", "chat", "completions"):
        q = _dict(snapshots.get(name))
        remaining = number(q.get("remainingPercentage"))
        if remaining is None or remaining > 100:
            continue
        is_unlimited = q.get("isUnlimitedEntitlement") is True or q.get("entitlementRequests") == -1
        windows.append(_window(name, 100 - remaining, q.get("resetDate"),
                               unlimited=is_unlimited, entitlement=number(q.get("entitlementRequests")),
                               used_requests=number(q.get("usedRequests")), token_based=q.get("tokenBasedBilling") is True))
        if (name == "premium_interactions" and not is_unlimited and remaining == 0
                and q.get("usageAllowedWithExhaustedQuota") is False
                and q.get("overageAllowedWithExhaustedQuota") is False):
            blocked = True
    return _quota(windows, blocked)


def _antigravity(data):
    command = _dict(data.get("command"))
    groups = _dict(command.get("data")).get("groups")
    if (data.get("status") != "SUCCESS" or command.get("name") != "usage"
            or data.get("num_turns", 0) != 0 or not isinstance(groups, list)):
        raise ProbeError("Antigravity 未返回分组额度")
    windows = []
    for group in groups:
        label = _dict(group).get("name")
        buckets = _dict(group).get("buckets")
        if not isinstance(buckets, list):
            continue
        for item in buckets:
            item = _dict(item)
            ident = item.get("id")
            fraction = number(item.get("remaining_fraction"))
            if (not isinstance(ident, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", ident)
                    or fraction is None or fraction > 1):
                continue
            minutes = {"5h": 300, "weekly": 10080}.get(str(item.get("window")))
            win = _window(ident, 100 * (1 - fraction), item.get("reset_time"), window_minutes=minutes)
            if isinstance(label, str) and re.fullmatch(r"[a-zA-Z0-9 .+()/-]{1,64}", label):
                win["group"] = label
            windows.append(win)
    # 额度按模型组独立结算，单组归零不能据此拒绝整个 CLI 的任务。
    return _quota(windows)


def _deepseek(data):
    balances = {}
    for item in data.get("balance_infos", []):
        item = _dict(item)
        currency, value = item.get("currency"), _amount(item.get("total_balance"))
        if currency in ("CNY", "USD") and value is not None:
            balances[currency] = value
    if not balances:
        raise ProbeError("未获得 DeepSeek 可用余额")
    return _quota([], data.get("is_available") is False, balances=balances)


def event_quota(cli, event):
    """仅采信原生结构化限流事件，不从模型答复、工具输出或错误文本推断额度。"""
    if cli == "claude" and event.get("type") == "rate_limit_event":
        info = _dict(event.get("rate_limit_info"))
        name = info.get("rateLimitType")
        if name not in ("five_hour", "seven_day", "seven_day_opus", "seven_day_sonnet"):
            return None
        used = number(info.get("utilization"))
        rejected = info.get("status") == "rejected"
        if used is not None and used <= 1:
            used *= 100
        elif used is None and rejected:
            used = 100
        win = _window(name, used, info.get("resetsAt"))
        if win:
            return _quota([win], rejected and name in ("five_hour", "seven_day") and not info.get("isUsingOverage"))
    if cli == "codex" and event.get("method") == "account/rateLimits/updated":
        return _codex(_dict(event.get("params")))
    if cli == "copilot" and event.get("type") == "assistant.usage":
        data = _dict(event.get("data"))
        if data.get("quotaSnapshots"):
            return _copilot(data)
    return None


def _rpc_result(event, msg):
    if event.get("id") != msg["id"] or "method" in event:
        return None
    if not isinstance(event.get("result"), dict):
        raise ProbeError("CLI 拒绝额度查询，请检查登录状态和 CLI 版本")
    return event["result"]


def _read_codex(cmd):
    quota = None
    workspace = None

    def messages():
        yield {"method": "initialize", "id": 1,
               "params": {"clientInfo": {"name": "cli-agent-runner", "version": "1.0"}}}
        yield {"method": "account/rateLimits/read", "id": 2}
        if workspace:
            yield {"method": "account/read", "id": 3, "params": {"refreshToken": False}}

    def read(event, msg):
        nonlocal quota, workspace
        result = _rpc_result(event, msg)
        if result is None:
            return None
        if msg["id"] == 2:
            quota = _codex(result)
            workspace = result.get("accountId")
        elif msg["id"] == 3:
            routing = _dict(result.get("workspaceRouting"))
            user = result.get("userId")
            origin = routing.get("backendOrigin")
            if (_dict(result.get("account")).get("type") == "chatgpt"
                    and workspace == routing.get("chatgptAccountId")
                    and all(isinstance(x, str) and x.strip() for x in (user, workspace, origin))):
                # 同一工作区内也可能有不同用户。只保存三者组合后的摘要。
                scope = json.dumps(["codex", origin, workspace, user], separators=(",", ":"))
                quota["_scope"] = hashlib.sha256(scope.encode()).hexdigest()
        return result

    try:
        cmd.exchange(["app-server", "--stdio"], messages(), read)
    except (OSError, ValueError, RecursionError):
        # 旧 CLI 可能不提供身份查询，已成功读取的额度仍然有效。
        if quota is None:
            raise
    return quota


def _read_antigravity(cmd):
    # 先确认原生子命令存在，避免旧版本把 usage 解释为提示词。
    if not re.search(r"(?m)^\s*usage\s+", cmd.run("--help")):
        raise ProbeError("当前 Antigravity 版本未提供 usage 命令")
    return _antigravity(_dict(json.loads(cmd.run("usage", "--json"))))


def _read_claude(cmd):
    def response(event, msg):
        reply = _dict(event.get("response"))
        if event.get("type") != "control_response" or reply.get("request_id") != msg["request_id"]:
            return None
        if reply.get("subtype") != "success":
            raise ProbeError("Claude Code 拒绝用量查询，请检查登录状态和 CLI 版本")
        return _dict(reply.get("response"))

    args = ["--safe-mode", "--no-session-persistence", "--tools", "", "--strict-mcp-config", "--mcp-config",
            '{"mcpServers":{}}', "-p", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose"]
    messages = [
        {"type": "control_request", "request_id": "init", "request": {"subtype": "initialize"}},
        {"type": "control_request", "request_id": "usage", "request": {"subtype": "get_usage", "skip_behaviors": True}},
    ]
    return _claude(cmd.exchange(args, messages, response))


def _read_copilot(cmd):
    # Copilot 的 stdio RPC 使用 Content-Length 帧，不是逐行 JSON。
    args = ["--server", "--stdio", "--no-auto-update", "--disable-builtin-mcps"]
    msg = {"jsonrpc": "2.0", "method": "account.getQuota", "id": 1, "params": {}}
    body = json.dumps(msg).encode()
    with cmd.process(args) as proc:
        # Windows 的匿名管道不支持 select。限制最多读取 1 MiB，超时由外层清理进程。
        received = queue.Queue()

        def read():
            try:
                total = 0
                while total < 1024 * 1024:
                    block = proc.stdout.read(65536)
                    if not block:
                        break
                    total += len(block)
                    received.put(block)
            except (OSError, ValueError):
                pass
            finally:
                received.put(b"")

        threading.Thread(target=read, daemon=True).start()
        proc.stdin.write(f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        proc.stdin.flush()
        buf = bytearray()
        while True:
            try:
                block = received.get(timeout=cmd.remaining())
            except queue.Empty:
                continue
            if not block:
                raise ProbeError("Copilot 控制通道中断或额度应答过长")
            buf.extend(block)
            while (pos := buf.find(b"\r\n\r\n")) >= 0:
                match = re.search(rb"(?im)^Content-Length:\s*(\d+)\s*$", buf[:pos])
                if not match:
                    raise ProbeError("Copilot 返回无效额度应答")
                end = pos + 4 + int(match[1])
                if len(buf) < end:
                    break
                event = json.loads(buf[pos + 4:end])
                del buf[:end]
                if (reply := _rpc_result(event, msg)) is not None:
                    return _copilot(reply)


def _read_deepseek(timeout):
    secret = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not secret:
        raise ProbeError("未设置 DeepSeek API 密钥")
    # 仅向固定的官方 HTTPS 端点发 GET，不跟随重定向，不在命令行传递密钥。
    conn = http.client.HTTPSConnection("api.deepseek.com", timeout=timeout)
    try:
        conn.request("GET", "/user/balance", headers={"Authorization": f"Bearer {secret}"})
        response = conn.getresponse()
        if response.status != 200:
            raise ProbeError("DeepSeek 未返回余额，请检查登录状态或网络")
        return _deepseek(json.loads(response.read(65536)))
    finally:
        conn.close()


def enabled(cli, manual=False):
    if cli not in SOURCES or os.environ.get("CLI_AGENT_RUNNER_USAGE_PROBES") == "0":
        return False
    override = {"deepseek": "DSH_BIN", "antigravity": "AGY_BIN"}.get(cli, cli.upper() + "_BIN")
    if not manual and os.environ.get(override) and os.environ.get("CLI_AGENT_RUNNER_USAGE_PROBES") != "1":
        return False
    if cli == "deepseek":
        return bool(os.environ.get("DEEPSEEK_API_KEY", "").strip())
    return bool(cli_binary(cli))


def probe(cli, *, timeout=18, stop=None):
    try:
        if cli == "deepseek":
            result = _read_deepseek(timeout)
        else:
            with tempfile.TemporaryDirectory(prefix="cli-agent-runner-quota-") as cwd:
                cmd = _Commands(cli, cwd, timeout, stop)
                result = {"codex": _read_codex, "claude": _read_claude, "copilot": _read_copilot,
                          "antigravity": _read_antigravity}[cli](cmd)
        return {**result, "source": SOURCES[cli]}
    except ProbeError:
        raise
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ProbeError("账号额度查询失败或应答格式已变化") from None
