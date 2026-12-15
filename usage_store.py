"""每个执行节点使用自己数据目录里的 SQLite。只保存白名单计数和必要的索引。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import time
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path

from agent_adapters import CLI_NAMES
from agent_adapters.common import output_events
from agent_job_io import Redactor
import usage_probes as probes

DB_NAME = "usage.sqlite3"
SPLIT_PROFILES = {"kimi", "kiro", "deepseek"}
METRICS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens", "reasoning_tokens",
           "tokens", "requests", "ai_credits", "cost_usd")
_SCHEMA = """
CREATE TABLE IF NOT EXISTS attempts(
    cli TEXT, profile TEXT, job TEXT, attempt INTEGER, started REAL,
    model TEXT, session TEXT, metrics TEXT, models TEXT, PRIMARY KEY(cli,profile,job,attempt)
);
CREATE INDEX IF NOT EXISTS attempts_by_time ON attempts(cli,started);
CREATE TABLE IF NOT EXISTS codebuddy_costs(
    job TEXT, attempt INTEGER, metrics TEXT NOT NULL, PRIMARY KEY(job,attempt)
);
CREATE TABLE IF NOT EXISTS quotas(cli TEXT PRIMARY KEY, observed REAL, attempted REAL, value TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS quota_scopes(cli TEXT PRIMARY KEY, observed REAL NOT NULL, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS refresh_clock(cli TEXT PRIMARY KEY, due REAL NOT NULL);
CREATE TABLE IF NOT EXISTS policies(cli TEXT, profile TEXT, paused INTEGER, budget TEXT, PRIMARY KEY(cli,profile));
"""
_MODEL = re.compile(r"[^\W_][\w .:/@+()\[\]-]{0,199}")
_JOB = re.compile(r"ag-\d{8}-\d{6}-[a-f0-9]{6}")


@contextmanager
def connect(root: Path):
    path = root / DB_NAME
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError("用量数据库必须是普通文件")
    fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    db = sqlite3.connect(path, timeout=5)
    try:
        db.row_factory = sqlite3.Row
        db.executescript(_SCHEMA)
        with db:
            yield db
    finally:
        db.close()


def _dict(value):
    return value if isinstance(value, dict) else {}


def _model(value):
    if isinstance(value, str) and _MODEL.fullmatch(value) and Redactor({}).text(value) == value:
        return value
    return None


def _session(value):
    if isinstance(value, str) and value:
        return hashlib.sha256(value.encode()).hexdigest()
    return None


def profile_for(cli, mode):
    return mode if cli in SPLIT_PROFILES and mode in ("read", "write", "full") else "default"


def _number(data, *keys, decimal=False):
    for key in keys:
        value = probes.number(data.get(key))
        if value is not None and (decimal or type(value) is int):
            return value
    return None


def _metrics(cli, raw):
    """规范化已知的不同口径，保留原生总数，避免重复计入缓存和推理子项。"""
    data = {k.replace("_", "").lower(): v for k, v in _dict(raw).items()}
    counts = {
        "input_tokens": _number(data, "inputtokens", "prompttokens", "prompttokencount", "input"),
        "output_tokens": _number(data, "outputtokens", "completiontokens", "candidatestokencount", "output"),
        "cache_read_tokens": _number(data, "cachedinputtokens", "cachedtokens", "cachereadinputtokens", "cachedreadtokens",
                                     "cachedcontenttokencount", "cacheread", "cachereadtokens"),
        "cache_write_tokens": _number(data, "cachecreationinputtokens", "cachewriteinputtokens", "cachedwritetokens",
                                      "cachewrite", "cachewritetokens"),
        "reasoning_tokens": _number(data, "reasoningoutputtokens", "reasoningtokens", "thinkingtokens", "thoughttokens",
                                    "thoughtstokencount", "thoughttokencount", "reasoning"),
        "tokens": _number(data, "totaltokens", "totaltokencount", "total"),
        "requests": _number(data, "premiumrequests", "totalpremiumrequestcost", decimal=True),
        "cost_usd": _number(data, "totalcostusd", "costusd", decimal=True),
    }
    if (nano := _number(data, "totalnanoaiu", "nanoaiu")) is not None:
        counts["ai_credits"] = nano / 1_000_000_000
    for kind in ("read", "write"):
        key = "cache_" + kind + "_tokens"
        if counts[key] is None:
            counts[key] = _number(_dict(data.get("cache")), kind)
    if counts["tokens"] is None and counts["input_tokens"] is not None and counts["output_tokens"] is not None:
        total = counts["input_tokens"] + counts["output_tokens"]
        if cli in ("claude", "opencode"):
            total += (counts["cache_read_tokens"] or 0) + (counts["cache_write_tokens"] or 0)
        if cli == "opencode":
            total += counts["reasoning_tokens"] or 0
        counts["tokens"] = total
    return {k: v for k, v in counts.items() if v is not None}


def _add(target, counts):
    for key, count in counts.items():
        target[key] = target.get(key, 0) + count


def _read(path):
    if path.is_symlink() or not path.is_file():
        return ""
    try:
        # 截断超大日志的前部，保留末尾的原生任务回执，防止回填时载入整个历史会话。
        with path.open("rb") as f:
            if os.fstat(f.fileno()).st_size > 8 * 1024 * 1024:
                f.seek(-8 * 1024 * 1024, os.SEEK_END)
                f.readline()
            return f.read(8 * 1024 * 1024).decode(errors="replace")
    except OSError:
        return ""


def _limit_signal(event):
    """仅按明确的原生错误状态记录受限尝试，不推断其它模型或账号的可用额度。"""
    if event.get("type") not in ("error", "turn.failed", "session.error", "result", "final"):
        return None
    data = _dict(event.get("data"))
    failure = _dict(event.get("error")) or _dict(data.get("error"))
    for item in (event, data, failure, _dict(failure.get("data"))):
        for field in ("code", "type", "errorType", "statusCode", "status"):
            status = item.get(field)
            if status in ("insufficient_quota", "quota_exceeded", "billing_hard_limit_reached"):
                return "quota_rejected"
            if status in (429, "429", "rate_limit_error", "rate_limit_exceeded", "rate_limited"):
                return "rate_limited"
    return None


def _codebuddy_cost(event, session):
    """只收录已知格式的会话总计，排除成员明细、模型名和会话正文。"""
    report = _dict(_dict(event.get("_meta")).get("codebuddy.ai/sessionCost"))
    if (report.get("scope") != "session" or type(report.get("version")) is not int or report["version"] != 1
            or not isinstance(session, str) or not session or session != report.get("sessionId")):
        return {}
    total = _dict(report.get("total"))
    raw = _dict(total.get("usage"))
    counts = {}
    for source, target in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens"),
                           ("cacheReadTokens", "cache_read_tokens"), ("cacheWriteTokens", "cache_write_tokens")):
        if (value := _number(raw, source)) is not None:
            counts[target] = value
    # sessionCost v1 的四项互不重叠。少一项时，保留已知项而不推算总数。
    if len(counts) == 4:
        counts["tokens"] = sum(counts.values())
    if total.get("hasCredits") is True and (credits := probes.number(total.get("credits"))) is not None:
        counts["credits"] = credits
    return counts


def _extract(job, folder, usage):
    cli = job["cli"]
    model = _model(job.get("model"))
    session = job.get("session")
    models, steps, terminal, quota = {}, {}, {}, None
    session_cost = {}
    signals = {}
    raw = _read(folder / "events.jsonl") if not folder.is_symlink() else ""
    try:
        events = output_events(raw)
    except RecursionError:
        events = []
    for event in events:
        kind = event.get("type")
        if signal := _limit_signal(event):
            signals[signal] = 1
        if not session:
            session = (event.get("session_id") or event.get("thread_id") or event.get("sessionId")
                       or event.get("conversation_id") or event.get("sessionID"))
        try:
            quota = probes.event_quota(cli, event) or quota
        except probes.ProbeError:
            pass
        if cli == "opencode" and kind == "step_finish":
            part = _dict(event.get("part"))
            _add(steps, _metrics(cli, part.get("tokens")))
            if (cost := probes.number(part.get("cost"))) is not None:
                _add(steps, {"cost_usd": cost})
        elif cli == "copilot" and kind == "assistant.usage":
            item = _dict(event.get("data"))
            counts = _metrics(cli, item)
            _add(steps, counts)
            if (name := _model(item.get("model"))) and counts:
                _add(models.setdefault(name, {}), counts)
        elif kind in ("turn.completed", "result", "final") or cli in ("antigravity", "grok"):
            payload = (_dict(event.get("result")) or event) if cli == "antigravity" else event
            model = _model(payload.get("model")) or model
            if payload.get("usage"):
                terminal = _metrics(cli, payload["usage"])
            elif cli == "doubao" and kind == "result":
                terminal = _metrics(cli, _dict(payload.get("result")).get("usage"))
            if cli == "codebuddy" and kind == "result":
                session_cost = _codebuddy_cost(payload, session)
            cost = probes.number(payload.get("total_cost_usd"))
            if cost is not None and (cli != "codebuddy" or cost > 0):
                terminal["cost_usd"] = cost
            for name, item in _dict(payload.get("modelUsage")).items():
                if _model(name) and (counts := _metrics(cli, item)):
                    models[name] = counts
    if not steps:
        for counts in models.values():
            _add(steps, counts)
    # 同一回合的摘要和明细不能重复累加。解析器可能略去了原生嵌套用量或小数费用。
    metrics = {**steps, **_metrics(cli, usage), **terminal, **signals}
    # CodeBuddy 的 result.usage 会带历史缓存，total_cost_usd 也可能固定为 0。
    # modelUsage 来自本次进程，优先使用它的完整明细，积分单独按会话展示。
    if cli == "codebuddy" and models and all("tokens" in item for item in models.values()):
        metrics = {**steps, **signals}
        if "cost_usd" in terminal:
            metrics["cost_usd"] = terminal["cost_usd"]
    if not model and len(models) == 1:
        model = next(iter(models))
    return model, _session(session), metrics, models, quota, session_cost


def insert(db, job, attempt, folder, usage, *, historical=False):
    cli = job["cli"]
    if cli not in CLI_NAMES or job.get("profile") == "directory":
        return
    profile = profile_for(cli, job.get("mode"))
    model, session, metrics, models, quota, session_cost = _extract(job, folder, usage)
    started = probes.timestamp(job.get("created_at"))
    added = db.execute("INSERT OR IGNORE INTO attempts VALUES (?,?,?,?,?,?,?,?,?)",
                       (cli, profile, job["id"], attempt, started if started is not None else time.time(),
                        model, session, json.dumps(metrics), json.dumps(models)))
    if cli == "codebuddy" and (added.rowcount or historical):
        # 空记录也记为已检查。升级时可补录已在账本中的旧会话，后续查询无需重复读日志。
        db.execute("INSERT OR IGNORE INTO codebuddy_costs VALUES (?,?,?)",
                   (job["id"], attempt, json.dumps(session_cost)))
    if added.rowcount and not historical and quota:
        now = time.time()
        quota["source"] = cli + " CLI event"
        db.execute("DELETE FROM quota_scopes WHERE cli=?", (cli,))
        db.execute("""INSERT INTO quotas VALUES (?,?,NULL,?,NULL)
                      ON CONFLICT(cli) DO UPDATE SET observed=excluded.observed,value=excluded.value,error=NULL""",
                   (cli, now, json.dumps(quota)))


def _json(path):
    try:
        return _dict(json.loads(_read(path)))
    except (ValueError, RecursionError):
        return {}


def backfill(root, db):
    jobs = root / "jobs"
    if not jobs.is_dir() or jobs.is_symlink():
        return
    existing = defaultdict(set)
    for row in db.execute("""SELECT job,attempt FROM attempts
                             WHERE cli!='codebuddy' OR EXISTS (
                                 SELECT 1 FROM codebuddy_costs AS c
                                 WHERE c.job=attempts.job AND c.attempt=attempts.attempt)"""):
        existing[row["job"]].add(row["attempt"])
    for folder in jobs.iterdir():
        if not _JOB.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        known = existing.get(folder.name, set())
        # 已完成入账的任务不再解析日志。首轮已入账时，只需检查是否曾创建重试目录。
        if 1 in known and (2 in known or not (folder / "attempt-2").is_dir()):
            continue
        # 历史任务必须已有终态。旧版 result.json 只对应最后一次尝试。
        result = _json(folder / "result.json")
        if not result:
            continue
        job = _json(folder / "job.json")
        if job.get("id") != folder.name or job.get("cli") not in CLI_NAMES:
            continue
        job["session"] = job.get("session") or result.get("session_id")
        count = 2 if result.get("attempts") == 2 or (folder / "attempt-2").is_dir() else 1
        for n in range(1, count + 1):
            if n in known:
                continue
            insert(db, job, n, folder / f"attempt-{n}", result.get("usage") if n == count else None,
                   historical=True)
        # 大量历史记录导入时允许其他进程正常完成任务。
        db.commit()


def _session_costs(db, where, params):
    # 每个会话只选查询范围内最后一份有效快照。续聊、重试和历史回填均不可叠加。
    rows = db.execute("""SELECT session, codebuddy_costs.metrics FROM attempts
                         JOIN codebuddy_costs USING(job,attempt)
                         WHERE session IS NOT NULL AND codebuddy_costs.metrics!='{}' AND """ + " AND ".join(where)
                      + " ORDER BY started DESC, attempt DESC, job DESC", params)
    seen, totals, coverage = set(), {}, {}
    for session, raw in rows:
        if session in seen:
            continue
        seen.add(session)
        counts = json.loads(raw)
        _add(totals, counts)
        _add(coverage, {key: 1 for key in counts})
    return {"scope": "session", "sessions": len(seen), "metrics": totals, "observed_sessions": coverage}


def summarize(db, cli, *, profile=None, model=None, job=None, session=None, since=None, until=None):
    where, params = ["cli=?"], [cli]
    for clause, value in (("profile=?", profile), ("job=?", job), ("session=?", _session(session)),
                          ("started>=?", since), ("started<?", until)):
        if value is not None:
            where.append(clause)
            params.append(value)
    totals, grouped, coverage = {}, {}, {}
    signals = {"rate_limited": 0, "quota_rejected": 0}
    jobs, attempts, unknown = set(), 0, 0
    for row in db.execute("SELECT * FROM attempts WHERE " + " AND ".join(where), params):
        counts = json.loads(row["metrics"])
        limits = {key: counts.pop(key, 0) for key in signals}
        details = json.loads(row["models"]) or {row["model"] or "(default)": counts}
        if model is not None:
            if model not in details:
                continue
            counts = details[model]
            details = {model: counts}
        _add(signals, limits)
        jobs.add(row["job"])
        attempts += 1
        unknown += not counts
        _add(totals, counts)
        _add(coverage, {k: 1 for k in counts})
        for name, item in details.items():
            _add(grouped.setdefault(name, {}), item)
    result = {
        "jobs": len(jobs), "attempts": attempts, "unknown_attempts": unknown,
        "metrics": {k: totals.get(k) for k in METRICS}, "observed_attempts": coverage,
        "by_model": grouped, "limit_signals": signals,
    }
    if cli == "codebuddy" and model is None:
        result["session_costs"] = _session_costs(db, where, params)
    return result
