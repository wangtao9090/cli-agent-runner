"""把本机的 Codex CLI 当子代理调用：命令行拼装、参数校验、工作区快照、事件流解析。

安全约定：
- 拼出来的命令行永远带 --ignore-user-config、显式沙箱和 approval_policy="never"；
- 永远不出现 danger-full-access 和任何 --dangerously-* 参数；
- 调用方传入的会话号、分支名、模型名先过白名单正则，不能被当成命令行参数；
- 写入模式只能写工作目录和本任务专用的临时目录（TMPDIR=<任务目录>/tmp），/tmp 不可写；
- 任务以任何方式结束（成功、失败、超时、取消），都结束 Codex 本身、它正在执行的命令，
  以及运行期间记录到的子孙进程所在的进程组。子孙进程每秒按父进程清点一次，
  用 & 或 nohup 放到后台、父 shell 随即退出的命令通常记不到。
  进程号会被系统复用，所以一律按 (进程号, 启动时间) 认人，不会误杀别的进程。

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
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable, Mapping, NamedTuple

import cli_env

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_EFFORT = "medium"
DEFAULT_WAIT_SEC = 30
MAX_WAIT_SEC = 1500
SANDBOX_BY_MODE = {"read": "read-only", "write": "workspace-write"}
DEFAULT_MODE = "write"  # 调用方没写 mode 时按写入跑；不改文件的任务要显式传 read
# 默认写入时，写入模式的报错都带上这句，告诉调用方怎么改成只读
_READ_HINT = "（mode 默认是 write；不改文件的任务请传 mode=\"read\"）"

# 传给子进程的环境变量白名单，其余一律不带
ENV_KEEP = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
            "CODEX_HOME", "OPENAI_API_KEY", "OPENAI_BASE_URL", "CODEX_API_KEY",
            "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
            "http_proxy", "https_proxy", "all_proxy", "no_proxy")

# 写入沙箱额外带上：/tmp 不可写，临时文件只能写进 TMPDIR 指向的任务专用目录
WRITE_TMP_FLAGS = ("-c", "sandbox_workspace_write.exclude_slash_tmp=true")

_DEFAULT_TIMEOUT_SEC = 3600
_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
_REF_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/@^~-]{0,199}")
_MODEL_LINE_RE = re.compile(r'^\s*model\s*=\s*"([^"]+)"', re.MULTILINE)
_STATUS_RE = re.compile(r"^STATUS:[ \t]*(\S.*)$", re.MULTILINE)
_JOB_ID_RE = re.compile(r"cx-[0-9]{8}-[0-9]{6}-[0-9a-f]{6}")

CANCEL_GRACE_SEC = 10   # 取消时等监督进程自己收尾的秒数（测试会改小）
_POLL_SEC = 0.5         # 监督进程和等待循环的轮询间隔
_SCAN_SEC = 1.0         # 监督进程清点 codex 子孙的间隔
_TERM_GRACE_SEC = 5     # SIGTERM 之后最多等多久再 SIGKILL
_STARTUP_GRACE_SEC = 15 # 任务刚建好、监督进程还没来得及写 pid 的宽限期
_JOB_ID_RETRIES = 3     # 任务号撞上已有目录时，最多换几次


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


def child_env(environ: Mapping[str, str] | None = None, tmpdir: Path | str | None = None) -> dict[str, str]:
    """子进程环境：只保留白名单里存在的键，PATH 补全常见目录。

    tmpdir：写入模式下任务专用的临时目录，给了就让 TMPDIR 指向它。
    """
    source = os.environ if environ is None else environ
    env = {key: source[key] for key in ENV_KEEP if key in source}
    env["PATH"] = cli_env.normalized_path(source.get("PATH", ""))
    if tmpdir is not None:
        env["TMPDIR"] = str(tmpdir)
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
    "read": "当前是只读沙箱，不要修改任何文件：任务要的成果（分析、方案、代码、文稿）直接完整写在回复里，由调用方保存。",
    "write": ("当前沙箱只允许改动工作目录内的文件，以及环境变量 $TMPDIR 指向的本任务临时目录；"
              "/tmp 不可写，也没有网络，临时文件一律放进 $TMPDIR。"
              "直接修改文件完成任务，并运行任务书要求的测试。"),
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


def _tmp_flags(sandbox: str) -> list[str]:
    """只有写入沙箱才收窄临时目录；只读沙箱本来就写不了。"""
    return list(WRITE_TMP_FLAGS) if sandbox == SANDBOX_BY_MODE["write"] else []


def build_exec_argv(codex: str, *, sandbox: str, model: str | None, effort: str, last_message: Path) -> list[str]:
    """新会话。提示词走标准输入（末尾的 -），工作目录靠子进程 cwd 指定。"""
    return [codex, "exec", *base_flags(model, effort, last_message), "-s", sandbox, *_tmp_flags(sandbox), "-"]


def build_resume_argv(codex: str, *, session: str, sandbox: str, model: str | None, effort: str,
                      last_message: Path) -> list[str]:
    """续聊。exec resume 没有 -s 参数，沙箱只能走 -c sandbox_mode。"""
    return [codex, "exec", "resume", *base_flags(model, effort, last_message),
            "-c", f'sandbox_mode="{sandbox}"', *_tmp_flags(sandbox), session, "-"]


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
    try:
        path = Path(str(cwd)).expanduser()
    except RuntimeError as exc:  # ~后面跟着不存在的用户名
        raise CodexError(f"无法展开工作目录里的 ~：{cwd}") from exc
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
        raise CodexError(f"写模式不允许把 {cwd} 当工作目录：请指定具体的项目目录{_READ_HINT}")
    top = _git_toplevel(cwd)
    if top is None:
        raise CodexError(f"写模式要求工作目录在 git 仓库里（改动靠 git 追踪）：{cwd}{_READ_HINT}")
    return top


def snapshot(cwd: Path) -> dict[str, str]:
    """工作区快照：{相对仓库顶层的路径: "XY:大小:mtime_ns"}，文件不存在时是 "XY:gone"。

    带 --no-optional-locks：不顺手刷新索引，免得和调用方同时运行的 git 命令抢 index.lock。
    """
    top = _git_toplevel(cwd)
    if top is None:
        raise CodexError(f"不在 git 仓库里，无法拍快照：{cwd}")
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), "status", "--porcelain=v1", "-z",
             "--untracked-files=all", "--", "."],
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
                # 只收真正落地的改动：被沙箱拒绝（failed）、被拒绝（declined）的补丁不算
                if item.get("status") not in (None, "completed"):
                    continue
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
    """取消息里最后一个 STATUS: 行的值，没有返回 None。STATUS: 后面为空的行不算，也不会取到下一行。"""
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


def _write_text_atomic(path: Path, text: str) -> None:
    """先写同目录下的唯一临时文件再改名：读的人要么看到旧的要么看到完整的新文件，
    几个写入者同时写也不会互相踩到对方的临时文件。"""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_json_atomic(path: Path, data) -> None:
    _write_text_atomic(path, json.dumps(data, ensure_ascii=False))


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
    """进程还在，并且命令行里带着本任务的目录。进程号会被系统复用，发信号和判断存活前都要先过这一关。

    ps 固定用 UTF-8 区域：C 区域下非 ASCII 的路径会被转义，就认不出来了。
    """
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return False  # 含 PermissionError：同一用户的进程不会 EPERM，那只能是别人的进程
    try:
        result = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)],
                                capture_output=True, encoding="utf-8", errors="replace", timeout=10,
                                env={**os.environ, "LC_ALL": "en_US.UTF-8"})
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
                                 f"或用 job=\"{holder}\", cancel=true 取消它。{_READ_HINT}")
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


def _create_job_dir() -> Path:
    """新建一个任务目录并返回。任务号撞上已有的目录就换一个重试，绝不动不是自己建的目录。"""
    try:
        jobs_dir().absolute().mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise CodexError(f"无法创建任务目录：{exc}") from exc
    for _ in range(1 + _JOB_ID_RETRIES):
        directory = job_dir(new_job_id())
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        except OSError as exc:
            raise CodexError(f"无法创建任务目录：{exc}") from exc
        return directory
    raise CodexError("无法创建任务目录：任务号连续重复，请重试")


def start(kind: str, *, prompt: str | None = None, cwd: str | None = None, mode: str = DEFAULT_MODE,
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
    directory = _create_job_dir()
    job_id = directory.name
    try:
        last_message = directory / "last_message.txt"
        if kind == "exec":
            argv = build_exec_argv(codex, sandbox=sandbox, model=chosen_model, effort=effort,
                                   last_message=last_message)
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
        _write_json_atomic(directory / "job.json", job)
        if prompt_text is not None:
            (directory / "prompt.txt").write_text(prompt_text, encoding="utf-8")
    except (OSError, CodexError) as exc:
        shutil.rmtree(directory, ignore_errors=True)  # 刚才自己建的目录，可以删
        if isinstance(exc, CodexError):
            raise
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
        _write_text_atomic(directory / "supervisor.pid", str(proc.pid))
    except OSError as exc:
        if top is not None:
            release_lock(top, job_id)
        shutil.rmtree(directory, ignore_errors=True)
        raise CodexError(f"无法启动监督进程：{exc}") from exc
    threading.Thread(target=proc.wait, daemon=True).start()  # 回收监督进程，避免僵尸
    return job_id


# ---------------------------------------------------------------------------
# 进程清点与终止（监督进程和取消的兜底路径共用）
# ---------------------------------------------------------------------------

class _Proc(NamedTuple):
    ppid: int
    pgid: int
    lstart: str


def _process_table() -> dict[int, _Proc] | None:
    """拍一次进程表：{进程号: (父进程号, 进程组号, 启动时间)}。拍不到返回 None。

    只读进程号和启动时间、不读命令行，固定 C 区域，输出格式稳定。
    """
    try:
        result = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,pgid=,lstart="], capture_output=True,
                                encoding="utf-8", errors="replace", timeout=10,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    table: dict[int, _Proc] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        try:
            pid, ppid, pgid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        table[pid] = _Proc(ppid, pgid, " ".join(parts[3:]))
    return table or None


class _ProcessTracker:
    """累积记录 codex 的全部子孙：身份 (进程号, 启动时间) → 进程组号。

    Codex 把它执行的每条命令放进各自的进程组，只对 codex 的进程组发信号够不着它们，
    所以要按父子关系一路找下去，并把找到过的都记下来：父进程先退出后，子孙会被过继给 1 号进程，
    那时已经顺着父子关系找不到了。集合有变化时原子写入 descendants.json，
    监督进程不在了，取消的兜底路径还能凭它收拾。
    """

    def __init__(self, directory: Path, codex_pid: int | None,
                 known: dict[tuple[int, str], int] | None = None):
        self.path = Path(directory) / "descendants.json"
        self.codex_pid = codex_pid
        self.codex_ident: tuple[int, str] | None = None  # 确认过是 codex 本身之后才有
        self.known: dict[tuple[int, str], int] = dict(known or {})

    def codex_running(self, table: dict[int, _Proc]) -> bool:
        if self.codex_ident is None:
            return False
        info = table.get(self.codex_ident[0])
        return info is not None and info.lstart == self.codex_ident[1]

    def refresh(self, codex_alive: Callable[[], bool]) -> dict[int, _Proc] | None:
        """拍一次进程表，（头一次时）确认 codex 的身份，把当前的子孙并进集合。拍不到返回 None。"""
        table = _process_table()
        if table is None:
            return None
        if self.codex_ident is None and self.codex_pid in table and codex_alive():
            # 先拍表、后确认：确认时 codex 还活着，说明拍表那一刻这个进程号就已经是它
            self.codex_ident = (self.codex_pid, table[self.codex_pid].lstart)
        self._scan(table)
        return table

    def _scan(self, table: dict[int, _Proc]) -> None:
        roots = [pid for pid, info in table.items() if (pid, info.lstart) in self.known]
        if self.codex_running(table):
            roots.append(self.codex_pid)
        children: dict[int, list[int]] = {}
        for pid, info in table.items():
            children.setdefault(info.ppid, []).append(pid)
        found: set[int] = set()
        stack = list(roots)
        while stack:
            for child in children.get(stack.pop(), ()):
                if child > 1 and child not in found:
                    found.add(child)
                    stack.append(child)
        changed = False
        for pid in found:
            info = table[pid]
            ident = (pid, info.lstart)
            if self.known.get(ident) != info.pgid:
                self.known[ident] = info.pgid
                changed = True
        if changed:
            self._save()

    def target_groups(self, table: dict[int, _Proc], protected: set[int]) -> set[int]:
        """此刻可以发信号的进程组：组里至少有一个成员是确认过的 codex 本身或记录过的子孙。"""
        groups: set[int] = set()
        if self.codex_running(table):
            groups.add(table[self.codex_pid].pgid)
        for pid, info in table.items():
            if (pid, info.lstart) in self.known:
                groups.add(info.pgid)
        return {g for g in groups if g > 1 and g not in protected}

    def _save(self) -> None:
        records = [{"pid": pid, "lstart": lstart, "pgid": pgid}
                   for (pid, lstart), pgid in sorted(self.known.items())]
        try:
            _write_json_atomic(self.path, records)
        except OSError:
            pass  # 落盘失败不影响监督进程手里的集合


def _load_descendants(directory: Path) -> dict[tuple[int, str], int]:
    data = _read_json(directory / "descendants.json")
    known: dict[tuple[int, str], int] = {}
    if not isinstance(data, list):
        return known
    for item in data:
        if not isinstance(item, dict):
            continue
        pid, lstart, pgid = item.get("pid"), item.get("lstart"), item.get("pgid")
        if type(pid) is int and pid > 1 and isinstance(lstart, str) and lstart:
            known[(pid, lstart)] = pgid if type(pgid) is int else 0
    return known


def _caller_groups() -> set[int]:
    """监督进程自己和调用方（服务进程）的进程组：终止流程永远不对它们发信号。"""
    groups = {os.getpgrp()}
    try:
        groups.add(os.getpgid(os.getppid()))
    except OSError:
        pass
    return groups


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except OSError:  # ESRCH：组已经没了；EPERM：组里只剩僵尸（macOS 如此）或别人的进程
        pass


def _group_alive(pgid: int) -> bool:
    """组里还有收得到信号的成员。信号 0 只做探测，不会真的发出去。"""
    try:
        os.killpg(pgid, 0)
    except OSError:
        return False
    return True


def _terminate(tracker: _ProcessTracker, protected: set[int], codex_alive: Callable[[], bool],
               reap: Callable[[], object] | None = None) -> None:
    """终止流程：codex 本身（还活着的话）、记录过的子孙、此刻仍是 codex 子孙的进程，
    对它们所在的进程组先 SIGTERM，总共最多等 5 秒，组里还有活着的成员就整组 SIGKILL。

    codex_alive：此刻 codex_pid 是否仍是本任务的 codex（监督进程看自己的子进程，兜底路径过 _pid_belongs）。
    reap：监督进程用来回收 codex，免得它变成僵尸一直占着进程组。永远不抛异常。
    """
    try:
        _terminate_groups(tracker, protected, codex_alive, reap or (lambda: None))
    except Exception as exc:  # 终止流程自己出错时退回只处理 codex 本身
        print(f"终止流程出错：{exc!r}", file=sys.stderr, flush=True)
        _terminate_codex_only(tracker.codex_pid, protected, codex_alive)


def _terminate_groups(tracker: _ProcessTracker, protected: set[int], codex_alive: Callable[[], bool],
                      reap: Callable[[], object]) -> None:
    reap()
    table = tracker.refresh(codex_alive)
    if table is None:
        _terminate_codex_only(tracker.codex_pid, protected, codex_alive)
        return
    current = tracker.target_groups(table, protected)
    signaled = set(current)
    for pgid in current:
        _signal_group(pgid, signal.SIGTERM)
    remaining = {g for g in current if _group_alive(g)}
    deadline = time.monotonic() + _TERM_GRACE_SEC
    while remaining and time.monotonic() < deadline:
        time.sleep(0.1)
        reap()
        table = tracker.refresh(codex_alive)
        if table is None:
            continue
        current = tracker.target_groups(table, protected)
        for pgid in current - signaled:  # 宽限期里新冒出来的进程组
            _signal_group(pgid, signal.SIGTERM)
            signaled.add(pgid)
        remaining = {g for g in current if _group_alive(g)}
    if not remaining:
        reap()
        return
    table = tracker.refresh(codex_alive)  # 发 SIGKILL 前按此刻的成员重新核对一遍
    if table is None:
        _terminate_codex_only(tracker.codex_pid, protected, codex_alive)
        return
    killed = {g for g in tracker.target_groups(table, protected) if _group_alive(g)}
    for pgid in killed:
        _signal_group(pgid, signal.SIGKILL)
    deadline = time.monotonic() + 2
    while killed and time.monotonic() < deadline:
        reap()
        killed = {g for g in killed if _group_alive(g)}
        if killed:
            time.sleep(0.05)
    reap()


def _terminate_codex_only(codex_pid: int | None, protected: set[int], codex_alive: Callable[[], bool]) -> None:
    """拍不到进程表时的退路：只处理确认过的 codex 本身所在的进程组。"""
    if not codex_pid or not codex_alive():
        return
    try:
        pgid = os.getpgid(codex_pid)
    except OSError:
        return
    if pgid <= 1 or pgid in protected:
        return
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + _TERM_GRACE_SEC
    while codex_alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    if codex_alive():
        _signal_group(pgid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# 监督进程
# ---------------------------------------------------------------------------

def _supervise(directory: Path, job: dict, env: dict[str, str], cancelled: dict, started: float,
               result: dict, protected: set[int]) -> None:
    """启动 codex，盯到它退出、超时或被取消。不管从哪条路离开（包括出异常），都先走终止流程。"""
    stdin = open(directory / "prompt.txt", "rb") if job["has_prompt"] else subprocess.DEVNULL
    try:
        with open(directory / "events.jsonl", "wb") as out, open(directory / "stderr.log", "wb") as err:
            proc = subprocess.Popen(job["argv"], cwd=job["cwd"], stdin=stdin, stdout=out, stderr=err,
                                    env=env, start_new_session=True)
    finally:
        if stdin is not subprocess.DEVNULL:
            stdin.close()

    def codex_alive() -> bool:
        return proc.poll() is None  # 自己的子进程，回收之前进程号不会被复用

    tracker = _ProcessTracker(directory, proc.pid)
    try:
        _write_text_atomic(directory / "codex.pid", str(proc.pid))
        next_scan = 0.0
        while proc.poll() is None:
            if cancelled["flag"]:
                result["cancelled"] = True
                break
            if time.monotonic() - started > job["timeout_sec"]:
                result["timed_out"] = True
                break
            if time.monotonic() >= next_scan:
                try:
                    tracker.refresh(codex_alive)
                except Exception as exc:  # 清点出错不该连累正在干活的 codex
                    print(f"清点子孙进程出错：{exc!r}", file=sys.stderr, flush=True)
                next_scan = time.monotonic() + _SCAN_SEC
            time.sleep(_POLL_SEC)
    finally:
        # 正常退出也要走一遍：收掉它留在后台的进程
        _terminate(tracker, protected, codex_alive, reap=proc.poll)
        try:
            proc.wait(timeout=_TERM_GRACE_SEC)
        except subprocess.TimeoutExpired:
            pass
        result["exit_code"] = proc.returncode


def run_job(directory: Path) -> int:
    """监督进程主体：启动 codex、盯着它、收尾。永远返回 0，结果写在 result.json 里。"""
    directory = Path(directory)
    job = _read_json(directory / "job.json")
    if not isinstance(job, dict) or (directory / "result.json").exists():
        return 0  # 任务描述坏了，或者取消的兜底路径已经代写了结果
    protected = _caller_groups()  # 趁调用方还在先算好
    job_id = job["id"]
    top = job.get("top")
    write_mode = job["mode"] == "write" and bool(top)
    cancelled = {"flag": False}
    signal.signal(signal.SIGTERM, lambda *_: cancelled.__setitem__("flag", True))
    if _read_pid(directory / "supervisor.pid") != os.getpid():
        _write_text_atomic(directory / "supervisor.pid", str(os.getpid()))

    started_at = time.time()
    started = time.monotonic()  # 超时按单调时钟算：改系统时间、睡眠唤醒都不会误判
    result = {"exit_code": None, "timed_out": False, "cancelled": False,
              "started_at": started_at, "finished_at": None, "error": None}
    tmp_dir = directory / "tmp"
    try:
        try:
            if write_mode:
                _write_json_atomic(directory / "before.json", snapshot(Path(job["cwd"])))
            if cancelled["flag"] or (directory / "result.json").exists():
                result["cancelled"] = True  # 还没启动 codex 就被取消了
            else:
                env = child_env()
                if write_mode:
                    tmp_dir.mkdir(exist_ok=True)
                    env = child_env(tmpdir=tmp_dir)
                _supervise(directory, job, env, cancelled, started, result, protected)
        except Exception as exc:  # 启动失败、快照失败等：记进 result，不让监督进程崩掉
            result["error"] = f"{type(exc).__name__}: {exc}"
        shutil.rmtree(tmp_dir, ignore_errors=True)  # 进程都收掉了，任务专用的临时目录可以删了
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


def _probe(directory: Path) -> tuple[str, bool]:
    """只算状态，不解析事件流。返回 (状态, 是否"监督进程已不在、codex 还在跑")。目录或 job.json 不存在算 lost。"""
    job = _read_json(directory / "job.json")
    if not isinstance(job, dict):
        return "lost", False
    result = _read_json(directory / "result.json")
    if isinstance(result, dict):
        if result.get("cancelled"):
            return "cancelled", False
        if result.get("timed_out"):
            return "timeout", False
        message = _read_last_message(directory)
        if result.get("exit_code") == 0 and message is not None and message.strip():
            return "done", False
        return "failed", False
    supervisor = _read_pid(directory / "supervisor.pid")
    if supervisor is not None and _pid_belongs(supervisor, directory):
        return "running", False
    codex = _read_pid(directory / "codex.pid")
    if codex is not None and _pid_belongs(codex, directory):
        return "running", True  # 监督进程被外部杀了，codex 还在改仓库：不能当成已经结束
    created = job.get("created_at")
    if isinstance(created, (int, float)) and time.time() - created < _STARTUP_GRACE_SEC:
        return "running", False
    return "lost", False


def _quick_state(directory: Path) -> str:
    return _probe(directory)[0]


def _existing_dir(job_id: str) -> Path:
    directory = job_dir(job_id)
    if not (directory / "job.json").is_file():
        raise CodexError(f"没有这个任务号：{job_id}")
    return directory


def _changed_list(directory: Path, job: dict, events: dict) -> list[str] | None:
    """写入模式：两次快照的差异并上事件流里成功落地的改动；缺快照时返回 None（无法统计）。其余模式返回 []。"""
    if job.get("mode") != "write":
        return []
    before, after = _read_json(directory / "before.json"), _read_json(directory / "after.json")
    if not isinstance(before, dict) or not isinstance(after, dict):
        return None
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
    state, orphaned = _probe(directory)
    result = _read_json(directory / "result.json")
    result = result if isinstance(result, dict) else None
    events = parse_events(directory / "events.jsonl")
    if result and result.get("finished_at") and result.get("started_at"):
        elapsed = result["finished_at"] - result["started_at"]
    else:
        elapsed = time.time() - job.get("created_at", time.time())
    return {"id": job_id, "state": state, "orphaned": orphaned, "job": job, "result": result,
            "elapsed": elapsed, "events": events, "last_message": _read_last_message(directory),
            "changed": _changed_list(directory, job, events)}


def wait_job(job_id: str, wait_sec: float) -> dict:
    directory = _existing_dir(job_id)
    deadline = time.monotonic() + wait_sec
    while _quick_state(directory) == "running" and time.monotonic() < deadline:
        time.sleep(min(_POLL_SEC, max(0.0, deadline - time.monotonic())))
    return job_status(job_id)


def _cancel_fallback(directory: Path, job_id: str) -> None:
    """监督进程没能自己收尾（卡住了，或者已经被外部杀掉）：停掉它，凭 codex.pid 和 descendants.json
    走同样的终止流程，再代写 cancelled 结果并释放锁。"""
    job = _read_json(directory / "job.json") or {}
    supervisor = _read_pid(directory / "supervisor.pid")
    if supervisor is not None and _pid_belongs(supervisor, directory):
        try:
            os.kill(supervisor, signal.SIGKILL)  # 只杀它这一个进程，不对它的进程组发信号
        except OSError:
            pass
    protected = {os.getpgrp()}
    if supervisor is not None:
        protected.add(supervisor)  # 监督进程自成会话，进程组号就是它的进程号
    codex_pid = _read_pid(directory / "codex.pid")
    tracker = _ProcessTracker(directory, codex_pid, _load_descendants(directory))
    _terminate(tracker, protected, lambda: codex_pid is not None and _pid_belongs(codex_pid, directory))
    shutil.rmtree(directory / "tmp", ignore_errors=True)
    top = job.get("top")
    if (job.get("mode") == "write" and top and (directory / "before.json").exists()
            and not (directory / "after.json").exists()):
        try:
            _write_json_atomic(directory / "after.json", snapshot(Path(job["cwd"])))
        except Exception:
            pass  # 补拍失败只是少了改动文件清单
    if top:
        release_lock(top, job_id)
    if not (directory / "result.json").exists():
        now = time.time()
        _write_json_atomic(directory / "result.json", {
            "exit_code": None, "timed_out": False, "cancelled": True,
            "started_at": job.get("created_at", now), "finished_at": now, "error": None})


def cancel_job(job_id: str) -> dict:
    directory = _existing_dir(job_id)
    if _quick_state(directory) != "running":
        return job_status(job_id)
    supervisor = _read_pid(directory / "supervisor.pid")
    if supervisor is not None and _pid_belongs(supervisor, directory):
        try:
            os.kill(supervisor, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.monotonic() + CANCEL_GRACE_SEC
        while not (directory / "result.json").exists() and time.monotonic() < deadline:
            time.sleep(0.1)
    if not (directory / "result.json").exists():
        _cancel_fallback(directory, job_id)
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


def _changed_line(changed: list[str]) -> str:
    return f"改动文件（{len(changed)}）：{'、'.join(changed) if changed else '无'}"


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
        if status.get("orphaned"):
            lines.append("⚠️ 监督进程已不在，Codex 仍在运行，超时不再自动生效；可以用 cancel=true 结束它。")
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
            if changed is None:  # 收尾快照失败：数不出来，不能说成"没有改动"
                reason = (result or {}).get("error") or "缺少工作区快照"
                lines.append(f"改动文件：无法统计（{reason}）")
            else:
                lines.append(_changed_line(changed))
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
    if job.get("mode") == "write" and state != "lost" and status["changed"] is not None:
        lines.append(_changed_line(status["changed"]))  # 异常结束也要让调用方知道仓库被动过哪里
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
    if state == "lost":
        log_tail = _tail_lines(directory / "supervisor.log", 15)
        if log_tail:
            reasons.append("监督进程日志：\n" + log_tail)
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

def _given(value) -> bool:
    """参数算不算给了：None 和空白字符串都算没给。"""
    return value is not None and not (isinstance(value, str) and not value.strip())


def _wait_seconds(arguments: dict) -> float:
    """整数或数字字符串，夹在 0 到 MAX_WAIT_SEC 之间；其他值报错。"""
    raw = arguments.get("wait_sec")
    if raw is None:
        return float(DEFAULT_WAIT_SEC)
    value: int | None = None
    if isinstance(raw, bool):
        value = None
    elif isinstance(raw, int):
        value = raw
    elif isinstance(raw, float) and raw.is_integer():
        value = int(raw)
    elif isinstance(raw, str):
        try:
            value = int(raw.strip())
        except ValueError:
            value = None
    if value is None:
        raise CodexError(f"wait_sec 必须是 0 到 {MAX_WAIT_SEC} 之间的整数")
    return float(min(max(value, 0), MAX_WAIT_SEC))


def _cancel_flag(arguments: dict) -> bool:
    """布尔值，或不分大小写的字符串 "true"/"false"；其他值报错。"""
    raw = arguments.get("cancel")
    if raw is None:
        return False
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.lower() in ("true", "false"):
        return raw.lower() == "true"
    raise CodexError("cancel 只能是 true 或 false")


def _dispatch(arguments: dict, kind_for_new) -> str:
    try:
        wait = _wait_seconds(arguments)
        cancel = _cancel_flag(arguments)
        job = arguments.get("job")
        if _given(job):
            # 带 job 时其余参数（cwd、mode、model、effort、target、ref）一律不看
            if _given(arguments.get("prompt")) or _given(arguments.get("session")):
                raise CodexError("带 job 是取已有任务的结果或取消它；要发新任务请去掉 job")
            status = cancel_job(job) if cancel else wait_job(job, wait)
        else:
            if cancel:
                raise CodexError("取消需要提供 job（任务号）")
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
                "cwd": args.get("cwd"), "mode": args.get("mode") or DEFAULT_MODE, "model": args.get("model"),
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
