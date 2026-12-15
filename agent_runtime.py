"""任务执行共用的 Git 快照、原子写入与进程组清理。"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, NamedTuple

from cli_env import normalized_path

_STATUS_RE = re.compile(r"^STATUS:[ \t]*(\S.*)$", re.MULTILINE)

_TERM_GRACE_SEC = 5     # SIGTERM 之后最多等多久再 SIGKILL


class WorkspaceError(ValueError):
    """消息直接给调用方看。"""


def normalize_cwd(cwd: str) -> Path:
    """展开 ~，要求绝对路径、存在且是目录，返回 resolve() 后的真实路径。"""
    try:
        path = Path(str(cwd)).expanduser()
    except RuntimeError as exc:  # ~后面跟着不存在的用户名
        raise WorkspaceError(f"无法展开工作目录里的 ~：{cwd}") from exc
    if not path.is_absolute():
        raise WorkspaceError(f"工作目录必须是绝对路径：{cwd}")
    if not path.exists():
        raise WorkspaceError(f"工作目录不存在：{cwd}")
    if not path.is_dir():
        raise WorkspaceError(f"工作目录不是目录：{cwd}")
    return path.resolve()


def _git_toplevel(cwd: Path) -> Path | None:
    """只有 Git 明确判定为普通目录时，派发方才可省略仓库写锁。"""
    try:
        result = subprocess.run(["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
                                capture_output=True, text=True, encoding="utf-8", errors="surrogateescape", timeout=30,
                                env={**os.environ, "LC_ALL": "C"})
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkspaceError(f"无法探测 Git 工作树：{exc}") from exc
    if result.returncode:
        detail = result.stderr.strip()
        ordinary = detail == "fatal: not a git repository (or any of the parent directories): .git"
        boundary = re.fullmatch(
            r"fatal: not a git repository \(or any parent up to mount point [^\n]+\)\n"
            r"Stopping at filesystem boundary \(GIT_DISCOVERY_ACROSS_FILESYSTEM not set\)\.", detail)
        if result.returncode != 128 or not (ordinary or boundary):
            raise WorkspaceError(f"Git 无法识别工作树：{detail or result.returncode}")
        # 损坏的 .git 目录也可能触发相同诊断；这时不能当作普通目录继续。
        for parent in (cwd, *cwd.parents):
            try:
                (parent / ".git").lstat()
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkspaceError(f"无法检查 Git 工作树标记：{exc}") from exc
            raise WorkspaceError(f"Git 无法读取工作树标记：{parent / '.git'}")
        return None
    top = Path(result.stdout.removesuffix("\n"))
    if not top.is_absolute() or not top.is_dir() or not cwd.resolve().is_relative_to(top.resolve()):
        raise WorkspaceError("Git 返回了无效的工作树顶层路径")
    return top.resolve()


def snapshot(cwd: Path) -> dict[str, str]:
    """工作区快照：{相对仓库顶层的路径: "XY:大小:mtime_ns"}，文件不存在时是 "XY:gone"。

    带 --no-optional-locks：不顺手刷新索引，免得和调用方同时运行的 git 命令抢 index.lock。
    """
    top = _git_toplevel(cwd)
    if top is None:
        raise WorkspaceError(f"不在 git 仓库里，无法拍快照：{cwd}")
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(cwd), "status", "--porcelain=v1", "-z",
             "--untracked-files=all", "--", "."],
            capture_output=True, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorkspaceError(f"git status 失败：{exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise WorkspaceError(f"git status 失败：{detail}")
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


def parse_status_line(message: str) -> str | None:
    """取消息里最后一个 STATUS: 行的值，没有返回 None。STATUS: 后面为空的行不算，也不会取到下一行。"""
    matches = _STATUS_RE.findall(message or "")
    return matches[-1].strip() if matches else None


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


class _Proc(NamedTuple):
    ppid: int
    pgid: int
    lstart: str


def _ps(*args: str, locale: str = "C", timeout: int = 10) -> subprocess.CompletedProcess:
    return subprocess.run(["ps", *args], capture_output=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env={"PATH": normalized_path(), "LC_ALL": locale})


def _process_table() -> dict[int, _Proc] | None:
    """拍一次进程表：{进程号: (父进程号, 进程组号, 启动时间)}。拍不到返回 None。

    只读进程号和启动时间、不读命令行，固定 C 区域，输出格式稳定。
    """
    try:
        result = _ps("-A", "-o", "pid=,ppid=,pgid=,lstart=")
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
    """累积记录 CLI 的全部子孙：身份 (进程号, 启动时间) → 进程组号。

    CLI 可把命令放进独立进程组，只终止 CLI 所在的组可能留下仍在运行的子进程，
    所以要按父子关系一路找下去，并把找到过的都记下来：父进程先退出后，子孙会被过继给 1 号进程，
    那时已经顺着父子关系找不到了。集合有变化时原子写入 descendants.json，
    监督进程不在了，取消的兜底路径还能凭它收拾。
    """

    def __init__(self, directory: Path, cli_pid: int | None,
                 known: dict[tuple[int, str], int] | None = None):
        self.path = Path(directory) / "descendants.json"
        self.cli_pid = cli_pid
        self.cli_ident: tuple[int, str] | None = None  # 确认过是 CLI 本身之后才有
        self.known: dict[tuple[int, str], int] = dict(known or {})

    def cli_running(self, table: dict[int, _Proc]) -> bool:
        if self.cli_ident is None:
            return False
        info = table.get(self.cli_ident[0])
        return info is not None and info.lstart == self.cli_ident[1]

    def refresh(self, cli_alive: Callable[[], bool]) -> dict[int, _Proc] | None:
        """拍一次进程表，（头一次时）确认 CLI 的身份，把当前的子孙并进集合。拍不到返回 None。"""
        table = _process_table()
        if table is None:
            return None
        if self.cli_ident is None and self.cli_pid in table and cli_alive():
            # 先拍表、后确认：确认时 codex 还活着，说明拍表那一刻记录的进程号属于本次任务
            self.cli_ident = (self.cli_pid, table[self.cli_pid].lstart)
        self._scan(table)
        return table

    def _scan(self, table: dict[int, _Proc]) -> None:
        roots = [pid for pid, info in table.items() if (pid, info.lstart) in self.known]
        if self.cli_running(table):
            roots.append(self.cli_pid)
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
        """此刻可以发信号的进程组：组里至少有一个成员是确认过的 CLI 本身或记录过的子孙。"""
        groups: set[int] = set()
        if self.cli_running(table):
            groups.add(table[self.cli_pid].pgid)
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


def _terminate(tracker: _ProcessTracker, protected: set[int], cli_alive: Callable[[], bool],
               reap: Callable[[], object] | None = None) -> None:
    """终止流程：CLI 本身（还活着的话）、记录过的子孙、此刻仍是 CLI 子孙的进程，
    对它们所在的进程组先 SIGTERM，总共最多等 5 秒，组里还有活着的成员就整组 SIGKILL。

    cli_alive：此刻 cli_pid 是否仍属于本任务（监督进程查询自己的子进程，兜底路径核对过进程身份）。
    reap：监督进程用来回收 CLI，免得它变成僵尸一直占着进程组。永远不抛异常。
    """
    try:
        _terminate_groups(tracker, protected, cli_alive, reap or (lambda: None))
    except Exception as exc:  # 终止流程自己出错时退回只处理 CLI 本身
        print(f"终止流程出错：{type(exc).__name__}", file=sys.stderr, flush=True)
        _terminate_cli_only(tracker.cli_pid, protected, cli_alive)


def _terminate_groups(tracker: _ProcessTracker, protected: set[int], cli_alive: Callable[[], bool],
                      reap: Callable[[], object]) -> None:
    reap()
    table = tracker.refresh(cli_alive)
    if table is None:
        _terminate_cli_only(tracker.cli_pid, protected, cli_alive)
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
        table = tracker.refresh(cli_alive)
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
    table = tracker.refresh(cli_alive)  # 发 SIGKILL 前按此刻的成员重新核对一遍
    if table is None:
        _terminate_cli_only(tracker.cli_pid, protected, cli_alive)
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


def _terminate_cli_only(cli_pid: int | None, protected: set[int], cli_alive: Callable[[], bool]) -> None:
    """拍不到进程表时的退路：只处理确认过的 CLI 本身所在的进程组。"""
    if not cli_pid or not cli_alive():
        return
    try:
        pgid = os.getpgid(cli_pid)
    except OSError:
        return
    if pgid <= 1 or pgid in protected:
        return
    _signal_group(pgid, signal.SIGTERM)
    deadline = time.monotonic() + _TERM_GRACE_SEC
    while cli_alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    if cli_alive():
        _signal_group(pgid, signal.SIGKILL)
