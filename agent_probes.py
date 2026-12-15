"""从原生 CLI 查询公开模型字段。控制通道仅用于握手与读取配置。"""
from __future__ import annotations

import contextlib
import json
import os
import re
import queue
import threading
import selectors
import signal
import subprocess
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import TypedDict, NotRequired

from agent_adapters import ACCOUNT_UNTESTED, CLI_NAMES
from agent_adapters.common import effort_name, model_name
from agent_types import AdapterError
from cli_env import directory_policy, find_bin, native_environment, normalized_path, provider_env_keys

CLIS = CLI_NAMES
CODEX_CACHE_SOURCE = 'Codex models_cache.json'
CODEX_MODEL_SOURCE = 'codex debug models'
_EXECUTABLES = {'antigravity': ('agy', 'AGY_BIN'), 'trae': ('traecli', 'TRAE_BIN'),
                'kiro': ('kiro-cli', 'KIRO_BIN'), 'deepseek': ('dsh', 'DSH_BIN')}
# 新版本才提供这些隔离能力。旧版本及预览版不能靠参数猜测实现。
_MINIMUM_VERSIONS = {'opencode': (2, 2, 6), 'kiro': (3, 9, 0)}
_PINNED_VERSIONS = {'deepseek': '0.2.3-alpha.4'}
_INVENTORY_TIMEOUT = 5.0
INVENTORY_VERSION = re.compile(
    r'[0-9]{1,9}(?:\.[0-9]{1,9}){1,2}'
    r'(?:-(?:alpha|beta|rc|dev|preview|nightly)(?:[.-]?[0-9]{1,9})?)?'
    r'(?:\+[0-9]{1,9})?', re.I | re.ASCII)
COMMON_ENV = ('HOME', 'USER', 'LOGNAME', 'SHELL', 'LANG', 'LC_ALL', 'LC_CTYPE', 'TERM',
              'HTTP_PROXY', 'HTTPS_PROXY', 'ALL_PROXY', 'NO_PROXY',
              'http_proxy', 'https_proxy', 'all_proxy', 'no_proxy')


class Model(TypedDict):
    id: str
    display_name: str
    efforts: list[str] | None
    default_effort: str | None
    resolved_model: NotRequired[str]


class CatalogSnapshot(TypedDict):
    models: list[Model]
    efforts: list[str] | None
    default_model: str | None
    default_effort: str | None
    coverage: str
    source: str
    source_fetched_at: NotRequired[float | None]
    fallback_reason: NotRequired[str]


class ProbeError(ValueError):
    """可直接对外展示的固定失败摘要，不含终端原文或账户字段。"""


class UnsupportedCommand(ProbeError):
    pass


def _value(value, validator):
    if value is None:
        return None
    try:
        return validator(value)
    except AdapterError:
        return None


def levels(values, key=None):
    if not isinstance(values, list):
        return None
    out = []
    for value in values:
        item = _value(value.get(key) if key and isinstance(value, dict) else value, effort_name)
        if item is None:
            raise ProbeError('目录中的推理强度格式无效')
        if item not in out:
            out.append(item)
    return out


def model(mid, name=None, efforts=None, default=None):
    if not _value(mid, model_name):
        raise ProbeError('目录中的模型标识格式无效')
    label = name if isinstance(name, str) and name.strip() else mid
    return Model(id=mid, display_name=' '.join(label.split())[:200], efforts=efforts, default_effort=_value(default, effort_name))


def snapshot(models, coverage, source, efforts=None, default=None):
    if not models:
        raise ProbeError('CLI 未返回可识别的模型清单')
    default_effort = next((m['default_effort'] for m in models if m['id'] == default), None)
    return CatalogSnapshot(models=models, coverage=coverage, source=source, efforts=efforts,
                           default_model=_value(default, model_name), default_effort=default_effort)


def parse_codex(data):
    rows = data.get('models', [])
    models = [model(row['slug'], row.get('display_name'), levels(row.get('supported_reasoning_levels'), 'effort'),
                    row.get('default_reasoning_level')) for row in rows]
    # 原生命令可能从远端、其内部缓存或内置清单取模型，不返回可用于判断账号权限的来源。
    return snapshot(models, 'candidates', CODEX_MODEL_SOURCE)


def _codex_disk_cache(path: Path, reason: str | None = None):
    try:
        data = json.loads(path.read_bytes())
    except FileNotFoundError:
        raise ProbeError(reason or '未找到 Codex 本机模型缓存') from None
    value = parse_codex(data)
    fetched = None
    raw_timestamp = data.get('fetched_at')
    if isinstance(raw_timestamp, str):
        try:
            timestamp = datetime.fromisoformat(raw_timestamp)
            if timestamp.tzinfo is not None:
                seconds = timestamp.timestamp()
                if seconds >= 0:
                    fetched = seconds
        except (ValueError, OverflowError, OSError):
            pass
    value.update(coverage='cached', source=CODEX_CACHE_SOURCE, source_fetched_at=fetched)
    if reason is not None:
        value['fallback_reason'] = reason
    return value


def parse_doubao(data):
    if data.get('is_error'):
        raise ProbeError('豆包未能读取账号模型目录')
    rows = data.get('result', data).get('models', [])
    models = [model(row['id'], row.get('name'), levels(row.get('efforts')), row.get('default_effort')) for row in rows]
    default = next((row['id'] for row in rows if row.get('is_default') is True), None)
    return snapshot(models, 'account', 'doubao model list --json', default=default)


def parse_claude(data, *, candidate=False, efforts=None):
    models = []
    default = None
    for row in data.get('models', []):
        item = model(row['value'], row.get('displayName'), None if candidate else levels(row.get('supportedEffortLevels', [])))
        resolved = _value(row.get('resolvedModel'), model_name)
        if resolved:
            item['resolved_model'] = resolved
            if item['id'] == 'default':
                default = resolved
        models.append(item)
    cli = 'codebuddy' if candidate else 'claude'
    return snapshot(models, 'candidates' if candidate else 'account', f'{cli} stream-json initialize', efforts, default)


def help_levels(help_text, flag):
    lines = help_text.splitlines()
    for i, line in enumerate(lines):
        if not re.match(r'^\s*(?:-\w,\s*)?' + re.escape(flag) + r'(?:\s|$)', line):
            continue
        block = [line]
        for following in lines[i + 1:]:
            if not following.strip() or following.lstrip().startswith('-'):
                break
            block.append(following)
        chunks = re.findall(r'\[possible values:\s*([^\]]+)\]|\(([^()]+)\)', ' '.join(block), re.I)
        for a, b in chunks:
            words = [x.strip(' \t\"\'') for x in re.split(r'[,|]', a or b)]
            if all(_value(x, effort_name) for x in words):
                return list(dict.fromkeys(words))
    raise ProbeError(f'CLI 帮助中缺少 {flag} 的可选值')


def parse_copilot(config, help_text):
    inside = False
    models = []
    for line in config.splitlines():
        heading = re.match(r'^\s*`([^`]+)`:', line)
        if heading:
            if inside:
                break
            inside = heading[1] == 'model'
        elif inside:
            match = re.fullmatch(r'\s*-\s+"([^"\s]+)"\s*', line)
            if match:
                models.append(model(match[1]))
    return snapshot(models, 'candidates', 'copilot help config + copilot --help', help_levels(help_text, '--reasoning-effort'))


def parse_agy(output, help_text):
    options = help_levels(help_text, '--effort')
    models = []
    for line in output.splitlines():
        if '\t' in line:
            mid, name = line.split('\t', 1)
            mid = mid.strip()
            variant = next((e for e in options if mid.endswith('-' + e)), None)
            models.append(model(mid, name, [variant] if variant else None))
    return snapshot(models, 'account', 'agy models + agy --help', options)


def parse_acp(data, options):
    config = next((row for row in data.get('configOptions', []) if row.get('id') == 'model'), {})
    models = []
    for row in config.get('options', []):
        raw = row.get('_meta', {}).get('effortOptions')
        efforts = levels(raw, 'value')
        if efforts is not None:
            efforts = [value for value in efforts if value in options]
        models.append(model(row['value'], row.get('name'), efforts))
    return snapshot(models, 'session', 'codebuddy --acp initialize + session/new + codebuddy --help', options, config.get('currentValue'))


def _acp_choices(config):
    for option in config.get('options', []):
        yield from option.get('options', [option])


def parse_session_models(data, source):
    options = data.get('configOptions') or []
    config = next((option for option in options
                   if option.get('category') == 'model' or option.get('id') == 'model'), {})
    if config:
        current_model = config.get('currentValue')
        effort = next((option for option in options if option.get('category') == 'thought_level'
                       or option.get('id') in ('thinking', 'effortLevel')), {})
        effort_values = list(_acp_choices(effort))
        current_efforts = levels(effort_values, 'value') if effort_values else None
        models = []
        for row in _acp_choices(config):
            selected = row['value'] == current_model
            models.append(model(row['value'], row.get('name'), current_efforts if selected else None,
                                effort.get('currentValue') if selected else None))
        return snapshot(models, 'session', source, default=current_model)
    native = data.get('models') or {}
    models = [model(row['modelId'], row.get('name')) for row in native.get('availableModels', [])]
    return snapshot(models, 'session', source, default=native.get('currentModelId'))


def parse_opencode_models(output):
    ids = dict.fromkeys(line.strip() for line in output.splitlines()
                        if re.fullmatch(r'[\w.-]+/[\w.:/@+\[\]-]+', line.strip()))
    return snapshot([model(mid) for mid in ids], 'candidates', 'opencode models')


def parse_grok_models(output):
    models = []
    default = None
    listing = False
    for line in output.splitlines():
        if line.startswith('Default model: '):
            default = line.removeprefix('Default model: ').strip()
        elif line.strip() == 'Available models:':
            listing = True
        elif listing and (row := re.fullmatch(r'  [-*] (\S+)(?: \(default\))?', line)):
            models.append(model(row[1]))
    return snapshot(models, 'candidates', 'grok models', default=default)


def _error(output, code):
    detail = output.lower()
    if re.search(r'unknown (?:sub)?command|unrecognized subcommand|unexpected argument|no such command', detail):
        return UnsupportedCommand('当前 CLI 版本不支持目录命令')
    if re.search(r'unauthorized|forbidden|oauth|sign[ -]?in|log[ -]?in|authentication|未登录', detail):
        return ProbeError('CLI 登录或账户授权失败')
    if re.search(r'offline|network|connection|timeout|网络|离线', detail):
        return ProbeError('CLI 网络查询失败')
    return ProbeError(f'目录命令失败（退出码 {code}）')


def cli_binary(cli):
    if cli not in CLIS:
        return None
    return find_bin(*_EXECUTABLES.get(cli, (cli, cli.upper() + '_BIN')))


class _Commands:
    def __init__(self, cli, cwd, timeout, stop, *, binary=None):
        self.exe = binary or cli_binary(cli)
        self.cwd = cwd
        self.end = time.monotonic() + timeout
        self.stop = stop
        # DeepSeek 目录只查询本机版本，不需要账户凭据。
        provider = () if cli == 'deepseek' else provider_env_keys(cli)
        self.env = native_environment(COMMON_ENV, provider)
        self.env.update(PATH=normalized_path(), TMPDIR=cwd, NO_COLOR='1', DISABLE_AUTOUPDATER='1')
        if cli == 'codebuddy':
            self.env['CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS'] = '1'

    def remaining(self):
        if self.stop is not None and self.stop.is_set():
            raise ProbeError('服务关闭，目录查询已取消')
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise ProbeError('CLI 目录查询超时')
        return min(0.25, remaining)

    @contextlib.contextmanager
    def process(self, args, capture_stderr=False):
        self.remaining()
        if not self.exe:
            raise UnsupportedCommand('找不到 CLI 可执行文件')
        proc = subprocess.Popen([self.exe, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
                                cwd=self.cwd, env=self.env, start_new_session=os.name != "nt", bufsize=0)
        try:
            yield proc
        finally:
            with contextlib.suppress(ProcessLookupError):
                if os.name == 'nt':
                    if proc.poll() is None:
                        proc.kill()
                else:
                    os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            proc.stdin.close()
            proc.stdout.close()
            if proc.stderr is not None:
                proc.stderr.close()

    def capture(self, *args):
        with self.process(args, capture_stderr=True) as proc:
            while True:
                try:
                    stdout, stderr = proc.communicate(timeout=self.remaining())
                    return proc.returncode, stdout, stderr
                except subprocess.TimeoutExpired:
                    pass

    def run(self, *args):
        code, stdout, stderr = self.capture(*args)
        if code:
            raise _error((stderr + stdout).decode(errors='replace'), code)
        return (stdout or stderr).decode(errors='replace')

    def exchange(self, args, messages, extract):
        # 每一条请求都等到相应 ID 的成功应答再继续。stdio 可能一直保持打开。
        with self.process(args) as proc, selectors.DefaultSelector() as selector:
            if os.name == 'nt':
                chunks = queue.Queue()
                def read_pipe():
                    try:
                        while data := proc.stdout.read(65536):
                            chunks.put(data)
                    except (OSError, ValueError):
                        pass
                    finally:
                        chunks.put(b'')
                threading.Thread(target=read_pipe, daemon=True).start()
            else:
                selector.register(proc.stdout, selectors.EVENT_READ)
            pending = bytearray()
            for msg in messages:
                proc.stdin.write(json.dumps(msg).encode() + b'\n')
                proc.stdin.flush()
                while True:
                    self.remaining()
                    pos = pending.find(b'\n')
                    if pos < 0:
                        if os.name == 'nt':
                            try:
                                chunk = chunks.get(timeout=self.remaining())
                            except queue.Empty:
                                continue
                        else:
                            if not selector.select(self.remaining()):
                                continue
                            chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            raise ProbeError('CLI 控制通道关闭，未收到预期的目录应答')
                        pending.extend(chunk)
                        if len(pending) > 16 * 1024 * 1024:
                            raise ProbeError('CLI 控制应答超过大小限制')
                        continue
                    line = bytes(pending[:pos])
                    del pending[:pos + 1]
                    try:
                        event = json.loads(line)
                    except (UnicodeError, ValueError):
                        continue
                    if isinstance(event, dict):
                        result = extract(event, msg)
                        if result is not None:
                            break
            return result


_BUDDY_ARGS = ['--setting-sources', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
               '--tools', '', '--permission-mode', 'dontAsk', '--no-session-persistence']


def _stream(cmd, cli):
    args = ['--safe-mode', '--no-session-persistence', '--tools', ''] if cli == 'claude' else _BUDDY_ARGS
    if cli == 'claude' and directory_policy() is not None:
        args += ['--restricted', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}',
                 '--permission-mode', 'plan', '--permission-prompts', 'none']
    args = [*args, '-p', '--input-format', 'stream-json', '--output-format', 'stream-json', '--verbose']
    message = {'type': 'control_request', 'request_id': 'catalog', 'request': {'subtype': 'initialize'}}
    def response(event, msg):
        reply = event.get('response')
        if event.get('type') != 'control_response' or not isinstance(reply, dict) or reply.get('request_id') != msg['request_id']:
            return None
        if reply.get('subtype') != 'success':
            raise ProbeError('CLI 拒绝目录初始化请求')
        return reply.get('response', {})
    return cmd.exchange(args, [message], response)


def _acp(cmd, args, label):
    messages = [{'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {'protocolVersion': 1, 'clientCapabilities': {}}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'session/new', 'params': {'cwd': cmd.cwd, 'mcpServers': []}}]
    def response(event, msg):
        if event.get('id') != msg['id'] or 'method' in event:
            return None
        if 'error' in event or not isinstance(event.get('result'), dict):
            raise ProbeError(f'{label} ACP 拒绝目录请求')
        return event['result']
    return cmd.exchange(args, messages, response)


def _json_document(text):
    # 有些 CLI 会往 stderr 写诊断，合流后只接受完整的 JSON 文档或单行结果。
    try:
        return json.loads(text)
    except ValueError:
        for line in reversed(text.splitlines()):
            if line.startswith('{'):
                try:
                    item = json.loads(line)
                except ValueError:
                    continue
                if 'models' in item or 'result' in item:
                    return item
        raise ProbeError('CLI 返回了无法识别的 JSON 目录') from None


def cli_version(cli, *, timeout=6, stop=None):
    with tempfile.TemporaryDirectory(prefix='cli-agent-runner-version-') as cwd:
        cmd = _Commands(cli, cwd, timeout, stop)
        try:
            text = cmd.run('--version')
        except (OSError, ProbeError):
            return None
        return _parse_version(text)


def _parse_version(text):
    # 只存版本号，避免首次运行提示、路径或环境诊断进入缓存。
    match = re.search(r'(?<![\w.])v?(\d+\.\d+(?:\.\d+)?(?:[-+][A-Za-z0-9.-]+)?)(?!\w|\.\d)', text)
    return match[1] if match else None


def _codex_auth(cmd):
    # 原生命令可能写 stderr，且输出中可能带账号或密钥片段。只读取明确的登录标志。
    code, stdout, stderr = cmd.capture('login', 'status')
    lines = (stdout + b'\n' + stderr).decode(errors='replace').splitlines()
    if not code and any(re.fullmatch(r'logged in(?: (?:using|with) .+)?', s.strip(), re.I) for s in lines):
        return 'logged_in'
    if code and any(re.fullmatch(r'not logged in[.!]?', s.strip(), re.I) for s in lines):
        return 'unavailable'
    return 'unknown'


def _claude_auth(cmd):
    code, stdout, _ = cmd.capture('auth', 'status', '--json')
    try:
        status = json.loads(stdout)
    except (ValueError, RecursionError):
        return 'unknown'
    logged_in = status.get('loggedIn') if isinstance(status, dict) else None
    if logged_in is True and code == 0:
        return 'logged_in'
    return 'unavailable' if logged_in is False else 'unknown'


def _inspect_cli(cli, binary, row, deadline, stop):
    if time.monotonic() >= deadline or (stop is not None and stop.is_set()):
        return
    try:
        with tempfile.TemporaryDirectory(prefix='cli-agent-runner-inspect-') as cwd:
            cmd = _Commands(cli, cwd, 0, stop, binary=binary)
            cmd.end = min(deadline, time.monotonic() + _INVENTORY_TIMEOUT / 2)
            code, stdout, stderr = cmd.capture('--version')
            row['runnable'] = not code
            if code:
                return
            version = _parse_version((stdout or stderr).decode(errors='replace'))
            # 禁止把形似版本的任意后缀、诊断、账号或可执行文件路径写入节点缓存。
            if version and INVENTORY_VERSION.fullmatch(version):
                row['version'] = version
                try:
                    if cli in _MINIMUM_VERSIONS or cli in _PINNED_VERSIONS:
                        _check_supported_version(cli, version)
                    row['supported'] = True
                except ProbeError:
                    row['supported'] = False
            if cli in ('codex', 'claude') and directory_policy() is None:
                cmd.end = deadline
                row['auth'] = _codex_auth(cmd) if cli == 'codex' else _claude_auth(cmd)
    except ProbeError:
        pass  # 超时或取消不能证明 CLI 不可用。
    except OSError:
        if row['runnable'] is None:
            row['runnable'] = False


def inventory(clis=CLIS, stop=None):
    """只检查策略允许的命令，所有 CLI 共享时限。未核验的能力和登录状态保持未知。"""
    policy = directory_policy()
    allowed = policy.clis if policy else CLIS
    selected = {cli: cli_binary(cli) for cli in dict.fromkeys(clis) if cli in allowed}
    rows = {cli: dict(installed=bool(binary), runnable=None if binary else False, version=None,
                      auth='unknown', supported=None) for cli, binary in selected.items()}
    installed = [cli for cli, binary in selected.items() if binary]
    if installed and not (stop is not None and stop.is_set()):
        deadline = time.monotonic() + _INVENTORY_TIMEOUT
        with ThreadPoolExecutor(max_workers=min(8, len(installed)), thread_name_prefix='cli-inventory') as pool:
            pending = [pool.submit(_inspect_cli, cli, selected[cli], rows[cli], deadline, stop) for cli in installed]
            for task in pending:
                task.result()
    return rows


def require_supported_version(cli: str) -> None:
    if cli in _MINIMUM_VERSIONS or cli in _PINNED_VERSIONS:
        _check_supported_version(cli, cli_version(cli))


def _check_supported_version(cli, version):
    if pinned := _PINNED_VERSIONS.get(cli):
        if version != pinned:
            raise ProbeError(f'{cli} 适配器要求 {pinned}；当前版本：{version or "未知"}')
        return
    minimum = _MINIMUM_VERSIONS[cli]
    parsed = re.fullmatch(r'(\d+)\.(\d+)\.(\d+)(?:\+[A-Za-z0-9.-]+)?', version or '')
    actual = tuple(map(int, parsed.groups())) if parsed else ()
    if not actual or actual[0] != minimum[0] or actual < minimum:
        required = '.'.join(map(str, minimum))
        raise ProbeError(f'{cli} 适配器要求 {required} 或同一主版本的更新稳定版；当前版本：{version or "未知"}')


def probe_catalog(cli, *, allow_fallback=True, timeout=30, stop=None):
    if cli not in CLIS:
        raise ProbeError('不支持的 CLI')
    with tempfile.TemporaryDirectory(prefix='cli-agent-runner-models-') as cwd:
        cmd = _Commands(cli, cwd, timeout, stop)
        try:
            if cli in ACCOUNT_UNTESTED and not cmd.exe:
                raise UnsupportedCommand('找不到 CLI 可执行文件')
            if cli == 'codex':
                reason = None
                if directory_policy() is None:
                    try:
                        return parse_codex(_json_document(cmd.run('debug', 'models')))
                    except UnsupportedCommand as exc:
                        if not allow_fallback:
                            raise
                        reason = str(exc)
                # 目录版避免 debug models 读取普通 CLI 的提供商设置，只刷新原生缓存的视图。
                home = None if directory_policy() is not None else os.environ.get('CODEX_HOME')
                path = Path(home).expanduser() if home else Path.home() / '.codex'
                return _codex_disk_cache(path / 'models_cache.json', reason)
            if cli == 'doubao':
                return parse_doubao(_json_document(cmd.run('model', 'list', '--json')))
            if cli == 'copilot':
                return parse_copilot(cmd.run('help', 'config'), cmd.run('--help'))
            if cli == 'antigravity':
                return parse_agy(cmd.run('models'), cmd.run('--help'))
            if cli == 'claude':
                return parse_claude(_stream(cmd, cli))
            if cli in _MINIMUM_VERSIONS or cli in _PINNED_VERSIONS:
                _check_supported_version(cli, _parse_version(cmd.run('--version')))
            if cli == 'deepseek':
                # 随固定 headless 版本提供的默认模型，和 ACP 模型选项或账户权限无关。
                return snapshot([model('deepseek-flash')], 'candidates', 'dsh default headless profile',
                                default='deepseek-flash')
            if cli == 'opencode':
                from agent_adapters import opencode

                cmd.env.update(opencode.read_environment(Path(cwd) / 'config'))
                return parse_opencode_models(cmd.run('models', '--standalone'))
            if cli == 'grok':
                from agent_adapters import grok

                cmd.env.update(grok.read_environment())
                return parse_grok_models(cmd.run('--no-auto-update', 'models'))
            if cli == 'kiro':
                from agent_adapters import kiro

                args = ['acp', '--agent-engine=v3', '--workspace-trust=untrusted']
                cmd.env.update(kiro.read_environment())
                return parse_session_models(_acp(cmd, args, 'Kiro CLI'), 'kiro-cli acp session/new')
            if cli == 'qwen':
                from agent_adapters import qwen

                return parse_session_models(_acp(cmd, qwen.CATALOG_ARGS, 'Qwen Code'), 'qwen --acp session/new')
            if cli == 'kimi':
                from agent_adapters import kimi

                cmd.env.update(kimi.read_environment(Path(cwd)))
                return parse_session_models(_acp(cmd, kimi.CATALOG_ARGS, 'Kimi Code'), 'kimi acp session/new')
            if cli == 'trae':
                raise ProbeError('TRAE CLI 尚无已确认的隔离模型目录查询，请用其原生 /model 列表')
            if cli != 'codebuddy':
                raise ProbeError('CLI 未提供可识别的模型目录')
            options = help_levels(cmd.run('--help'), '--effort')
            # 首次探测为只读 stream-json 后备握手预留同一总时限的一部分。
            deadline = cmd.end
            if allow_fallback:
                cmd.end -= max(0, deadline - time.monotonic()) / 3
            try:
                return parse_acp(_acp(cmd, ['--acp', *_BUDDY_ARGS], 'CodeBuddy'), options)
            except (ProbeError, OSError, KeyError, TypeError, ValueError, AttributeError):
                if not allow_fallback:
                    raise
                cmd.end = deadline
                return parse_claude(_stream(cmd, cli), candidate=True, efforts=options)
        except ProbeError:
            raise
        except (OSError, KeyError, TypeError, ValueError, AttributeError, RecursionError):
            raise ProbeError('无法读取 CLI 模型目录或目录格式已变化') from None
