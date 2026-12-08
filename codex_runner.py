"""把本机的 Codex CLI 当子代理调用：命令行拼装、参数校验、工作区快照、事件流解析。

安全约定：
- 拼出来的命令行永远带 --ignore-user-config、显式沙箱和 approval_policy="never"；
- 永远不出现 danger-full-access 和任何 --dangerously-* 参数；
- 调用方传入的会话号、分支名、模型名先过白名单正则，不能被当成命令行参数。

前半部分是不涉及进程管理的纯函数；后半部分是后台任务、监督进程、写入锁和结果排版。
监督进程用 `python codex_runner.py --run-job <任务目录>` 启动，和调用它的服务进程互不依赖。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Mapping

import cli_env

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_EFFORT = "medium"
DEFAULT_WAIT_SEC = 30
MAX_WAIT_SEC = 1500
SANDBOX_BY_MODE = {"read": "read-only", "write": "workspace-write"}

# 传给子进程的环境变量白名单，其余一律不带
ENV_KEEP = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
            "CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy")

_DEFAULT_TIMEOUT_SEC = 3600
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,199}")
_MODEL_LINE_RE = re.compile(r'^\s*model\s*=\s*"([^"]+)"', re.MULTILINE)
_STATUS_RE = re.compile(r"^STATUS:\s*(.+)$", re.MULTILINE)
_JOB_ID_RE = re.compile(r"cx-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")

CANCEL_GRACE_SEC = 10   # 取消时等监督进程自己收尾的秒数（测试会改小）
_POLL_SEC = 0.5         # 监督进程和等待循环的轮询间隔
_TERM_GRACE_SEC = 5     # SIGTERM 之后等多久再 SIGKILL
_STARTUP_GRACE_SEC = 15 # 任务刚建好、监督进程还没来得及写 pid 的宽限期


class CodexError(Exception):
    """消息直接给调用方看。"""


# ---------------------------------------------------------------------------
# 配置（每次调用现算，方便测试改环境变量）
# ---------------------------------------------------------------------------

def jobs_dir() -> Path:
    """任务目录：环境变量 AI_CREW_CODEX_JOBS_DIR，否则 ~/.claude/reviews/codex_jobs。"""
    override = os.environ.get("AI_CREW_CODEX_JOBS_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude" / "reviews" / "codex_jobs"


def job_timeout() -> int:
    """单个任务的最长运行秒数：环境变量 AI_CREW_CODEX_TIMEOUT，否则 3600。"""
    raw = os.environ.get("AI_CREW_CODEX_TIMEOUT", "").strip()
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_TIMEOUT_SEC
    return value if value > 0 else _DEFAULT_TIMEOUT_SEC


def default_model() -> str | None:
    """读 $CODEX_HOME/config.toml 顶层的 model。

    只看第一个以 [ 开头的行之前的部分，不整体解析 TOML，
    因为后面的分节里可能有密钥。
    """
    home = os.environ.get("CODEX_HOME", "").strip()
    base = Path(home).expanduser() if home else Path.home() / ".codex"
    try:
        text = (base / "config.toml").read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    top: list[str] = []
    for line in text.splitlines():
        if line.lstrip().startswith("["):
            break
        top.append(line)
    match = _MODEL_LINE_RE.search("\n".join(top))
    return match.group(1) if match else None


def child_env(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """子进程环境：只保留白名单里存在的键，PATH 补全常见目录。"""
    source = os.environ if environ is None else environ
    env = {key: source[key] for key in ENV_KEEP if key in source}
    env["PATH"] = cli_env.normalized_path(source.get("PATH", ""))
    return env


# ---------------------------------------------------------------------------
# 参数校验
# ---------------------------------------------------------------------------

def validate_token(value: str, what: str) -> str:
    """会话号、模型名：字母数字开头，只允许 . _ : - 四种符号。"""
    if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
        raise CodexError(f"{what} 格式不合法：只允许字母、数字和 . _ : -，且必须以字母或数字开头，最长 128 个字符")
    return value


def validate_ref(value: str) -> str:
    """提交号、分支名：字母数字开头，允许 . _ / @ ^ ~ -。"""
    if not isinstance(value, str) or not _REF_RE.fullmatch(value):
        raise CodexError("提交号或分支名格式不合法：只允许字母、数字和 . _ / @ ^ ~ -，且必须以字母或数字开头，最长 200 个字符")
    return value


def validate_effort(value: str) -> str:
    if value not in EFFORTS:
        raise CodexError(f"推理强度 {value!r} 不合法，可选：{', '.join(EFFORTS)}")
    return value


# ---------------------------------------------------------------------------
# 命令行拼装
# ---------------------------------------------------------------------------

_PREAMBLE = """【调用方说明 —— 优先于其他全局约定】
你是被另一个代理以非交互方式调用的子代理，本轮没有人能回答你的提问。
- 方案已经批准：直接完成下面的任务，不要只给方案，不要等待确认。
- 不要执行 git commit、git push，不要新建分支或 PR；不要做签名构建、装机部署这类任务书以外的动作。
- {mode_line}
- 做不到的事（没有网络、没有权限等）不要反复重试，写进 NOTES。
- 最后一条消息必须以这四行结尾，每行一项：
STATUS: done | partial | blocked
FILES: 改动过的文件，逗号分隔；没有就写 none
TESTS: 运行过的测试命令和结果；没有就写 none
NOTES: 需要调用方知道的事；没有就写 none

【任务书】
"""

_MODE_LINES = {
    "read": "当前是只读沙箱：只做分析和回答，不要修改任何文件。",
    "write": "当前沙箱只允许改动工作目录内的文件，没有网络：直接修改文件完成任务，并运行任务书要求的测试。",
}


def build_preamble(mode: str) -> str:
    """拼在任务书前面的调用方说明。mode 是 read 或 write。"""
    if mode not in _MODE_LINES:
        raise CodexError(f"模式 {mode!r} 不合法，可选：{', '.join(_MODE_LINES)}")
    return _PREAMBLE.format(mode_line=_MODE_LINES[mode])


def base_flags(model: str | None, effort: str, last_message: Path) -> list[str]:
    """三种子命令共用的参数：不读用户配置、不要求在 git 仓库里、事件流走 JSON。"""
    flags = ["--ignore-user-config", "--skip-git-repo-check"]
    if model:
        flags += ["-m", model]
    flags += [
        "-c", f'model_reasoning_effort="{effort}"',
        "-c", 'approval_policy="never"',
        "--json", "-o", str(last_message),
    ]
    return flags


def build_exec_argv(codex: str, *, sandbox: str, model: str | None, effort: str, last_message: Path) -> list[str]:
    """新会话。提示词走标准输入（末尾的 -），工作目录靠子进程 cwd 指定。"""
    return [codex, "exec", *base_flags(model, effort, last_message), "-s", sandbox, "-"]


def build_resume_argv(codex: str, *, session: str, sandbox: str, model: str | None, effort: str,
                      last_message: Path) -> list[str]:
    """续聊。exec resume 没有 -s 参数，沙箱只能走 -c sandbox_mode。"""
    return [codex, "exec", "resume", *base_flags(model, effort, last_message),
            "-c", f'sandbox_mode="{sandbox}"', session, "-"]


def build_review_argv(codex: str, *, target: str, ref: str | None, model: str | None, effort: str,
                      last_message: Path) -> list[str]:
    """代码评审，固定只读沙箱。--uncommitted、--commit、--base 不能和提示词同时出现。"""
    if target == "uncommitted":
        target_args = ["--uncommitted"]
    elif target == "commit" and ref:
        target_args = ["--commit", ref]
    elif target == "base" and ref:
        target_args = ["--base", ref]
    elif target == "custom":
        target_args = ["-"]
    else:
        raise CodexError(f"评审对象 {target!r} 不合法，或缺少提交号/分支名")
    return [codex, "exec", "review", *base_flags(model, effort, last_message),
            "-c", 'sandbox_mode="read-only"', *target_args]


# ---------------------------------------------------------------------------
# 工作目录与工作区快照
# ---------------------------------------------------------------------------

def normalize_cwd(cwd: str) -> Path:
    """展开 ~，要求绝对路径、存在且是目录，返回 resolve() 后的真实路径。"""
    path = Path(str(cwd)).expanduser()
    if not path.is_absolute():
        raise CodexError(f"工作目录必须是绝对路径：{cwd}")
    if not path.exists():
        raise CodexError(f"工作目录不存在：{cwd}")
    if not path.is_dir():
        raise CodexError(f"工作目录不是目录：{cwd}")
    return path.resolve()


def _git_toplevel(cwd: Path) -> Path | None:
    try:
        result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    top = result.stdout.strip()
    if result.returncode != 0 or not top:
        return None
    return Path(top).resolve()


def check_write_target(cwd: Path) -> Path:
    """写模式的工作目录检查（入参已规范化）：不能是根、家目录或其上级，必须在 git 仓库里。

    返回仓库顶层目录的真实路径。
    """
    home = Path.home().resolve()
    if cwd == Path(cwd.anchor) or cwd == home or cwd in home.parents:
        raise CodexError(f"写模式不允许把 {cwd} 当工作目录：请指定具体的项目目录")
    top = _git_toplevel(cwd)
    if top is None:
        raise CodexError(f"写模式要求工作目录在 git 仓库里（改动靠 git 追踪）：{cwd}")
    return top


def snapshot(cwd: Path) -> dict[str, str]:
    """工作区快照：{相对仓库顶层的路径: "XY:大小:mtime_ns"}，文件不存在时是 "XY:gone"。"""
    top = _git_toplevel(cwd)
    if top is None:
        raise CodexError(f"不在 git 仓库里，无法拍快照：{cwd}")
    try:
        result = subprocess.run(
            ["git", "-C", str(cwd), "status", "--porcelain=v1", "-z", "--untracked-files=all", "--", "."],
            capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CodexError(f"git status 失败：{exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise CodexError(f"git status 失败：{detail}")
    fields = result.stdout.decode("utf-8", "surrogateescape").split("\0")
    snap: dict[str, str] = {}
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        xy, rel = entry[:2], entry[3:]
        if "R" in xy or "C" in xy:
            i += 1  # 重命名和复制后面多跟一个原路径字段，跳过
        try:
            st = (top / rel).stat()
            snap[rel] = f"{xy}:{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            snap[rel] = f"{xy}:gone"
    return snap


def changed_files(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """两次快照里值不同或只在一边出现的路径，排序后返回。"""
    return sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p))


# ---------------------------------------------------------------------------
# 事件流解析
# ---------------------------------------------------------------------------

def parse_events(path: Path) -> dict:
    """解析 codex exec --json 输出的事件流文件。不是 JSON 的行跳过；文件不存在时各项为空。"""
    out: dict = {"session": None, "usage": None, "file_changes": [], "commands": 0,
                 "errors": [], "last_agent_message": None}
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    seen: set[str] = set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if not isinstance(event, dict):
            continue
        etype = event.get("type")
        if etype == "thread.started":
            out["session"] = event.get("thread_id")
        elif etype == "turn.completed":
            out["usage"] = event.get("usage")
        elif etype == "turn.failed":
            err = event.get("error")
            message = err.get("message") if isinstance(err, dict) else None
            if message:
                out["errors"].append(message)
        elif etype == "error":
            if event.get("message"):
                out["errors"].append(event["message"])
        elif etype == "item.completed":
            item = event.get("item")
            if not isinstance(item, dict):
                continue
            itype = item.get("type")
            if itype == "file_change":
                for change in item.get("changes") or []:
                    p = change.get("path") if isinstance(change, dict) else None
                    if p and p not in seen:
                        seen.add(p)
                        out["file_changes"].append(p)
            elif itype == "command_execution":
                out["commands"] += 1
            elif itype == "error":
                message = item.get("message") or item.get("text")
                if message:
                    out["errors"].append(message)
            elif itype == "agent_message":
                if item.get("text") is not None:
                    out["last_agent_message"] = item["text"]
    return out


def parse_status_line(message: str) -> str | None:
    """取消息里最后一个 STATUS: 行的值，没有返回 None。"""
    matches = _STATUS_RE.findall(message or "")
    return matches[-1].strip() if matches else None


# ---------------------------------------------------------------------------
# 任务目录、写入锁、进程认领
# ---------------------------------------------------------------------------

def new_job_id() -> str:
    return "cx-" + time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def job_dir(job_id: str) -> Path:
    """任务号必须符合固定格式，防止路径穿越。"""
    if not isinstance(job_id, str) or not _JOB_ID_RE.fullmatch(job_id):
        raise CodexError(f"任务号格式不合法：{job_id!r}")
    return jobs_dir().absolute() / job_id


def _write_json_atomic(path: Path, data) -> None:
    """先写临时文件再改名，读的人要么看到旧的要么看到完整的新文件。"""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_pid(path: Path) -> int | None:
    try:
        pid = int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None
    return pid if pid > 0 else None


def _pid_belongs(pid: int, directory: Path) -> bool:
    """进程还在，并且命令行里带着本任务的目录。进程号会被系统复用，发信号和判断存活前都要先过这一关。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass  # 进程存在但不是我们的；下面看命令行
    except OSError:
        return False
    try:
        result = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return str(directory) in result.stdout


def lock_path(top: Path) -> Path:
    return jobs_dir() / "locks" / (hashlib.sha1(str(top).encode("utf-8")).hexdigest() + ".lock")


def _guarded(top: Path):
    """打开守护文件并加排他锁；返回文件对象，关闭它就解锁。"""
    path = lock_path(top)
    path.parent.mkdir(parents=True, exist_ok=True)
    guard = open(path.with_name(path.name + ".guard"), "a")
    try:
        fcntl.flock(guard, fcntl.LOCK_EX)
    except OSError:
        guard.close()
        raise
    return guard


def acquire_lock(top: Path, job_id: str) -> None:
    """同一个仓库同时只允许一个写入任务。持有者不在跑就接管。"""
    path = lock_path(top)
    try:
        guard = _guarded(top)
    except OSError as exc:
        raise CodexError(f"无法加写入锁：{exc}") from exc
    with guard:
        try:
            holder = path.read_text(encoding="utf-8").strip()
        except OSError:
            holder = ""
        if holder and holder != job_id and _JOB_ID_RE.fullmatch(holder):
            holder_dir = jobs_dir().absolute() / holder
            if _quick_state(holder_dir) == "running":
                raise CodexError(f"该仓库已有写入任务在运行：{holder}。等它结束，"
                                 f"或用 job=\"{holder}\", cancel=true 取消它。")
        try:
            path.write_text(job_id, encoding="utf-8")
        except OSError as exc:
            raise CodexError(f"无法写入锁文件：{exc}") from exc


def release_lock(top: Path | str, job_id: str) -> None:
    """只在锁文件内容是自己的任务号时才删；重复调用、锁已没了都不报错。"""
    try:
        path = lock_path(Path(top))
        with _guarded(Path(top)):
            if path.read_text(encoding="utf-8").strip() == job_id:
                path.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 启动任务
# ---------------------------------------------------------------------------

def _find_codex() -> str:
    codex = cli_env.find_bin("codex", "CODEX_BIN")
    if codex is None:
        raise CodexError(f"找不到 codex 命令。查找过的 PATH：{cli_env.normalized_path()}。"
                         "可以用环境变量 CODEX_BIN 指定完整路径。")
    return codex


def start(kind: str, *, prompt: str | None = None, cwd: str | None = None, mode: str = "read",
          model: str | None = None, effort: str = DEFAULT_EFFORT, session: str | None = None,
          target: str | None = None, ref: str | None = None) -> str:
    """校验参数、建任务目录、（写模式）加锁、启动监督进程，返回任务号。校验失败不留任何痕迹。"""
    if kind not in ("exec", "resume", "review"):
        raise CodexError(f"任务类型 {kind!r} 不合法")
    if not cwd:
        raise CodexError("缺少参数 cwd：需要给出工作目录（绝对路径）")
    cwd_path = normalize_cwd(cwd)
    validate_effort(effort)
    if model:
        validate_token(model, "模型名")
    chosen_model = model or default_model()

    top: Path | None = None
    prompt_text: str | None = None
    if kind == "review":
        if _git_toplevel(cwd_path) is None:
            raise CodexError(f"代码评审要求工作目录在 git 仓库里：{cwd_path}")
        if target not in ("uncommitted", "commit", "base", "custom"):
            raise CodexError(f"评审对象 {target!r} 不合法，可选：uncommitted、commit、base、custom")
        if target in ("commit", "base"):
            if not ref:
                raise CodexError(f"target={target} 需要同时给出 ref（提交号或分支名）")
            validate_ref(ref)
        if target == "custom":
            if not prompt or not prompt.strip():
                raise CodexError("缺少参数 prompt：target=custom 需要写明审查说明")
            prompt_text = "只读审查，不要修改任何文件。\n\n" + prompt
        elif prompt:
            raise CodexError("Codex 不允许同时指定审查对象和自定义说明。"
                             "要自定义说明请用 target=custom，并在说明里写清要审查什么。")
        mode = "read"
    else:
        if not prompt or not prompt.strip():
            raise CodexError("缺少参数 prompt：需要写明任务")
        if mode not in SANDBOX_BY_MODE:
            raise CodexError(f"模式 {mode!r} 不合法，可选：{', '.join(SANDBOX_BY_MODE)}")
        if kind == "resume":
            if not session:
                raise CodexError("缺少参数 session：续聊需要会话号")
            validate_token(session, "会话号")
        if mode == "write":
            top = check_write_target(cwd_path)
        prompt_text = build_preamble(mode) + prompt
    codex = _find_codex()

    sandbox = SANDBOX_BY_MODE[mode]
    job_id = new_job_id()
    directory = job_dir(job_id)
    last_message = directory / "last_message.txt"
    if kind == "exec":
        argv = build_exec_argv(codex, sandbox=sandbox, model=chosen_model, effort=effort, last_message=last_message)
    elif kind == "resume":
        argv = build_resume_argv(codex, session=session, sandbox=sandbox, model=chosen_model, effort=effort,
                                 last_message=last_message)
    else:
        argv = build_review_argv(codex, target=target, ref=ref, model=chosen_model, effort=effort,
                                 last_message=last_message)

    job = {"id": job_id, "kind": kind, "tool": "codex_review" if kind == "review" else "codex",
           "cwd": str(cwd_path), "top": str(top) if top else None, "mode": mode, "sandbox": sandbox,
           "model": chosen_model, "effort": effort, "session": session, "target": target, "ref": ref,
           "argv": argv, "has_prompt": prompt_text is not None, "created_at": time.time(),
           "timeout_sec": job_timeout()}
    try:
        directory.mkdir(parents=True)
        _write_json_atomic(directory / "job.json", job)
        if prompt_text is not None:
            (directory / "prompt.txt").write_text(prompt_text, encoding="utf-8")
    except OSError as exc:
        shutil.rmtree(directory, ignore_errors=True)
        raise CodexError(f"无法创建任务目录：{exc}") from exc

    # 先写 job.json 再加锁：别的调用方判断持有者是否还在跑时要读它
    if top is not None:
        try:
            acquire_lock(top, job_id)
        except CodexError:
            shutil.rmtree(directory, ignore_errors=True)
            raise
    try:
        with open(directory / "supervisor.log", "ab") as log:
            proc = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "--run-job", str(directory)],
                                    stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        (directory / "supervisor.pid").write_text(str(proc.pid), encoding="utf-8")
    except OSError as exc:
        if top is not None:
            release_lock(top, job_id)
        shutil.rmtree(directory, ignore_errors=True)
        raise CodexError(f"无法启动监督进程：{exc}") from exc
    threading.Thread(target=proc.wait, daemon=True).start()  # 回收监督进程，避免僵尸
    return job_id


# ---------------------------------------------------------------------------
# 监督进程
# ---------------------------------------------------------------------------

def _terminate_group(proc: subprocess.Popen) -> None:
    """对 codex 的整个进程组发 SIGTERM，5 秒后还在就 SIGKILL。
    本机的 codex 是 node 包装脚本，真正干活的是它的子进程，只杀包装脚本会留下子进程。"""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        pass
    deadline = time.monotonic() + _TERM_GRACE_SEC
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        proc.wait()


def run_job(directory: Path) -> int:
    """监督进程主体：启动 codex、盯着它、收尾。永远返回 0，结果写在 result.json 里。"""
    directory = Path(directory)
    job = _read_json(directory / "job.json")
    if not isinstance(job, dict):
        return 0
    job_id = job["id"]
    top = job.get("top")
    write_mode = job["mode"] == "write" and top
    cancelled = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: cancelled.__setitem__("flag", True))
    (directory / "supervisor.pid").write_text(str(os.getpid()), encoding="utf-8")

    started_at = time.time()
    result = {"exit_code": None, "timed_out": False, "cancelled": False,
              "started_at": started_at, "finished_at": None, "error": None}
    try:
        try:
            if write_mode:
                _write_json_atomic(directory / "before.json", snapshot(Path(job["cwd"])))
            stdin = open(directory / "prompt.txt", "rb") if job["has_prompt"] else subprocess.DEVNULL
            try:
                with open(directory / "events.jsonl", "wb") as out, open(directory / "stderr.log", "wb") as err:
                    proc = subprocess.Popen(job["argv"], cwd=job["cwd"], stdin=stdin, stdout=out, stderr=err,
                                            env=child_env(), start_new_session=True)
            finally:
                if stdin is not subprocess.DEVNULL:
                    stdin.close()
            (directory / "codex.pid").write_text(str(proc.pid), encoding="utf-8")
            while proc.poll() is None:
                if cancelled["flag"]:
                    result["cancelled"] = True
                    _terminate_group(proc)
                    break
                if time.time() - started_at > job["timeout_sec"]:
                    result["timed_out"] = True
                    _terminate_group(proc)
                    break
                time.sleep(_POLL_SEC)
            result["exit_code"] = proc.returncode
        except Exception as exc:  # 启动失败、快照失败等：记进 result，不让监督进程崩掉
            result["error"] = f"{type(exc).__name__}: {exc}"
        if write_mode:
            try:
                _write_json_atomic(directory / "after.json", snapshot(Path(job["cwd"])))
            except Exception as exc:
                result["error"] = result["error"] or f"收尾快照失败：{exc}"
        if top:
            release_lock(top, job_id)
        result["finished_at"] = time.time()
        _write_json_atomic(directory / "result.json", result)
    finally:
        if top:
            release_lock(top, job_id)
    return 0


# ---------------------------------------------------------------------------
# 状态、等待、取消
# ---------------------------------------------------------------------------

def _read_last_message(directory: Path) -> str | None:
    try:
        return (directory / "last_message.txt").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _quick_state(directory: Path) -> str:
    """只算状态，不解析事件流。目录或 job.json 不存在算 lost。"""
    job = _read_json(directory / "job.json")
    if not isinstance(job, dict):
        return "lost"
    result = _read_json(directory / "result.json")
    if isinstance(result, dict):
        if result.get("cancelled"):
            return "cancelled"
        if result.get("timed_out"):
            return "timeout"
        message = _read_last_message(directory)
        if result.get("exit_code") == 0 and message is not None and message.strip():
            return "done"
        return "failed"
    pid = _read_pid(directory / "supervisor.pid")
    if pid is not None and _pid_belongs(pid, directory):
        return "running"
    created = job.get("created_at")
    if isinstance(created, (int, float)) and time.time() - created < _STARTUP_GRACE_SEC:
        return "running"
    return "lost"


def _existing_dir(job_id: str) -> Path:
    directory = job_dir(job_id)
    if not (directory / "job.json").is_file():
        raise CodexError(f"没有这个任务号：{job_id}")
    return directory


def _changed_list(directory: Path, job: dict, events: dict) -> list[str]:
    if job.get("mode") != "write":
        return []
    before, after = _read_json(directory / "before.json"), _read_json(directory / "after.json")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return []
    changed = set(changed_files(before, after))
    top = Path(job["top"]).resolve() if job.get("top") else None
    for raw in events["file_changes"]:
        path = (Path(job["cwd"]) / raw).resolve()
        if top is not None and path.is_relative_to(top):
            changed.add(str(path.relative_to(top)))
        else:
            changed.add(str(path))
    return sorted(changed)


def job_status(job_id: str) -> dict:
    directory = _existing_dir(job_id)
    job = _read_json(directory / "job.json") or {}
    state = _quick_state(directory)
    result = _read_json(directory / "result.json")
    result = result if isinstance(result, dict) else None
    events = parse_events(directory / "events.jsonl")
    if result and result.get("finished_at") and result.get("started_at"):
        elapsed = result["finished_at"] - result["started_at"]
    else:
        elapsed = time.time() - job.get("created_at", time.time())
    return {"id": job_id, "state": state, "job": job, "result": result, "elapsed": elapsed,
            "events": events, "last_message": _read_last_message(directory),
            "changed": _changed_list(directory, job, events)}


def wait_job(job_id: str, wait_sec: float) -> dict:
    directory = _existing_dir(job_id)
    deadline = time.monotonic() + wait_sec
    while _quick_state(directory) == "running" and time.monotonic() < deadline:
        time.sleep(min(_POLL_SEC, max(0.0, deadline - time.monotonic())))
    return job_status(job_id)


def _kill_group_if_ours(pid_file: Path, directory: Path) -> None:
    pid = _read_pid(pid_file)
    if pid is not None and _pid_belongs(pid, directory):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass


def cancel_job(job_id: str) -> dict:
    directory = _existing_dir(job_id)
    if _quick_state(directory) != "running":
        return job_status(job_id)
    job = _read_json(directory / "job.json") or {}
    pid = _read_pid(directory / "supervisor.pid")
    if pid is not None and _pid_belongs(pid, directory):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    deadline = time.monotonic() + CANCEL_GRACE_SEC
    while not (directory / "result.json").exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    if not (directory / "result.json").exists():
        # 监督进程没能自己收尾：强杀两个进程组，代写结果并释放锁
        _kill_group_if_ours(directory / "supervisor.pid", directory)
        _kill_group_if_ours(directory / "codex.pid", directory)
        if not (directory / "result.json").exists():
            now = time.time()
            _write_json_atomic(directory / "result.json", {
                "exit_code": None, "timed_out": False, "cancelled": True,
                "started_at": job.get("created_at", now), "finished_at": now, "error": None})
        if job.get("top"):
            release_lock(job["top"], job_id)
    return job_status(job_id)


# ---------------------------------------------------------------------------
# 结果排版
# ---------------------------------------------------------------------------

def _tail_lines(path: Path, count: int) -> str:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").strip().splitlines()
    except OSError:
        return ""
    return "\n".join(lines[-count:])


def _limit_lines(text: str, directory: Path) -> str:
    lines = text.splitlines()
    if len(lines) <= 80:
        return text
    return "\n".join(lines[:40]) + f"\n……（共 {len(lines)} 行，全文见 {directory}/last_message.txt）"


def format_status(status: dict) -> str:
    job, result, events = status["job"], status["result"], status["events"]
    state, job_id, tool = status["state"], status["id"], job["tool"]
    directory = job_dir(job_id)
    seconds = int(round(status["elapsed"]))
    message = status["last_message"]
    has_message = message is not None and message.strip() != ""
    lines: list[str] = []

    if state == "running":
        lines.append(f"⏳ Codex 还在运行（已用时 {seconds}s）")
        lines.append(f"任务号：{job_id}")
        lines.append(f"进度：已完成 {events['commands']} 条命令，{len(events['file_changes'])} 处文件改动")
        recent = events["last_agent_message"]
        if recent and recent.strip():
            lines.append(f"最近消息：{recent.strip()[:200]}")
        lines.append(f'取结果：{tool}(job="{job_id}", wait_sec=120)')
        lines.append(f'取消：{tool}(job="{job_id}", cancel=true)')
        return "\n".join(lines)

    session = events["session"] or job.get("session")
    if state == "done":
        lines.append(f"✅ Codex 完成 · 沙箱 {job['sandbox']} · 模型 {job.get('model') or '默认'}"
                     f" · 推理 {job['effort']} · 用时 {seconds}s")
        lines.append(f"任务号：{job_id}")
        if session:
            lines.append(f"会话号：{session}")
        verdict = parse_status_line(message)
        if verdict:
            lines.append(f"状态：{verdict}")
        if job["mode"] == "write":
            changed = status["changed"]
            lines.append(f"改动文件（{len(changed)}）：{'、'.join(changed) if changed else '无'}")
            if not changed:
                lines.append("⚠️ 写入任务没有检测到文件改动，Codex 可能只给了方案。可以续聊让它直接执行。")
        usage = events["usage"]
        if isinstance(usage, dict):
            used_in = usage.get("input_tokens") or 0
            used_cached = usage.get("cached_input_tokens") or 0
            used_out = usage.get("output_tokens") or 0
            if used_in or used_cached or used_out:
                lines.append(f"用量：输入 {used_in}（其中缓存 {used_cached}）· 输出 {used_out}")
        lines.append("")
        lines.append(_limit_lines(message.strip(), directory))
        lines.append("")
        if tool == "codex" and session:
            lines.append(f'续聊：codex(session="{session}", cwd="{job["cwd"]}", mode="{job["mode"]}", prompt="…")')
        lines.append(f"日志目录：{directory}")
        return "\n".join(lines)

    if state == "failed":
        code = result.get("exit_code") if result else None
        lines.append(f"❌ Codex 失败（退出码 {code if code is not None else '未知'}）")
    elif state == "timeout":
        lines.append(f"⏱ Codex 超时（{job['timeout_sec']}s），已终止")
    elif state == "cancelled":
        lines.append("🛑 已取消")
    else:
        lines.append("⚠️ 任务中断：监督进程已不在，没有留下结果")
    lines.append(f"任务号：{job_id}")
    if state != "lost":
        reasons: list[str] = []
        if result and result.get("error"):
            reasons.append(str(result["error"]))
        if events["errors"]:
            reasons.append("；".join(events["errors"]))
        elif not reasons:
            tail = _tail_lines(directory / "stderr.log", 15)
            if tail:
                reasons.append(tail)
        if state == "failed" and result and result.get("exit_code") == 0 and not has_message:
            reasons.insert(0, "没有产出")
        if reasons:
            lines.append("错误：" + "\n".join(reasons))
    shown = message.strip() if has_message else (events["last_agent_message"] or "").strip()
    if shown:
        lines.append("")
        lines.append(_limit_lines(shown, directory))
        lines.append("")
    lines.append(f"日志目录：{directory}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 工具入口（server.py 通过 asyncio.to_thread 调用；永远不抛异常）
# ---------------------------------------------------------------------------

def _wait_seconds(arguments: dict) -> float:
    raw = arguments.get("wait_sec")
    if raw is None:
        return float(DEFAULT_WAIT_SEC)
    try:
        value = float(raw)
    except (TypeError, ValueError):
        raise CodexError(f"wait_sec 必须是数字：{raw!r}")
    return min(max(value, 0.0), float(MAX_WAIT_SEC))


def _dispatch(arguments: dict, kind_for_new) -> str:
    try:
        wait = _wait_seconds(arguments)
        job = arguments.get("job")
        if job:
            status = cancel_job(job) if arguments.get("cancel") else wait_job(job, wait)
        else:
            job_id = start(**kind_for_new(arguments))
            status = wait_job(job_id, wait)
        return format_status(status)
    except CodexError as exc:
        return f"❌ {exc}"
    except Exception as exc:
        return f"❌ 内部错误：{exc!r}"


def handle_codex(arguments: dict) -> str:
    def params(args: dict) -> dict:
        return {"kind": "resume" if args.get("session") else "exec", "prompt": args.get("prompt"),
                "cwd": args.get("cwd"), "mode": args.get("mode") or "read", "model": args.get("model"),
                "effort": args.get("effort") or DEFAULT_EFFORT, "session": args.get("session")}
    return _dispatch(arguments, params)


def handle_review(arguments: dict) -> str:
    def params(args: dict) -> dict:
        return {"kind": "review", "prompt": args.get("prompt"), "cwd": args.get("cwd"),
                "model": args.get("model"), "effort": args.get("effort") or DEFAULT_EFFORT,
                "target": args.get("target") or "uncommitted", "ref": args.get("ref")}
    return _dispatch(arguments, params)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--run-job":
        sys.exit(run_job(Path(sys.argv[2])))
    print("用法：python codex_runner.py --run-job <任务目录>", file=sys.stderr)
    sys.exit(2)
