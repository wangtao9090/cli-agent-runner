"""任务输出只经过脱敏后落盘，进程身份按 PID、创建时间和进程组核对。"""
from __future__ import annotations

import json
import os
import re
import selectors
import subprocess
import sys
import time
from contextlib import ExitStack
from pathlib import Path

import cli_env
import agent_runtime as core
from agent_types import LaunchSpec

_COMMON = ("HOME", "PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE", "TERM",
           "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy")
_CREDENTIAL = re.compile(r"token|api_?key|secret|passwd|password|credential|authorization|cookie|private_?key", re.I)
_PRIVATE_FIELD = re.compile(r"^(?:account(?:id|info|uuid)?|user(?:id|uuid|email)|email(?:address)?|"
                            r"org(?:anization)?(?:id|uuid|name)?|oauthAccount|accountEmail|user|subscriptionType|billing(?:type|info)|apiKeySource)$", re.I)
_TOKEN = re.compile(r"\b(?:sk-[\w-]{12,}|gh[pousr]_[\w-]{12,}|github_pat_[\w-]+|"
                    r"AIza[\w-]{24,}|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b")
_INLINE = re.compile(r'(?i)(\b(?:bearer\s+|(?:api[_-]?key|(?:access|refresh)[_-]?tokens?|password|'
                     r'account[_-]?id|user[_-]?id|email|organization[_-]?id)["\x27]?\s*[:=]\s*["\x27]?))'
                     r'[^\s,"\x27}\]]+')
# 某些 CLI 把整个凭据集合嵌入非 JSON 错误行，此时无法逐字段信任其内容。
_TOKEN_BUNDLE = re.compile(r"""(?i)(\b(?:access|refresh)[_-]?tokens?["']?\s*[:=]\s*)[\[{][^\n]*""")
_PROXY = re.compile(r"(://)[^/\s@]+:[^/\s@]+@")


# 仅在明确的用量对象内保留原生 CLI 用到的非负整数计数。
_USAGE_CONTAINERS = {"usage", "modelusage", "usagemetadata"}
_TOKEN_COUNTS = {
    "cachereadtokens", "cachewritetokens", "cachedreadtokens", "cachedwritetokens", "thoughttokens",
    "cachewriteinputtokens", "reasoningoutputtokens", "inputtokens", "outputtokens", "totaltokens", "cachedtokens", "cachedinputtokens",
    "cachecreationinputtokens", "cachereadinputtokens", "prompttokens", "completiontokens",
    "reasoningtokens", "thinkingtokens", "prompttokencount", "candidatestokencount",
    "cachedcontenttokencount", "thoughttokencount", "thoughtstokencount", "totaltokencount",
}


def child_env(spec: LaunchSpec) -> dict[str, str]:
    env = cli_env.native_environment(_COMMON, spec.env_keys)
    env["PATH"] = cli_env.normalized_path(env.get("PATH", ""))
    return {**env, **spec.env_overrides}


class Redactor:
    def __init__(self, env: dict[str, str]):
        self.values = sorted({v for k, v in env.items() if v and _CREDENTIAL.search(k)}, key=len, reverse=True)

    @classmethod
    def for_runner(cls) -> Redactor:
        if cli_env.directory_policy() is not None:
            return cls({})
        return cls({key: os.environ[key] for key in os.environ if _CREDENTIAL.search(key)})

    def text(self, text: str) -> str:
        for secret in self.values:
            text = text.replace(secret, "[已隐藏]")
        text = _TOKEN_BUNDLE.sub(r"\1…", text)
        return _INLINE.sub(r"\1[已隐藏]", _TOKEN.sub("[已隐藏]", _PROXY.sub(r"\1[已隐藏]@", text)))

    def clean(self, value, *, in_usage=False, step_part=False):
        if isinstance(value, dict):
            safe = {}
            for key, item in value.items():
                field = key.replace("_", "").replace("-", "").lower()
                if _PRIVATE_FIELD.fullmatch(field):
                    continue
                if step_part and key == "tokens" and isinstance(item, dict):
                    # OpenCode 的 step_finish.part.tokens 是计数容器，只接受指定字段的数值。
                    counts = {k: v for k, v in item.items() if k in ("input", "output", "reasoning", "total")
                              and type(v) is int and v >= 0}
                    if isinstance(item.get("cache"), dict):
                        counts["cache"] = {k: v for k, v in item["cache"].items()
                                           if k in ("read", "write") and type(v) is int and v >= 0}
                    safe[key] = counts
                    continue
                if _CREDENTIAL.search(key):
                    if in_usage and field in _TOKEN_COUNTS and type(item) is int and item >= 0:
                        safe[key] = item
                    continue
                safe[self.text(key)] = self.clean(
                    item, in_usage=in_usage or field in _USAGE_CONTAINERS or (
                        key == "data" and value.get("type") == "assistant.usage"),
                    step_part=key == "part" and value.get("type") == "step_finish")
            return safe
        if isinstance(value, list):
            return [self.clean(item, in_usage=in_usage) for item in value]
        return self.text(value) if isinstance(value, str) else value

    def line(self, raw: bytes) -> str:
        text = raw.decode("utf-8", "replace")
        try:
            value = json.loads(text)
        except (ValueError, RecursionError):
            return self.text(text)
        if isinstance(value, (dict, list)):
            safe = self.clean(value)
            return json.dumps(safe, ensure_ascii=False) if safe != value else text
        return self.text(text)


def identity(pid, table):
    info = (table or {}).get(pid)
    if info and pid > 1 and info.pgid == pid:
        return {"pid": pid, "pgid": info.pgid, "lstart": info.lstart}
    return None


def matches(record, table):
    return (isinstance(record, dict) and type(record.get("pid")) is int and
            record == identity(record["pid"], table))


def orphan_tracker(directory, table):
    root = core._read_json(directory / "cli.json")
    known = {ident: pgid for ident, pgid in core._load_descendants(directory).items()
             if (info := (table or {}).get(ident[0])) and info.pgid == pgid and info.lstart == ident[1]}
    tracker = core._ProcessTracker(directory, None, known)
    if matches(root, table):
        tracker.cli_pid = root["pid"]
        tracker.cli_ident = (root["pid"], root["lstart"])
    return tracker


_JSON_PREFIX = re.compile(rb'^\s*(?:\{\s*(?:"|$)|\[\s*(?:[{"\[]|$))')


class _SafeStream:
    """逐行日志可以即时写出；跨行 JSON 先收集完整对象再过滤嵌套账户字段。"""

    def __init__(self, output, redactor):
        self.output = output
        self.redactor = redactor
        self.fragments = []
        self.depth = 0
        self.quoted = False
        self.escaped = False

    def line(self, raw):
        if not self.fragments and not _JSON_PREFIX.match(raw):
            self.output.write(self.redactor.line(raw) + "\n")
            return
        self.fragments.append(raw)
        for char in raw:
            if self.escaped:
                self.escaped = False
            elif self.quoted and char == 92:
                self.escaped = True
            elif char == 34:
                self.quoted = not self.quoted
            elif not self.quoted:
                if char in (91, 123):
                    self.depth += 1
                elif char in (93, 125):
                    self.depth -= 1
        if self.depth <= 0:
            self.output.write(self.redactor.line(b"\n".join(self.fragments)) + "\n")
            self.fragments.clear()
            self.depth = 0
            self.quoted = False
            self.escaped = False

    def finish(self):
        if self.fragments:
            # 截断的事件不能可靠地判断账户对象的边界。
            self.output.write("（CLI 输出了未闭合的结构化数据）\n")
        self.output.flush()


class OutputPump:
    """同时收取输出、送 stdin，不能让大任务书或没换行的日志阻塞超时检查。"""

    def __init__(self, stack, directory, redactor):
        self.stack = stack
        self.selector = stack.enter_context(selectors.DefaultSelector())
        self.directory = directory
        self.redactor = redactor
        self.pending = {}
        self.input = memoryview(b"")

    def output(self, source, filename):
        source = self.stack.enter_context(source)
        dest = self.stack.enter_context((self.directory / filename).open("w", encoding="utf-8"))
        self.pending[source] = bytearray()
        os.set_blocking(source.fileno(), False)
        self.selector.register(source, selectors.EVENT_READ, _SafeStream(dest, self.redactor))

    def send(self, dest, data):
        if not data:
            dest.close()
            return
        self.stack.enter_context(dest)
        self.input = memoryview(data)
        os.set_blocking(dest.fileno(), False)
        self.selector.register(dest, selectors.EVENT_WRITE)

    def tick(self, timeout):
        for key, mode in self.selector.select(timeout):
            stream = key.fileobj
            if mode == selectors.EVENT_WRITE:
                try:
                    sent = os.write(key.fd, self.input[:32768])
                    self.input = self.input[sent:]
                except BrokenPipeError:
                    self.input = memoryview(b"")
                if not self.input:
                    self.selector.unregister(stream)
                    stream.close()
                continue
            block = os.read(key.fd, 65536)
            buf = self.pending[stream]
            lines = block.split(b"\n")
            if len(lines) > 1:
                buf.extend(lines[0])
                key.data.line(bytes(buf))
                for line in lines[1:-1]:
                    key.data.line(line)
                buf.clear()
                key.data.output.flush()
            buf.extend(lines[-1])
            if not block:
                if buf:
                    key.data.line(bytes(buf))
                key.data.finish()
                self.selector.unregister(stream)
                stream.close()


def execute(directory, attempt_dir, spec, request, stop_state, protected):
    """子进程及其已观测到的后代全部收尾后，才允许上层读取输出和工作区。"""
    env = child_env(spec)
    tmp = spec.env_overrides.get("TMPDIR")
    if tmp:
        Path(tmp).mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = list(spec.argv)
    with ExitStack() as stack:
        pump = OutputPump(stack, attempt_dir, Redactor(env))
        # Codex 0.174.0 会关闭额外的输出描述符。JSON 事件包含完整最终消息，
        # 不传 -o，从而不会让 CLI 先把未脱敏的正文写入任务目录。
        if request.cli == "codex" and "-o" in argv:
            index = argv.index("-o")
            del argv[index:index + 2]
        # 先让子进程等待身份核验。监督者若在 Popen 和记录身份之间退出，
        # 管道自动关闭，子进程随即退出，未经记录的 CLI 不会开始执行。
        gate_read, gate_write = os.pipe()
        gate_reader = stack.enter_context(os.fdopen(gate_read, "rb"))
        gate_writer = stack.enter_context(os.fdopen(gate_write, "wb"))
        # 启动器只按已筛选的键取值，避免把解释器启动后环境中的额外变量交给 CLI。
        command = [
            sys.executable, str(Path(__file__).resolve()), "--exec-after-record",
            str(gate_read), json.dumps(list(env)), *argv,
        ]
        proc = subprocess.Popen(command, cwd=request.cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=(gate_read,),
                                start_new_session=True)
        tracker = core._ProcessTracker(directory, proc.pid)
        alive = lambda: proc.poll() is None
        state = None
        try:
            gate_reader.close()
            pump.output(proc.stdout, "events.jsonl")
            pump.output(proc.stderr, "stderr.log")
            pump.send(proc.stdin, spec.stdin)
            table = tracker.refresh(alive)
            record = identity(proc.pid, table) if tracker.cli_ident else None
            if record:
                core._write_json_atomic(directory / "cli.json", record)
                gate_writer.write(b"1")
                gate_writer.close()
            elif alive():
                raise RuntimeError("无法核验 CLI 进程身份")
            next_scan = time.monotonic() + 1
            while alive():
                state = stop_state()
                if state:
                    break
                pump.tick(.08)
                if time.monotonic() >= next_scan:
                    tracker.refresh(alive)
                    next_scan = time.monotonic() + 1
        finally:
            core._terminate(tracker, protected, alive, reap=proc.poll)
            if alive():
                proc.kill()
            proc.wait()
        # 退出时管道中可能还有输出。通常读到 EOF，若有未观测到的脱离进程持有管道则限时收尾。
        end = time.monotonic() + 1
        while pump.selector.get_map() and time.monotonic() < end:
            pump.tick(.05)
        return proc.returncode, state or stop_state()


if __name__ == "__main__" and len(sys.argv) >= 5 and sys.argv[1] == "--exec-after-record":
    with os.fdopen(int(sys.argv[2]), "rb") as gate:
        authorized = gate.read(1) == b"1"
    if authorized:
        env_names = json.loads(sys.argv[3])
        launch_env = {name: os.environ[name] for name in env_names if name in os.environ}
        os.execvpe(sys.argv[4], sys.argv[4:], launch_env)
    sys.exit(1)
