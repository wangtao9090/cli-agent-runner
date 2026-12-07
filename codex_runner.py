"""把本机的 Codex CLI 当子代理调用：命令行拼装、参数校验、工作区快照、事件流解析。

安全约定：
- 拼出来的命令行永远带 --ignore-user-config、显式沙箱和 approval_policy="never"；
- 永远不出现 danger-full-access 和任何 --dangerously-* 参数；
- 调用方传入的会话号、分支名、模型名先过白名单正则，不能被当成命令行参数。

本文件只放不涉及进程管理的纯函数；后台任务、监督进程和锁在后续小节追加。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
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
