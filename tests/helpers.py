"""测试共用的小工具：假命令行、临时 git 仓库。"""
from __future__ import annotations

import json
import stat
import subprocess
import sys
from pathlib import Path

# 让测试能直接 import 仓库根目录下的模块
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# 假命令的脚本正文。行为由同目录的 behavior.json 决定，
# 每次被调用往同目录的 calls.jsonl 追加一行调用记录。
_FAKE_BODY = r'''
import json, os, sys, time
from pathlib import Path

# 孙进程的中间人：另立会话起一个 sleep，把它的进程号原子写进指定文件，然后等它结束
GRANDCHILD_HELPER = (
    "import os, subprocess, sys\n"
    "p = subprocess.Popen(['sleep', sys.argv[1]], start_new_session=True)\n"
    "with open(sys.argv[2] + '.tmp', 'w') as f:\n"
    "    f.write(str(p.pid))\n"
    "os.replace(sys.argv[2] + '.tmp', sys.argv[2])\n"
    "p.wait()\n"
)

env_keys = sorted(os.environ.keys())
here = Path(__file__).resolve().parent
calls_file = here / "calls.jsonl"
behavior = {}
bf = here / "behavior.json"
if bf.exists():
    behavior = json.loads(bf.read_text(encoding="utf-8"))
sequence = behavior.get("sequence")
if isinstance(sequence, list) and sequence:
    # 按这是第几次调用取行为，超出后一直用最后一个
    done = 0
    if calls_file.exists():
        done = sum(1 for line in calls_file.read_text(encoding="utf-8").splitlines() if line.strip())
    behavior = sequence[min(done, len(sequence) - 1)]

for route in behavior.get("routes", []):
    prefix = route["prefix"]
    if sys.argv[1:1 + len(prefix)] == prefix:
        behavior = route
        break

try:
    stdin_text = sys.stdin.read() if behavior.get("read_stdin", True) else ""
except Exception:
    stdin_text = ""

tmpdir = os.environ.get("TMPDIR")
with open(calls_file, "a", encoding="utf-8") as f:
    f.write(json.dumps({
        "argv": sys.argv,
        "cwd": os.getcwd(),
        "stdin": stdin_text,
        "env_keys": env_keys,
        "tmpdir": tmpdir,
        "tmpdir_exists": bool(tmpdir) and os.path.isdir(tmpdir),
    }, ensure_ascii=False) + "\n")

if behavior.get("child_sleep"):
    import subprocess
    child = subprocess.Popen(["sleep", str(behavior["child_sleep"])])
    (here / "child.pid").write_text(str(child.pid), encoding="utf-8")

if behavior.get("grandchild_sleep"):
    import subprocess
    target = here / "grandchild.pid"
    subprocess.Popen([sys.executable, "-c", GRANDCHILD_HELPER, str(behavior["grandchild_sleep"]), str(target)])
    deadline = time.monotonic() + 10
    while not target.exists() and time.monotonic() < deadline:
        time.sleep(0.02)

for rel, content in (behavior.get("write_files") or {}).items():
    target = Path(os.getcwd()) / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")

for event in behavior.get("events") or []:
    sys.stdout.write(json.dumps(event, ensure_ascii=False) + "\n")
if behavior.get("stdout"):
    sys.stdout.write(behavior["stdout"])
sys.stdout.flush()

if behavior.get("stderr"):
    sys.stderr.write(behavior["stderr"])
    sys.stderr.flush()

if behavior.get("sleep"):
    time.sleep(float(behavior["sleep"]))

last = behavior.get("last_message")
if last is not None and "-o" in sys.argv:
    idx = sys.argv.index("-o")
    if idx + 1 < len(sys.argv):
        Path(sys.argv[idx + 1]).write_text(last, encoding="utf-8")

sys.exit(int(behavior.get("exit_code", 0)))
'''


def make_fake_cli(directory: Path, name: str) -> Path:
    """在 directory 下写一个可执行的假命令并返回它的路径。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fake = directory / name
    fake.write_text(f"#!{sys.executable}\n" + _FAKE_BODY, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return fake


def set_behavior(fake: Path, **behavior) -> None:
    """设置假命令的行为。

    可用的键：sleep（秒）、exit_code、stdout（原样输出的字符串）、stderr、
    events（逐行输出成 JSON 的对象列表）、last_message（写进 -o 后面那个文件；
    None 表示不写）、write_files（{相对路径: 内容}，写在假命令的当前目录下）、
    child_sleep（秒；先起一个 sleep 子进程，不另起进程组，进程号写到假命令旁边的 child.pid，
    用来模拟"包装脚本带着一个真正干活的子进程"）、
    grandchild_sleep（秒；起一个和假命令同组的中间进程，由它用 start_new_session=True 另立会话
    起一个 sleep 孙进程并等它，孙进程的进程号写到假命令旁边的 grandchild.pid，
    用来模拟"Codex 把执行的命令放进各自的进程组"；假命令等这个文件出现后才继续）、
    routes（按 argv 前缀选择的行为字典），read_stdin（是否读取任务书，默认读取）；
    sequence（行为字典的列表：第 n 次调用用第 n 个，超出后一直用最后一个；
    给了它，其余的键都不看）。

    每次调用的记录里除了 argv、cwd、stdin、env_keys，还有 tmpdir（环境变量 TMPDIR 的值）
    和 tmpdir_exists（那个目录当时是否存在）。
    """
    path = Path(fake).parent / "behavior.json"
    path.write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")


def read_calls(fake: Path) -> list[dict]:
    """读出假命令被调用的全部记录。"""
    path = Path(fake).parent / "calls.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def make_git_repo(directory: Path) -> Path:
    """git init 并提交一个 a.txt，返回 resolve() 后的路径。"""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)

    def git(*args: str) -> None:
        subprocess.run(["git", "-C", str(directory), *args], check=True, capture_output=True, text=True)

    git("init", "-q")
    (directory / "a.txt").write_text("hello\n", encoding="utf-8")
    git("add", "a.txt")
    git(
        "-c", "user.name=test",
        "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "-c", "core.hooksPath=/dev/null",
        "commit", "-q", "-m", "init",
    )
    return directory.resolve()
