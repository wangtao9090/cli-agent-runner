"""普通版 CLI 用量、账号额度快照和本机派发策略。统计与原生账号查询互不推导。"""
from __future__ import annotations

import hmac
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

import agent_locks
from agent_adapters import CLI_NAMES
from cli_env import directory_policy
import usage_probes as probes
import usage_store as store

REFRESH_SEC = 60
# 固定周期允许 SSH 和线程调度抖动，过期判定始终按真实快照时间计算。
_TOLERANCE_SEC = 10
_PROFILES = {"default", "read", "write", "full"}


def _validate(cli, profile=None):
    if directory_policy() is not None:
        raise ValueError("目录版不提供账号额度与管理工具")
    if cli is not None and cli not in CLI_NAMES:
        raise ValueError("不支持的 CLI")
    if profile is not None:
        if profile not in _PROFILES or (cli and ((cli in store.SPLIT_PROFILES) == (profile == "default"))):
            raise ValueError("Kimi、Kiro、DeepSeek 按 read/write/full 分开统计，其他 CLI 使用 default")


def record_attempt(root: Path, job: dict, attempt: int, folder: Path, usage: dict | None):
    _validate(job["cli"])
    with store.connect(root) as db:
        store.insert(db, job, attempt, folder, usage)


def _refresh_one(root, cli, manual, stop):
    if not probes.enabled(cli, manual) or (stop is not None and stop.is_set()):
        return
    with store.connect(root) as db:
        started = time.time()
        # 同节点各 MCP 实例共享口径。定时轮询不等候在途查询，手动刷新复用其结果。
        with (root / f"usage-{cli}.lock").open("a+b") as lock:
            try:
                agent_locks.acquire(lock, blocking=manual)
            except BlockingIOError:
                return
            if manual:
                row = db.execute("SELECT observed,attempted FROM quotas WHERE cli=?", (cli,)).fetchone()
                if row and max(row["observed"] or 0, row["attempted"] or 0) >= started:
                    return
            else:
                # 仅自动轮询推进时钟。手动请求和任务事件不应吞掉下一次定时刷新。
                row = db.execute("SELECT due FROM refresh_clock WHERE cli=?", (cli,)).fetchone()
                due = row["due"] if row else started
                delta = due - started
                if _TOLERANCE_SEC < delta <= REFRESH_SEC + _TOLERANCE_SEC:
                    return
                anchor = due if abs(delta) <= _TOLERANCE_SEC else started
            try:
                value = probes.probe(cli, stop=stop)
            except probes.ProbeError:
                if stop is not None and stop.is_set():
                    return
                # 不记录原始进程错误、密钥、个人信息或账号应答。
                db.execute("""INSERT INTO quotas(cli,attempted,error) VALUES (?,?,?)
                              ON CONFLICT(cli) DO UPDATE SET attempted=excluded.attempted,error=excluded.error""",
                           (cli, started, "额度刷新失败，请检查网络、原生 CLI 版本或登录状态"))
            else:
                now = time.time()
                value = dict(value)
                scope = value.pop("_scope", None)
                # 摘要单独保存，避免旧客户端把它随额度或 last_known 直接返回。
                db.execute("DELETE FROM quota_scopes WHERE cli=?", (cli,))
                if scope:
                    db.execute("INSERT INTO quota_scopes VALUES (?,?,?)", (cli, now, scope))
                db.execute("""INSERT INTO quotas VALUES (?,?,?,?,NULL)
                              ON CONFLICT(cli) DO UPDATE SET observed=excluded.observed,
                              attempted=excluded.attempted,value=excluded.value,error=NULL""",
                           (cli, now, started, json.dumps(value)))
            if not manual:
                db.execute("INSERT OR REPLACE INTO refresh_clock VALUES (?,?)", (cli, anchor + REFRESH_SEC))
            db.commit()


def _refresh(root, clis, manual, stop=None):
    targets = [c for c in clis if c in probes.SOURCES]
    if not targets:
        return
    with ThreadPoolExecutor(max_workers=len(targets), thread_name_prefix="runner-quota") as pool:
        pending = [pool.submit(_refresh_one, root, c, manual, stop) for c in targets]
        for future in pending:
            future.result()


def refresh_due(root: Path, stop=None, *, enabled_clis=CLI_NAMES):
    if directory_policy() is not None:
        return
    _refresh(root, enabled_clis, False, stop)


def _quota(db, cli, now):
    row = db.execute("SELECT * FROM quotas WHERE cli=?", (cli,)).fetchone()
    value = json.loads(row["value"]) if row and row["value"] else {}
    observed = row and row["observed"]
    error = row and row["error"]
    valid = observed is not None and 0 <= now - observed < REFRESH_SEC and not error
    windows = value.get("windows", [])
    for window in windows:
        reset = window.get("resets_at")
        if (cli == "copilot" and value.get("source") == probes.SOURCES[cli]
                and reset is not None and observed is not None and reset <= observed):
            # 部分版本把响应生成时间填入 resetDate。仅保留此次实测的余量，不预测重置或硬拦截。
            window.update(resets_at=None, reset_status="unreliable")
            if window["name"] == "premium_interactions":
                value["exhausted"] = False
        elif reset is not None and now >= reset:
            window["stale"] = True
            if window["used_percent"] >= 100 and cli != "antigravity":
                valid = False
    if windows and all(w.get("stale") for w in windows):
        valid = False
    status = "unknown"
    if not value and cli not in probes.SOURCES:
        status = "unsupported"
    elif valid:
        high = max((w["used_percent"] for w in windows if not w.get("unlimited") and not w.get("stale")), default=0)
        status = ("exhausted" if value.get("exhausted") else "critical" if high >= 95 else
                  "warning" if high >= 80 else "ok")
    elif value:
        status = "stale"
    quota = {"status": status, "source": value.get("source", probes.SOURCES.get(cli)),
             "observed_at": observed, "last_attempt": row and row["attempted"], "error": error,
             "valid_until": observed + REFRESH_SEC if observed is not None else None}
    if valid:
        quota.update(value)
    elif value:
        quota["stale_reason"] = ("refresh_failed" if error else
                                 "expired" if observed is None or not 0 <= now - observed < REFRESH_SEC else
                                 "reset_passed")
        quota["last_known"] = value
    elif status == "unsupported":
        quota["reason"] = {
            "doubao": "尚未接入豆包的独立账号额度查询，仅统计任务回执中的用量。未上报的计数保留为空。",
            "codebuddy": "尚未接入 CodeBuddy 的独立账号额度查询。未按模型筛选时可查看 usage.session_costs。",
        }.get(cli, "尚未接入独立账号额度查询，仅统计 CLI 上报的任务用量。")
    return quota


def _window_start(window, now):
    start = datetime.fromtimestamp(now, timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    if window == "week":
        start -= timedelta(days=start.weekday())
    if window == "month":
        start = start.replace(day=1)
    return start.timestamp()


def _policy(db, cli, profile, now):
    row = db.execute("SELECT * FROM policies WHERE cli=? AND profile=?", (cli, profile)).fetchone()
    result = {"cli": cli, "profile": profile, "paused": bool(row and row["paused"]), "budget": None}
    if row and row["budget"]:
        budget = json.loads(row["budget"])
        start = _window_start(budget["window"], now)
        usage = store.summarize(db, cli, profile=None if profile == "*" else profile, since=start, until=now + 0.001)
        metric = budget["metric"]
        used = usage["jobs"] if metric == "jobs" else usage["metrics"][metric]
        if not usage["attempts"]:
            used = 0
        missing = 0 if metric == "jobs" else usage["attempts"] - usage["observed_attempts"].get(metric, 0)
        percent = used / budget["limit"] * 100 if used is not None else None
        state = ("unknown" if percent is None else "exhausted" if percent >= 100 else "critical" if percent >= 95
                 else "warning" if percent >= budget["threshold"] else "ok")
        result["budget"] = dict(budget, used=used, started_at=start, used_percent=percent,
                                unknown_attempts=missing, status=state)
    return result


def _policies(db, cli, profile, now):
    names = [r[0] for r in db.execute("SELECT profile FROM policies WHERE cli=? ORDER BY profile", (cli,))
             if profile is None or r[0] in ("*", profile)]
    return [_policy(db, cli, p, now) for p in names]


def check_policy(root: Path, cli, mode) -> list[str]:
    """派发前只读已知快照。无账号数据、过期或探测失败时不得推断额度已耗尽。"""
    _validate(cli)
    if not (root / store.DB_NAME).exists():
        return []
    now = time.time()
    notes = []
    with store.connect(root) as db:
        quota = _quota(db, cli, now)
        if quota["status"] == "exhausted":
            raise ValueError(f"{cli} 账号额度已耗尽，等待额度重置或刷新")
        if quota["status"] in ("warning", "critical"):
            level = "95%" if quota["status"] == "critical" else "80%"
            notes.append(f"{cli} 账号存在用量达到 {level} 的额度窗口，请查看 agent_usage")
        for policy in _policies(db, cli, store.profile_for(cli, mode), now):
            if policy["paused"]:
                raise ValueError(f"{cli} 已按本机策略暂停，请先恢复派发")
            budget = policy["budget"]
            if budget:
                if budget["status"] == "exhausted":
                    raise ValueError(f"{cli} 已达到本机 {budget['window']} {budget['metric']} 预算")
                if budget["status"] in ("warning", "critical"):
                    notes.append(f"{cli} 本机 {budget['metric']} 预算已使用 {budget['used_percent']:.1f}%")
                if budget["unknown_attempts"]:
                    notes.append(f"{cli} 有未上报 {budget['metric']} 的任务，预算仅计已知消耗")
    return notes


def manage(root: Path, cli, *, action, profile=None, metric=None, limit=None, window=None, threshold=None):
    _validate(cli, profile)
    if not cli or action not in ("show", "pause", "resume", "set_budget", "clear_budget"):
        raise ValueError("请指定一个 CLI 和有效的管理操作")
    if action == "set_budget":
        window = "day" if window is None else window
        threshold = 80 if threshold is None else threshold
        if metric not in ("tokens", "cost_usd", "requests", "jobs") or window not in ("day", "week", "month"):
            raise ValueError("预算需指定 tokens、cost_usd、requests 或 jobs，周期为 day、week 或 month")
        if (probes.number(limit) is None or limit <= 0 or (metric in ("jobs", "tokens") and int(limit) != limit)
                or probes.number(threshold) is None or threshold > 100):
            raise ValueError("预算必须为正数，任务数和 token 数须为整数，预警百分比可选 0–100")
    elif any(v is not None for v in (metric, limit, window, threshold)):
        raise ValueError("仅 set_budget 接受预算参数")
    # 不拆分配置的 CLI 省略 profile 时与显式指定 default 等价。
    target = profile or ("*" if cli in store.SPLIT_PROFILES else "default")
    with store.connect(root) as db:
        if action == "set_budget":
            store.backfill(root, db)
        if action != "show":
            db.execute("INSERT OR IGNORE INTO policies VALUES (?,?,0,NULL)", (cli, target))
            if action in ("pause", "resume"):
                db.execute("UPDATE policies SET paused=? WHERE cli=? AND profile=?", (action == "pause", cli, target))
            else:
                value = json.dumps(dict(metric=metric, limit=limit, threshold=threshold, window=window))
                db.execute("UPDATE policies SET budget=? WHERE cli=? AND profile=?",
                           (value if action == "set_budget" else None, cli, target))
        return _policy(db, cli, target, time.time())


def _groups():
    try:
        groups = json.loads(os.environ.get("CLI_AGENT_RUNNER_USAGE_GROUPS", "{}"))
        if isinstance(groups, dict):
            return {k: v for k, v in groups.items() if k in CLI_NAMES and isinstance(v, str)
                    and re.fullmatch(r"[a-zA-Z0-9_.-]{1,48}", v)}
    except (ValueError, RecursionError):
        pass
    return {}


def report(root: Path, cli=None, refresh=False, *, model=None, job=None, session=None,
           since=None, until=None, profile=None, enabled_clis=CLI_NAMES, _scope_nonce=None):
    _validate(cli, profile)
    if ((since is not None and probes.timestamp(since) is None)
            or (until is not None and probes.timestamp(until) is None)):
        raise ValueError("时间请使用 Unix 秒或 ISO 8601 格式")
    since, until = probes.timestamp(since), probes.timestamp(until)
    if since is not None and until is not None and since >= until:
        raise ValueError("since 必须早于 until")
    if cli is not None and cli not in enabled_clis:
        raise ValueError("未授权的 CLI")
    clis = [c for c in ((cli,) if cli else enabled_clis)
            if profile is None or ((c in store.SPLIT_PROFILES) == (profile != "default"))]
    if refresh:
        _refresh(root, clis, True)
    groups = _groups()
    with store.connect(root) as db:
        store.backfill(root, db)
        now = time.time()
        entries = [
            {"cli": c, "account_group": groups.get(c), "quota": _quota(db, c, now),
             "usage": store.summarize(db, c, profile=profile, model=model, job=job, session=session,
                                      since=since, until=until), "policies": _policies(db, c, profile, now)}
            for c in clis
        ]
        if isinstance(_scope_nonce, str) and re.fullmatch("[a-f0-9]{32}", _scope_nonce):
            for entry in entries:
                if (entry["cli"] != "codex" or entry["account_group"]
                        or entry["quota"]["status"] not in ("ok", "warning", "critical", "exhausted")):
                    continue
                row = db.execute("SELECT digest FROM quota_scopes WHERE cli=? AND observed=?",
                                 (entry["cli"], entry["quota"]["observed_at"])).fetchone()
                if row:
                    # 仅供发起节点在本次查询中比较，不能跨请求跟踪同一个账号。
                    entry["_scope_match"] = hmac.digest(row["digest"].encode(), _scope_nonce.encode(), "sha256").hex()
    return {"entries": entries, "since": since, "until": until, "profile": profile}
