"""CLI Agent Runner 的持久后台任务、会话绑定及 Git 工作树管理。"""
from __future__ import annotations

import base64
from dataclasses import asdict, replace
import agent_locks
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time

import agent_runtime as core
from agent_adapters import ACCOUNT_UNTESTED, get_adapter
from agent_job_io import Redactor, child_env, execute, identity, matches, orphan_tracker
from agent_probes import require_supported_version
from agent_types import LaunchSpec, Request
from cli_env import (
    DATA_DIR_ENV, DIRECTORY_CLIS_ENV, DIRECTORY_DATA_DIR_ENV, DIRECTORY_FLAG,
    directory_policy, enable_directory_mode, resolve_data_dir,
)

_ID = re.compile(r"ag-\d{8}-\d{6}-[a-f0-9]{6}")
CANCEL_GRACE_SEC = 12
_SESSION = re.compile(r"[\w][\w.:-]{0,255}", re.ASCII)
_MODE = {
    "read": "只读任务，禁止改动文件，把完整成果直接写在回复里。",
    "write": "只修改任务所需的工作目录内文件，运行相应测试。",
    "full": "拥有完整权限，只修改任务所需的文件，不要改系统设置。",
}


def data_dir():
    return resolve_data_dir()


def new_job_id():
    return "ag-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def job_dir(job_id):
    if not isinstance(job_id, str) or not _ID.fullmatch(job_id):
        raise ValueError("任务号格式不合法")
    directory = data_dir() / "jobs" / job_id
    if directory_policy() and directory.resolve() != directory:
        raise ValueError("目录版任务路径不允许符号链接")
    return directory


def _mkdir(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)


def _guard(path):
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    guard = os.fdopen(fd, "r+b")
    try:
        agent_locks.acquire(guard)
    except BaseException:
        guard.close()
        raise
    return guard


def _sessions():
    path = data_dir() / "sessions.json"
    if directory_policy() and path.resolve() != path:
        raise ValueError("目录版会话路径不允许符号链接")
    if not path.exists():
        return {}
    records = core._read_json(path)
    if not isinstance(records, dict):
        raise ValueError("会话记录损坏，无法验证权限与目录")
    return records


def _binding(cli, session):
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("会话号格式无效")
    record = _sessions().get(cli, {}).get(session)
    if not record:
        raise ValueError("此 CLI 没有匹配的 CLI Agent Runner 会话，请开新任务")
    if directory_policy() and not _directory_record(record):
        raise ValueError("目录版只能续聊自己的只读会话")
    return record


def resolve_request(cli: str, prompt: str, cwd: str, mode: str | None = None,
                    model=None, effort=None, session=None, *, worktree=False) -> Request:
    if not isinstance(prompt, str) or not prompt.strip() or "\x00" in prompt:
        raise ValueError("请提供有效的任务书 prompt")
    policy = directory_policy()
    if policy:
        policy.check_job(cli, "read" if mode is None else mode, worktree=worktree)
    path = core.normalize_cwd(cwd)
    if session is not None:
        record = _binding(cli, session)
        if str(path) not in (record["original_cwd"], record["cwd"]):
            raise ValueError("续聊目录与原会话不符")
        if mode is not None and mode != record["mode"]:
            raise ValueError("续聊必须沿用原权限档位，要换档请开新任务")
        mode = record["mode"]
        path = Path(record["cwd"])
        if not path.is_dir() or path.resolve() != path:
            raise ValueError("原会话有效工作目录已失效")
    elif mode is None:
        if cli in ACCOUNT_UNTESTED:
            raise ValueError(f"{ACCOUNT_UNTESTED[cli]} 的新任务须显式指定 mode：read、write 或 full")
        mode = "read" if policy else "full"
    if mode not in _MODE:
        raise ValueError("mode 可选 read、write、full")
    if cli in ACCOUNT_UNTESTED and worktree:
        raise ValueError(f"{ACCOUNT_UNTESTED[cli]} 暂不支持创建工作树")
    get_adapter(cli)
    if mode != "read":
        home = Path.home().resolve()
        if path == Path(path.anchor) or path == home or path in home.parents:
            raise ValueError("写任务的 cwd 必须是具体项目目录")
        if mode == "write" and core._git_toplevel(path) is None:
            raise ValueError("write 模式要求 Git 工作树")
    return Request(cli, prompt, path, mode, model, effort, session)


def _prompt(req):
    instruction = (
        "【调用方说明】你是非交互只读子代理。仅在调用人明确提供的任务与目录范围内查看数据并报告结果。"
        if directory_policy() else
        "【调用方说明】你是非交互子代理，方案已批准，直接完成任务。不要提交、推送、部署或创建分支。"
    )
    lines = [instruction,
             _MODE[req.mode]]
    if req.cli == "claude" and directory_policy() is None:
        lines.append("工作目录有 CLAUDE.md 时先读，并遵循项目约定。")
    if req.cli == "codex" and os.name == "nt" and os.environ.get("CLI_AGENT_RUNNER_WINDOWS_SHELL") == "cmd":
        lines.append(r"Windows SSH 环境。执行命令时请在 exec_command 明确指定 shell=C:\Windows\System32\cmd.exe、login=false，使用 cmd 语法。")
    if req.cli == "codex" and req.mode == "write" and os.name != "nt":
        lines.append("沙箱限制网络与 /tmp，临时文件放入 $TMPDIR。")
    lines.append("做不到的事写进 NOTES。最后四行分别写 STATUS: done | partial | blocked、FILES:、TESTS:、NOTES:。")
    return "\n".join(lines) + "\n\n【任务书】\n" + req.prompt


def _git(top, *args, check=True):
    proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-C", str(top), *map(str, args)],
                          capture_output=True, text=True, timeout=60)
    if check and proc.returncode:
        raise ValueError("Git 工作树操作失败：" + (proc.stderr or proc.stdout).strip())
    return proc


def _lease_alive(directory):
    """独占锁由父进程交给监督者；崩溃时内核释放，不依赖 PID 或命令行。"""
    try:
        with (directory / "supervisor.lock").open("r+b" if os.name == "nt" else "rb") as f:
            try:
                agent_locks.acquire(f, blocking=False)
            except BlockingIOError:
                return True
    except FileNotFoundError:
        pass
    if os.name == "nt":
        import agent_windows
        return agent_windows.alive(directory)
    return False


def _probe(directory):
    if _lease_alive(directory):
        return "running", False
    if os.name == "nt":
        return "lost", False
    table = core._process_table()
    if table is None:
        return "running", True  # 身份未核验前不接管仓库锁
    tracker = orphan_tracker(directory, table)
    if tracker.target_groups(table, core._caller_groups()):
        return "running", True
    return "lost", False


def _lock_file(top):
    locks = data_dir() / "locks"
    _mkdir(locks)
    return locks / hashlib.sha256(os.fsencode(top)).hexdigest()


def _acquire(top, job_id):
    path = _lock_file(top)
    with _guard(path.with_suffix(".guard")):
        if path.exists():
            owner = path.read_text(encoding="utf-8")
            other = job_dir(owner)
            if not (other / "result.json").exists() and _probe(other)[0] == "running":
                raise ValueError(f"该工作树已有写入任务在运行：{owner}")
        core._write_text_atomic(path, job_id)


def _release(top, job_id):
    if not top:
        return
    path = _lock_file(top)
    with _guard(path.with_suffix(".guard")):
        if path.exists() and path.read_text(encoding="utf-8") == job_id:
            path.unlink()


def _timeout():
    try:
        raw = os.environ.get("CLI_AGENT_RUNNER_TIMEOUT") or os.environ.get("AI_CREW_TIMEOUT", "3600")
        value = int(raw)
    except ValueError:
        value = 3600
    return value if value > 0 else 3600


def _allocate():
    _mkdir(data_dir())
    _mkdir(data_dir() / "jobs")
    for _ in range(4):
        directory = job_dir(new_job_id())
        try:
            directory.mkdir(mode=0o700)
            return directory
        except FileExistsError:
            continue
    raise ValueError("无法分配唯一任务号")


def start(request: Request, *, worktree: bool = False, notices: tuple[str, ...] = (),
          on_reserved=None) -> str:
    policy = directory_policy()
    req = resolve_request(request.cli, request.prompt, str(request.cwd), request.mode,
                          request.model, request.effort, request.session, worktree=worktree)
    if policy is None:
        import agent_usage
        notices = (*notices, *agent_usage.check_policy(data_dir(), req.cli, req.mode))
    require_supported_version(req.cli)
    binding = _binding(req.cli, req.session) if req.session is not None else {}
    top = None if policy else core._git_toplevel(req.cwd)
    if worktree and not top:
        raise ValueError("worktree 需要一个 Git 工作树")
    if worktree and req.session and not binding.get("branch"):
        raise ValueError("续聊不能切换工作树，请开新任务")
    if binding.get("branch") and (str(top) != binding["top"] or
                                 _git(top, "symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip() != binding["branch"]):
        raise ValueError("原会话的工作树或分支已改变")
    directory = _allocate()
    job_id = directory.name
    lease = _guard(directory / "supervisor.lock")
    branch = binding.get("branch")
    original = binding.get("original_cwd", str(req.cwd))
    tree_created = branch_created = False
    tree = directory / "worktree"
    source_top = top
    lock = None
    proc = None
    rollback = True
    try:
        if worktree and not binding:
            relative = req.cwd.relative_to(top)
            branch = "cli-agent-runner/" + job_id
            # 先分离检出，只有创建本任务分支成功后才有权在回滚中删除它。
            _git(top, "worktree", "add", "--detach", tree, "HEAD")
            tree_created = True
            _git(tree, "switch", "-c", branch)
            branch_created = True
            effective = (tree / relative).resolve()
            if not effective.is_dir() or not effective.is_relative_to(tree.resolve()):
                raise ValueError("指定子目录不在新工作树的 HEAD 内")
            req = replace(req, cwd=effective)
            top = tree.resolve()
        attempt = directory / "attempt-1"
        _mkdir(attempt)
        req = replace(req, prompt=_prompt(req))
        spec = get_adapter(req.cli).build_launch(req, attempt)
        env = child_env(spec)
        redactor = Redactor(env)
        lock = str(top) if top and req.mode != "read" else None
        job = {"id": job_id, "cli": req.cli, "display_name": get_adapter(req.cli).display_name,
               "original_cwd": original, "cwd": str(req.cwd), "top": str(top) if top else None,
               "branch": branch, "mode": req.mode, "model": req.model, "effort": req.effort,
               "session": req.session, "executable": Path(spec.argv[0]).name,
               "notices": [redactor.text(n) for n in notices], "timeout_sec": _timeout(),
               "created_at": time.time(), "lock": lock}
        if policy:
            job["profile"] = "directory"
        core._write_json_atomic(directory / "job.json", job)
        if lock:
            _acquire(lock, job_id)
        payload = {"prompt": req.prompt, "argv": spec.argv,
                   "stdin": base64.b64encode(spec.stdin).decode("ascii") if spec.stdin is not None else None,
                   "env_keys": spec.env_keys, "env_overrides": spec.env_overrides}
        # 监督进程仅继承运行所需环境。任务书和完整启动参数经匿名管道交接。
        # 重试要从同一可执行文件构造命令，也只放行这个 CLI 的路径覆盖。
        # 使用本次已分配的 <数据根>/jobs/<任务号>，避免监督者重新选择默认目录。
        worker_flags = []
        if policy:
            worker_flags.append(DIRECTORY_FLAG)
            env[DIRECTORY_DATA_DIR_ENV] = str(policy.root)
            env[DIRECTORY_CLIS_ENV] = ",".join(policy.clis)
        else:
            env[DATA_DIR_ENV] = str(directory.parent.parent)
        for name in ("AGY_BIN", "ANTIGRAVITY_BIN"):
            if req.cli == "antigravity" and name in os.environ:
                env[name] = os.environ[name]
        if on_reserved:
            on_reserved(job_id)
        if os.name == "nt":
            import agent_windows
            agent_windows.launch(directory, payload, env)
            rollback = False
            return job_id
        proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), *worker_flags, "--run-job", str(directory)],
                                start_new_session=True, env=env, pass_fds=(lease.fileno(),),
                                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with proc.stdin:
            proc.stdin.write(json.dumps(payload, ensure_ascii=False).encode())
        threading.Thread(target=proc.wait, daemon=True).start()
        rollback = False
        return job_id
    finally:
        if rollback:
            if proc:
                proc.kill()
                proc.wait()
            _release(lock, job_id)
            if tree_created:
                _git(source_top, "worktree", "remove", "--force", tree)
            if branch_created:
                _git(source_top, "branch", "-D", branch)
            lease.close()
            shutil.rmtree(directory)
        else:
            lease.close()


def _directory_record(record):
    return (record.get("profile") == "directory" and record.get("mode") == "read"
            and not record.get("branch") and not record.get("lock"))


def _save_session(job, session):
    if not isinstance(session, str) or not _SESSION.fullmatch(session):
        raise ValueError("CLI 返回了无效的会话号")
    binding = {key: job[key] for key in ("original_cwd", "cwd", "top", "branch", "mode")}
    if directory_policy():
        binding["profile"] = "directory"
    with _guard(data_dir() / "sessions.lock"):
        records = _sessions()
        by_cli = records.setdefault(job["cli"], {})
        if session in by_cli and binding != by_cli[session]:
            raise ValueError("CLI 返回的会话号已绑定其他目录或档位")
        by_cli[session] = binding
        core._write_json_atomic(data_dir() / "sessions.json", records)


def _snap(top, redactor):
    # surrogateescape 解码的 Git 文件名也可在 JSON 中往返。
    return {redactor.text(path): value for path, value in core.snapshot(Path(top)).items()}


def _json(path, data):
    core._write_text_atomic(path, json.dumps(data, ensure_ascii=True))


def _finish(directory, job, result, redactor):
    result["changed"] = None
    if job["lock"]:
        try:
            before = core._read_json(directory / "before.json")
            after = _snap(job["top"], redactor)
            _json(directory / "after.json", after)
            if isinstance(before, dict):
                result["changed"] = core.changed_files(before, after)
        except Exception as exc:
            result["snapshot_error"] = str(exc)
    with _guard(directory / "state.lock"):
        if (directory / "result.json").exists():
            return
        if (directory / "cancel").exists() and result["state"] != "timeout":
            result["state"] = "cancelled"
        if result["state"] == "done" and result.get("session_id"):
            try:
                _save_session(job, result["session_id"])
            except (OSError, ValueError) as exc:
                result.update(state="failed", error=str(exc))
        if result["state"] != "done":
            result["session_id"] = None
        result["finished_at"] = time.time()
        result = redactor.clean(result)
        if result.get("answer"):
            core._write_text_atomic(directory / "last_message.txt", result["answer"])
        _json(directory / "result.json", result)
    _release(job["lock"], job["id"])


def run_job(directory):
    os.umask(0o077)
    redactor = Redactor.for_runner()
    policy = directory_policy()
    if policy and directory != job_dir(directory.name):
        raise ValueError("非法的目录版任务路径")
    job = core._read_json(directory / "job.json")
    if not isinstance(job, dict):
        raise ValueError("任务记录不可用")
    if policy and not _directory_record(job):
        raise ValueError("目录版只运行自己的只读任务")
    result = {"state": "failed", "exit_code": None, "error": None}
    cancelled = False

    def cancel(*_):
        nonlocal cancelled
        cancelled = True

    signal.signal(signal.SIGTERM, cancel)
    deadline = time.monotonic() + max(0, job["timeout_sec"] - (time.time() - job["created_at"]))

    def stop_state():
        if cancelled or (directory / "cancel").exists():
            return "cancelled"
        if time.monotonic() >= deadline:
            return "timeout"
        return None

    try:
        run = execute
        if os.name == "nt":
            import agent_windows
            run = agent_windows.execute
        else:
            record = identity(os.getpid(), core._process_table())
            if not record:
                raise RuntimeError("无法核验监督进程身份")
            _json(directory / "supervisor.json", record)
        payload = json.load(sys.stdin)
        if policy is None:
            spec = LaunchSpec(payload["argv"], base64.b64decode(payload["stdin"]) if payload["stdin"] is not None else None,
                              tuple(payload["env_keys"]), payload["env_overrides"])
        req = Request(job["cli"], payload["prompt"], Path(job["cwd"]), job["mode"],
                      job["model"], job["effort"], job["session"])
        adapter = get_adapter(req.cli)
        protected = set() if os.name == "nt" else core._caller_groups()
        if job["lock"]:
            _json(directory / "before.json", _snap(job["top"], redactor))
        for number in (1, 2):
            state = stop_state()
            if state:
                result["state"] = state
                break
            attempt = directory / f"attempt-{number}"
            if number == 2:
                _mkdir(attempt)
            if policy:
                policy.check_job(req.cli, req.mode)
            if policy or number == 2:
                spec = adapter.build_launch(req, attempt)
            parsed = None
            result.update(attempts=number, usage=None)
            try:
                code, state = run(directory, attempt, spec, req, stop_state, protected)
                result.update(exit_code=code)
                if state:
                    result["state"] = state
                    break
                parsed = adapter.parse_result(attempt, code)
                result.update(asdict(parsed))
            finally:
                if policy is None:
                    # 取消、超时和重试也可能产生消耗。账本异常不能覆盖 CLI 的真实结果。
                    try:
                        import agent_usage
                        attempt_job = dict(job)
                        if parsed and parsed.session_id:
                            attempt_job["session"] = parsed.session_id
                        agent_usage.record_attempt(directory.parent.parent, attempt_job, number, attempt,
                                                   parsed.usage if parsed else None)
                    except Exception as exc:
                        result["usage_error"] = "用量记录失败（" + type(exc).__name__ + "）"
            requires_session = req.session is not None or req.cli in ACCOUNT_UNTESTED
            if (requires_session and not code and not parsed.error and parsed.answer
                    and (not parsed.session_id or (req.session is not None and parsed.session_id != req.session))):
                result.update(answer=None, session_id=None, error="CLI 没有返回预期的会话号")
            if parsed.retry_reason and req.cli == "antigravity" and req.mode == "read" and number == 1:
                if deadline - time.monotonic() >= 60:
                    req = replace(req, prompt=req.prompt + "\n\n刚才有操作被拒绝：" + parsed.retry_reason +
                                  "。禁止再次使用这些工具。根据已有材料直接用文字作答。")
                    continue
                result["error"] = "没有自动重试（剩余时间不到 60 秒）：" + (parsed.error or parsed.retry_reason)
            if number == 2 and result["error"]:
                result["error"] = "已自动重试一次，仍然失败：" + result["error"]
            result["state"] = "failed" if code or result["error"] or not parsed.answer else "done"
            break
    except Exception as exc:
        result.update(state=stop_state() or "failed", error=redactor.text(str(exc)))
    finally:
        for tmp in directory.glob("attempt-*/tmp"):
            shutil.rmtree(tmp, ignore_errors=True)
        _finish(directory, job, result, redactor)
    return 0


def job_status(job_id):
    directory = job_dir(job_id)
    job = core._read_json(directory / "job.json")
    if not isinstance(job, dict) or (directory_policy() and not _directory_record(job)):
        raise ValueError(f"找不到任务 {job_id}")
    result = core._read_json(directory / "result.json")
    orphaned = False
    if result is None:
        state, orphaned = _probe(directory)
        # 监督进程可能恰好在身份探测之前交付结果并退出。
        result = core._read_json(directory / "result.json")
    if result is not None:
        state = result["state"]
        orphaned = False
    finish = result["finished_at"] if result else time.time()
    return {"id": job_id, "state": state, "orphaned": orphaned, "job": job, "result": result,
            "changed": result.get("changed") if result else None,
            "elapsed": max(0, finish - job["created_at"])}


def wait_job(job_id, wait_sec):
    deadline = time.monotonic() + min(1500, max(0, wait_sec))
    while True:
        status = job_status(job_id)
        remaining = deadline - time.monotonic()
        if status["state"] != "running" or remaining <= 0 or status["orphaned"]:
            return status
        time.sleep(min(remaining, .1))


def _signal_supervisor(directory, sig):
    record = core._read_json(directory / "supervisor.json")
    if not matches(record, core._process_table()) or record["pgid"] in core._caller_groups():
        return False
    try:
        command = core._ps("-ww", "-o", "command=", "-p", str(record["pid"]),
                           locale="en_US.UTF-8", timeout=3)
        flags = f" {DIRECTORY_FLAG}" if directory_policy() else ""
        suffix = f"{Path(__file__).resolve()}{flags} --run-job {directory}"
        if command.stdout.rstrip().endswith(suffix) and matches(record, core._process_table()):
            os.kill(record["pid"], sig)
            return True
    except (OSError, subprocess.SubprocessError):
        pass
    return False


def cancel_job(job_id):
    directory = job_dir(job_id)
    status = job_status(job_id)
    if status["result"]:
        return status
    with _guard(directory / "state.lock"):
        if not (directory / "result.json").exists():
            core._write_text_atomic(directory / "cancel", "")
    deadline = time.monotonic() + CANCEL_GRACE_SEC
    while _lease_alive(directory) and not (directory / "result.json").exists() and time.monotonic() < deadline:
        time.sleep(.08)
    if not (directory / "result.json").exists() and _lease_alive(directory):
        # 正常取消走监督者的有序收尾。只有卡死超过宽限期才核对身份并回收监督者。
        if os.name == "nt":
            import agent_windows
            signalled = agent_windows.terminate(directory)
        else:
            signalled = _signal_supervisor(directory, signal.SIGKILL)
        if signalled:
            end = time.monotonic() + 2
            while _lease_alive(directory) and time.monotonic() < end:
                time.sleep(.05)
    if not (directory / "result.json").exists() and not _lease_alive(directory):
        # 同一孤儿任务的多个取消方只允许一个进程进行清理和末次快照。
        with _guard(directory / "recover.lock"):
            if not (directory / "result.json").exists():
                if os.name != "nt":
                    table = core._process_table()
                    if table is None:
                        raise ValueError("暂时无法验证孤儿进程身份，请再次取消任务")
                    tracker = orphan_tracker(directory, table)
                    root = core._read_json(directory / "cli.json")
                    core._terminate(tracker, core._caller_groups(), lambda: matches(root, core._process_table()))
                for tmp in directory.glob("attempt-*/tmp"):
                    shutil.rmtree(tmp, ignore_errors=True)
                _finish(directory, status["job"], {"state": "cancelled", "exit_code": None,
                        "error": "监督进程已退出，已按记录清理可核验的进程"}, Redactor.for_runner())
    return job_status(job_id)


def format_status(status):
    job, state = status["job"], status["state"]
    result = status["result"] or {}
    labels = {"running": "⏳ {} 运行中", "done": "✅ {} 完成", "failed": "❌ {} 失败",
              "timeout": "❌ {} 超时", "cancelled": "❌ {} 已取消", "lost": "❌ {} 中断"}
    directory = status.get("directory") or job_dir(job["id"])
    lines = [f"{labels[state].format(job['display_name'])} · {job['mode']} · 模型 {job['model'] or 'CLI 默认'}"
             f" · 请求的推理强度 {job['effort'] or 'CLI 默认'} · 用时 {status['elapsed']:.0f}s",
             f"任务号：{job['id']}"]
    lines.extend(job.get("notices", ()))
    if job["branch"]:
        lines += [f"原目录：{job['original_cwd']}", f"有效目录：{job['cwd']}", f"工作树分支：{job['branch']}",
                  "工作树从 HEAD 建立，原检出未提交的改动未复制。"]
    if status["orphaned"]:
        lines.append("监督进程已不在，任务超时无法自动执行，请取消任务。")
    if state == "running":
        lines += [f'取结果：agent(job="{job["id"]}", wait_sec=120)', f'取消：agent(job="{job["id"]}", cancel=true)']
        return "\n".join(lines)
    session = result.get("session_id") if state == "done" else None
    if session:
        lines.append(f"会话号：{session}")
    answer = result.get("answer") or ""
    verdict = core.parse_status_line(answer) if state == "done" else None
    lines.append("状态：" + (verdict or state))
    if job["mode"] != "read":
        changed = status["changed"]
        if changed is None:
            reason = result.get("snapshot_error") or ("工作目录在 Git 外" if not job["top"] else "缺少工作区快照")
            lines.append(f"改动文件：无法统计（{reason}）")
        else:
            lines.append(f"改动文件（{len(changed)}）：{'、'.join(changed) if changed else '无'}")
        if job["mode"] == "full":
            lines.append("仓库外改动无法统计。full 可提交，仓库内请核对 git log。")
    if result.get("usage_error"):
        lines.append(result["usage_error"])
    if result.get("usage"):
        lines.append("用量：" + json.dumps(result["usage"], ensure_ascii=False))
    if result.get("error"):
        lines.append("错误：" + result["error"])
    if answer:
        rows = answer.splitlines()
        shown = answer if len(rows) <= 80 else "\n".join(rows[:40]) + f"\n……（共 {len(rows)} 行，全文见 {directory}/last_message.txt）"
        lines += ["", shown]
    if session:
        node_arg = f'node="{status["node"]}", ' if "node" in status else ""
        lines.append(f'续聊：agent({node_arg}cli={json.dumps(job["cli"])}, session={json.dumps(session)}, '
                     f'cwd={json.dumps(job["cwd"], ensure_ascii=False)}, mode={json.dumps(job["mode"])}, prompt="…")')
    lines.append(f"日志目录：{directory}")
    return "\n".join(lines)


if __name__ == "__main__":
    argv = sys.argv[1:]
    if argv[:1] == [DIRECTORY_FLAG]:
        enable_directory_mode()
        argv = argv[1:]
    if len(argv) == 2 and argv[0] == "--run-job":
        sys.exit(run_job(Path(argv[1])))
