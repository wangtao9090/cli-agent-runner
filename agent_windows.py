"""Windows 后台监督者与 CLI 进程树。SSH 连接只负责把任务书交给独立的监督者。"""
from __future__ import annotations

import ctypes
from ctypes import wintypes as wt
from contextlib import contextmanager
import errno
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time

from agent_job_io import Redactor, _SafeStream, child_env
import agent_runtime as core
from cli_env import DIRECTORY_FLAG, directory_policy, enable_directory_mode


_QUERY = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_SYNC = 0x100000
_TERMINATE = 0x0001
_SET_QUOTA = 0x0100
_WAIT_TIMEOUT = 258
_JOB_KILL_ON_CLOSE = 0x2000
_JOB_EXTENDED_LIMITS = 9
_JOB_ACCOUNTING = 1


class _BasicLimits(ctypes.Structure):
    _fields_ = [
        ("ProcessTime", ctypes.c_int64), ("JobTime", ctypes.c_int64),
        ("LimitFlags", wt.DWORD), ("MinWorkingSet", ctypes.c_size_t),
        ("MaxWorkingSet", ctypes.c_size_t), ("ActiveProcessLimit", wt.DWORD),
        ("Affinity", ctypes.c_size_t), ("PriorityClass", wt.DWORD),
        ("SchedulingClass", wt.DWORD),
    ]


class _ExtendedLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimits), ("IoInfo", ctypes.c_uint64 * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t), ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t), ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _Accounting(ctypes.Structure):
    _fields_ = [
        ("Times", ctypes.c_int64 * 4), ("PageFaults", wt.DWORD), ("Total", wt.DWORD),
        ("ActiveProcesses", wt.DWORD), ("Terminated", wt.DWORD),
    ]


if os.name == "nt":
    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _declare(name, result, *args):
        func = getattr(_kernel, name)
        func.argtypes = args
        func.restype = result

    _declare("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
    _declare("CloseHandle", wt.BOOL, wt.HANDLE)
    _declare("GetProcessTimes", wt.BOOL, wt.HANDLE, *([ctypes.POINTER(wt.FILETIME)] * 4))
    _declare("WaitForSingleObject", wt.DWORD, wt.HANDLE, wt.DWORD)
    _declare("TerminateProcess", wt.BOOL, wt.HANDLE, wt.UINT)
    _declare("CreateJobObjectW", wt.HANDLE, wt.LPVOID, wt.LPCWSTR)
    _declare("SetInformationJobObject", wt.BOOL, wt.HANDLE, wt.INT, wt.LPVOID, wt.DWORD)
    _declare("QueryInformationJobObject", wt.BOOL, wt.HANDLE, wt.INT, wt.LPVOID, wt.DWORD, wt.LPDWORD)
    _declare("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
    _declare("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
    _declare("IsProcessInJob", wt.BOOL, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.BOOL))


def _check(result):
    if not result:
        raise ctypes.WinError(ctypes.get_last_error())
    return result


@contextmanager
def _process(pid, rights=0):
    handle = _kernel.OpenProcess(_QUERY | _SYNC | rights, False, pid)
    if not handle and ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER，PID 已不存在
        yield None
        return
    _check(handle)
    try:
        yield handle
    finally:
        _kernel.CloseHandle(handle)


def _created(handle):
    start, end, kernel, user = (wt.FILETIME() for _ in range(4))
    _check(_kernel.GetProcessTimes(handle, ctypes.byref(start), ctypes.byref(end),
                                   ctypes.byref(kernel), ctypes.byref(user)))
    return (start.dwHighDateTime << 32) | start.dwLowDateTime


def _running(handle, timeout_ms=0):
    state = _kernel.WaitForSingleObject(handle, timeout_ms)
    if state not in (0, _WAIT_TIMEOUT):
        raise ctypes.WinError(ctypes.get_last_error())
    return state == _WAIT_TIMEOUT


def _supervisor(directory, *, terminate=False):
    record = core._read_json(directory / "supervisor.json")
    if not isinstance(record, dict) or record.get("job_id") != directory.name:
        return False
    pid = record.get("pid")
    if type(pid) is not int or not 1 < pid <= 0xFFFFFFFF or type(record.get("created")) is not int:
        return False
    # 验证和终止共用同一个句柄，避免 PID 在操作间隙被重用。
    with _process(pid, _TERMINATE if terminate else 0) as handle:
        if not handle or _created(handle) != record["created"] or not _running(handle):
            return False
        if terminate:
            if pid == os.getpid():
                return False
            if not _kernel.TerminateProcess(handle, 1):
                error = ctypes.get_last_error()
                if _running(handle):
                    raise ctypes.WinError(error)
            return not _running(handle, 5000)
        return True


def alive(directory: Path) -> bool:
    return _supervisor(directory)


def terminate(directory: Path) -> bool:
    """仅在取消宽限期已过时由调用方使用。监督者的 Job Object 句柄会随进程关闭。"""
    return _supervisor(directory, terminate=True)


def launch(directory: Path, payload: dict, env: dict) -> None:
    """不继承 SSH 的管道或进程作业。禁止因脱离失败而在同一任务下再次派发。"""
    command = [sys.executable, "-E", "-s", "-X", "utf8", str(Path(__file__).resolve())]
    if directory_policy():
        command.append(DIRECTORY_FLAG)
    command.extend(("--run-job", str(directory)))
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_BREAKAWAY_FROM_JOB
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        proc = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, env=env, creationflags=flags)
    except PermissionError as exc:
        raise ValueError("Windows 拒绝启动独立监督者，请检查解释器权限及 SSH 宿主的 Job Object 脱离权限") from exc
    try:
        with _process(proc.pid) as handle:
            if not handle:
                raise RuntimeError("Windows 监督者启动失败")
            assigned = wt.BOOL()
            _check(_kernel.IsProcessInJob(handle, None, ctypes.byref(assigned)))
            if assigned.value:
                raise ValueError("Windows 监督者仍在宿主 Job Object 中，无法保证 SSH 断开后继续执行")
        # Windows 虚拟环境的 python.exe 可能是重定向器，监督者自行登记实际解释器 PID。
        deadline = time.monotonic() + 15
        with proc.stdin:
            while not alive(directory):
                if proc.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("Windows 监督者未在规定时间内就绪")
                time.sleep(.03)
            threading.Thread(target=proc.wait, daemon=True).start()
            proc.stdin.write(data)
    except BaseException:
        proc.stdin.close()
        proc.kill()
        proc.wait()
        raise


def _worker(directory):
    import agent_runner

    if directory != agent_runner.job_dir(directory.name) or not (directory / "job.json").is_file():
        raise ValueError("Windows 监督者未找到已登记的任务")
    pid = os.getpid()
    with _process(pid) as handle:
        core._write_json_atomic(directory / "supervisor.json",
                                {"job_id": directory.name, "pid": pid, "created": _created(handle)})
    return agent_runner.run_job(directory)


@contextmanager
def _job_object():
    # 非继承、无名称。监督者一旦退出，系统关闭唯一句柄，仍在执行的整棵树随即终止。
    handle = _check(_kernel.CreateJobObjectW(None, None))
    try:
        limits = _ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = _JOB_KILL_ON_CLOSE
        _check(_kernel.SetInformationJobObject(handle, _JOB_EXTENDED_LIMITS,
                                               ctypes.byref(limits), ctypes.sizeof(limits)))
        yield handle
    finally:
        _kernel.CloseHandle(handle)


def _stop_tree(job):
    _check(_kernel.TerminateJobObject(job, 1))
    info = _Accounting()
    deadline = time.monotonic() + 5
    while True:
        _check(_kernel.QueryInformationJobObject(job, _JOB_ACCOUNTING,
                                                ctypes.byref(info), ctypes.sizeof(info), None))
        if not info.ActiveProcesses:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Windows CLI 进程树未在规定时间内退出")
        time.sleep(.03)


# 按 PID 验证这正是加入 Job Object 的解释器。读足四字节授权前绝不启动 CLI。
# 通过 os.read 读取精确长度，后续的任务书原样留给 CLI 的标准输入。
_GATE = """
import os, subprocess, sys
if os.read(0, 4) != os.getpid().to_bytes(4, 'little'):
    sys.exit('CLI launcher identity mismatch')
sys.exit(subprocess.call(sys.argv[1:], stdin=sys.stdin, stdout=sys.stdout, stderr=sys.stderr))
"""


def _receive(source, destination, redactor):
    with source, destination.open("w", encoding="utf-8", newline="\n") as output:
        stream = _SafeStream(output, redactor)
        for line in source:
            stream.line(line.removesuffix(b"\n").removesuffix(b"\r"))
            output.flush()
        stream.finish()


def _send(pipe, pid, data):
    try:
        with pipe:
            pipe.write(pid.to_bytes(4, "little"))
            if data:
                pipe.write(data)
    except OSError as exc:
        # 按 CPython 的 Windows 管道语义，子进程提前关闭输入也会返回 EINVAL。
        if exc.errno not in (errno.EPIPE, errno.EINVAL):
            raise


def _drive(proc, attempt_dir, redactor, data, stop_state, stop_tree):
    """Win32 的 select 不接受匿名管道，每条管道由独立线程阻塞读写，监督线程只看时限。"""
    errors = queue.SimpleQueue()
    threads = []

    def start(fn, *args):
        def run():
            try:
                fn(*args)
            except Exception as exc:
                errors.put(exc)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        threads.append(thread)

    state = None
    try:
        start(_receive, proc.stdout, attempt_dir / "events.jsonl", redactor)
        start(_receive, proc.stderr, attempt_dir / "stderr.log", redactor)
        state = stop_state()
        if not state:
            start(_send, proc.stdin, proc.pid, data)
        else:
            proc.stdin.close()
        while not state and proc.poll() is None and errors.empty():
            try:
                proc.wait(timeout=.08)
            except subprocess.TimeoutExpired:
                state = stop_state()
    finally:
        # 即使 CLI 正常退出也可能留有子进程持有管道，先终止树再等待读取 EOF。
        stop_tree()
        proc.wait(timeout=5)
        deadline = time.monotonic() + 5
        for thread in threads:
            thread.join(max(0, deadline - time.monotonic()))
            if thread.is_alive():
                raise RuntimeError("Windows CLI 管道未在规定时间内关闭")
    if not errors.empty():
        raise errors.get()
    return proc.returncode, state or stop_state()


def execute(directory, attempt_dir, spec, request, stop_state, protected):
    env = child_env(spec)
    tmp = spec.env_overrides.get("TMPDIR")
    if tmp:
        Path(tmp).mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = list(spec.argv)
    if request.cli == "codex" and "-o" in argv:
        index = argv.index("-o")
        del argv[index:index + 2]
    if Path(argv[0]).suffix.lower() in {".bat", ".cmd"}:
        raise ValueError("Windows 任务要求原生可执行文件，请配置 .exe 或通过 node.exe 调用 CLI 脚本")
    # 绕过 venv 的重定向器，避免等候授权的解释器与被加入作业的 PID 不同。
    python = getattr(sys, "_base_executable", None) or sys.executable
    command = [python, "-I", "-S", "-c", _GATE, *argv]
    with subprocess.Popen(command, cwd=request.cwd, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        try:
            with _job_object() as job:
                with _process(proc.pid, _SET_QUOTA | _TERMINATE) as handle:
                    if not handle:
                        raise RuntimeError("Windows CLI 启动器已退出")
                    _check(_kernel.AssignProcessToJobObject(job, handle))
                    core._write_json_atomic(directory / "cli.json", {"pid": proc.pid, "created": _created(handle)})
                return _drive(proc, attempt_dir, Redactor(env), spec.stdin, stop_state, lambda: _stop_tree(job))
        finally:
            if proc.poll() is None:
                proc.kill()


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == [DIRECTORY_FLAG]:
        enable_directory_mode()
        args = args[1:]
    if len(args) == 2 and args[0] == "--run-job":
        sys.exit(_worker(Path(args[1])))
    sys.exit("请通过 CLI Agent Runner 启动 Windows 监督者")
