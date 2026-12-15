"""共享的本机模型目录、派发校验和随 MCP 会话运行的刷新时钟。"""
from __future__ import annotations

import asyncio
import contextlib
import errno
import agent_locks
import json
import logging
import os
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from typing import NotRequired

from agent_adapters import ACCOUNT_UNTESTED
from agent_adapters.common import effort_name, model_name
from agent_types import AdapterError
from cli_env import resolve_data_dir
from agent_probes import CLIS, CODEX_CACHE_SOURCE, CODEX_MODEL_SOURCE, CatalogSnapshot, ProbeError, cli_version, probe_catalog


_LOG = logging.getLogger(__name__)
_FAILED_REFRESH_RETRY_SEC = 60


class CatalogEntry(CatalogSnapshot):
    cli: str
    version: str | None
    last_attempt: float | None
    last_success: float | None
    error: str | None
    account_tested: NotRequired[bool]


class CatalogError(ValueError):
    pass


def _unknown(cli):
    return CatalogEntry(cli=cli, coverage='unknown', models=[], efforts=None, default_model=None,
                        default_effort=None, source='', version=None, last_attempt=None,
                        last_success=None, error=None)


def _optional_strings(values):
    return values is None or isinstance(values, list) and all(isinstance(v, str) for v in values)


def _valid_entry(cli, entry):
    fields = _unknown(cli).keys()
    if not isinstance(entry, dict) or not fields <= entry.keys() <= fields | {'source_fetched_at'}:
        return False
    if entry['cli'] != cli or entry['coverage'] not in ('account', 'cached', 'candidates', 'session', 'unknown'):
        return False
    if not _optional_strings(entry['efforts']):
        return False
    for key in ('last_success', 'last_attempt', 'source_fetched_at'):
        value = entry.get(key)
        if value is not None and (type(value) not in (float, int) or not 0 <= value <= sys.float_info.max):
            return False
    for key in ('source', 'default_model', 'default_effort', 'version', 'error'):
        if entry[key] is not None and not isinstance(entry[key], str):
            return False
    if not isinstance(entry['models'], list):
        return False
    required = {'id', 'display_name', 'efforts', 'default_effort'}
    for m in entry['models']:
        if not isinstance(m, dict) or not required <= m.keys() <= required | {'resolved_model'}:
            return False
        if not isinstance(m['id'], str) or not isinstance(m['display_name'], str) or not _optional_strings(m['efforts']):
            return False
        if any(m.get(k) is not None and not isinstance(m[k], str) for k in ('default_effort', 'resolved_model')):
            return False
    return True


class Catalog:
    def __init__(self, data_dir=None, *, probe=probe_catalog, version=cli_version,
                 monotonic=time.monotonic, sleep=asyncio.sleep, enabled_clis=CLIS):
        self.root = resolve_data_dir(data_dir)
        self.path = self.root / 'catalog.json'
        self._probe = probe
        self._version = version
        self._clock = monotonic
        self._sleep = sleep
        self._checked = {}
        self.clis = tuple(enabled_clis)
        self._version_locks = {cli: threading.Lock() for cli in self.clis}

    def _check_cli(self, cli):
        if cli not in self.clis:
            if self.clis != CLIS:
                raise CatalogError('目录版未启用该 CLI。请在目录版设置中选择要启用的 CLI')
            raise CatalogError('不支持的 CLI，可选 ' + '、'.join(CLIS))

    def _read(self):
        # 写入只用原子替换，读者能在探测进行期间直接读上次的快照。
        try:
            entries = json.loads(self.path.read_bytes())
        except (FileNotFoundError, ValueError, RecursionError):
            return {}
        if not isinstance(entries, dict):
            return {}
        valid = {}
        for cli, entry in entries.items():
            if cli not in CLIS or not _valid_entry(cli, entry):
                continue
            if cli == 'codex' and entry['source'] == CODEX_CACHE_SOURCE and entry['coverage'] != 'cached':
                # 旧格式把磁盘回读统计为了账号刷新，无法从目录恢复真实的上游时间。
                entry.update(coverage='cached', last_success=None, source_fetched_at=None)
            elif cli == 'codex' and entry['source'] == CODEX_MODEL_SOURCE and entry['coverage'] == 'account':
                entry['coverage'] = 'candidates'
            valid[cli] = entry
        return valid

    def _entry(self, cli):
        return self._read().get(cli, _unknown(cli))

    @contextlib.contextmanager
    def _lock(self, name, stop=None):
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(self.root / (name + '.lock'), 'a+b') as handle:
            if stop is None:
                agent_locks.acquire(handle)
            else:
                while not stop.is_set():
                    try:
                        agent_locks.acquire(handle, blocking=False)
                        break
                    except BlockingIOError:
                        stop.wait(0.05)
                else:
                    raise ProbeError('服务关闭，目录查询已取消')
            yield

    def _commit(self, cli, entry, stop=None):
        with self._lock('catalog', stop):
            entries = self._read()
            entries[cli] = entry
            tmp = tempfile.NamedTemporaryFile('w', dir=self.root, encoding='utf-8', delete=False)
            path = Path(tmp.name)
            try:
                with tmp:
                    json.dump(entries, tmp, ensure_ascii=False)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                # Windows 不允许替换仍被当前进程打开的临时文件。
                os.replace(path, self.path)
            finally:
                path.unlink(missing_ok=True)

    def _refresh(self, cli, stop=None, observed_version=None, before=None):
        self._check_cli(cli)
        try:
            if before is None:
                before = self._entry(cli)
            return self._refresh_locked(cli, stop, observed_version, before)
        except OSError as exc:
            if stop is not None and stop.is_set():
                raise ProbeError('服务关闭，目录查询已取消') from exc
            code = errno.errorcode.get(exc.errno, 'IO')
            error = f'目录缓存读写失败（{code}）'
            _LOG.warning('%s %s', cli, error)
            return {**(before or _unknown(cli)), 'last_attempt': time.time(), 'error': error}

    def _refresh_locked(self, cli, stop, observed_version, before):
        # 同 CLI 用独立文件锁。拿锁前后比较最近尝试，跨线程和跨 MCP 进程均能复用在途查询。
        with self._lock('catalog-' + cli, stop):
            entry = self._entry(cli)
            if before['last_attempt'] != entry['last_attempt']:
                return entry
            attempted = time.time()
            version = observed_version if observed_version is not None else self._version(cli, stop=stop)
            try:
                value = dict(self._probe(cli, allow_fallback=entry['last_success'] is None, stop=stop))
            except ProbeError as exc:
                if stop is not None and stop.is_set():
                    raise
                entry.update(error=str(exc), last_attempt=attempted)
            else:
                fallback_reason = value.pop('fallback_reason', None)
                if value['coverage'] != 'cached':
                    entry.pop('source_fetched_at', None)
                    entry['last_success'] = time.time()
                entry.update(value, last_attempt=attempted, error=fallback_reason, version=version)
            self._commit(cli, entry, stop)
            with self._version_locks[cli]:
                self._checked[cli] = (self._clock(), version)
            return entry

    def refresh(self, cli: str) -> CatalogEntry:
        return self._refresh(cli)

    def _all(self, stop=None):
        if not self.clis:
            return []
        with ThreadPoolExecutor(max_workers=len(self.clis), thread_name_prefix='cli-models') as pool:
            pending = [pool.submit(self._refresh, cli, stop) for cli in self.clis]
            return [f.result() for f in pending]

    def list(self, cli=None, refresh=False) -> list[CatalogEntry]:
        if cli is not None:
            self._check_cli(cli)
            entries = [self.refresh(cli) if refresh else self._entry(cli)]
        elif refresh:
            entries = self._all()
        else:
            current = self._read()
            entries = [current.get(key, _unknown(key)) for key in self.clis]
        return [{**entry, 'account_tested': False} if entry['cli'] in ACCOUNT_UNTESTED else entry
                for entry in entries]

    async def run_periodic(self):
        """由 MCP 生命周期创建并取消；时点锚定服务启动，取消时清理本轮 CLI。"""
        next_tick = self._clock()
        stop = threading.Event()
        while True:
            next_tick += 86400
            work = asyncio.create_task(asyncio.to_thread(self._all, stop))
            try:
                await asyncio.shield(work)
            except asyncio.CancelledError:
                stop.set()
                with contextlib.suppress(Exception):
                    await work
                raise
            except Exception as exc:
                _LOG.warning('定时刷新模型目录失败（%s）', type(exc).__name__)
            await self._sleep(max(0, next_tick - self._clock()))

    def _check_version(self, cli):
        with self._version_locks[cli]:
            current = self._checked.get(cli)
            if current and self._clock() - current[0] < 3600:
                return current[1], False
            version = self._version(cli)
            self._checked[cli] = (self._clock(), version)
            return version, True

    @staticmethod
    def _match(entry, model_id, effort, *, require_variant=True):
        if model_id is None:
            return None
        if entry['cli'] == 'antigravity' and effort:
            variants = {level: m for m in entry['models'] for level in (m['efforts'] or [])
                        if m['id'] == f'{model_id}-{level}'}
            if variants:
                if effort not in variants:
                    if not require_variant:
                        return None
                    choices = '、'.join(variants)
                    raise CatalogError(f'模型 {model_id} 没有推理强度 {effort} 的变体，可选：{choices}')
                return variants[effort]
        for field in ('id', 'resolved_model'):
            match = next((m for m in entry['models'] if model_id == m.get(field)), None)
            if match:
                return match
        if entry['cli'] == 'doubao':
            matches = [m for m in entry['models'] if m['display_name'] == model_id]
            if len(matches) > 1:
                choices = '、'.join(m['id'] for m in matches)
                raise CatalogError(f'豆包目录有多个模型名为 {model_id}，请指定模型 ID：{choices}')
            if matches:
                return matches[0]
        return None

    def prepare(self, request):
        cli, model_id, effort = request.cli, request.model, request.effort
        self._check_cli(cli)
        try:
            # 豆包公开的显示名可含全角标点，仅在精确匹配后使用其安全 ID。
            if model_id is not None and cli != 'doubao':
                model_name(model_id)
            if effort is not None:
                effort_name(effort)
        except AdapterError as exc:
            raise CatalogError(str(exc)) from exc
        notes = []
        if cli in ACCOUNT_UNTESTED:
            notes.append(f'{ACCOUNT_UNTESTED[cli]} 适配尚未经真实账号测试')
        if request.mode in ('write', 'full') and cli in ('kimi', 'kiro'):
            notes.append(f'模型目录来自只读配置，{request.mode} 档由自己的原生配置校验模型和推理强度')
            return request, notes
        entry = self._entry(cli)
        version, checked = self._check_version(cli)
        version_changed = version is not None and version != entry['version']
        retry_due = time.time() - (entry['last_attempt'] or 0) >= _FAILED_REFRESH_RETRY_SEC
        retry_version = version_changed and (checked or retry_due)
        if (not entry['error'] or retry_due) and (
            retry_version or (model_id is not None and self._match(entry, model_id, effort, require_variant=False) is None)
        ):
            entry = self._refresh(cli, observed_version=version, before=entry)
        stale = bool(entry['error']) or entry['version'] != version or entry['coverage'] == 'cached'
        if entry['error']:
            retained = entry['last_success'] is not None and entry['coverage'] != 'cached'
            notes.append(('沿用上次成功目录，' if retained else '') + '最近刷新失败：' + entry['error'])
        if entry['coverage'] == 'cached':
            notes.append('仅有本机缓存，当前模型和推理权限交由 CLI 判断')
        elif entry['version'] != version:
            notes.append('目录版本与当前 CLI 不一致，当前模型和推理权限交由 CLI 判断')
        selected = self._match(entry, entry['default_model'] if model_id is None else model_id, effort,
                               require_variant=not stale)
        if cli == 'doubao' and model_id is not None:
            try:
                safe_id = model_name(selected['id'] if selected else model_id)
            except AdapterError as exc:
                raise CatalogError(str(exc)) from exc
            if safe_id != model_id:
                request = replace(request, model=safe_id)
                notes.append(f'豆包模型 {model_id} 对应目录 ID {safe_id}')
        if entry['coverage'] == 'unknown':
            notes.append('目录未知，模型和推理强度交由 CLI 判断')
            return request, notes
        if model_id and selected is None:
            if entry['coverage'] == 'account' and not stale:
                choices = '、'.join(m['id'] for m in entry['models'])
                raise CatalogError('；'.join([*notes, f'{cli} 目录没有模型 {model_id}，可用模型：{choices}']))
            notes.append(f'目录里没有模型 {model_id}，由 {cli} 判断')
        if effort:
            allowed = selected['efforts'] if selected else None
            if allowed is None:
                allowed = entry['efforts']
            if allowed is not None and effort not in allowed:
                if not stale and not (cli == 'codex' and entry['coverage'] == 'candidates'):
                    options = '、'.join(allowed) if allowed else '无可选档'
                    raise CatalogError('；'.join([*notes, f'{cli} 不支持请求的推理强度 {effort}，可选：{options}']))
                notes.append(f'目录尚未确认推理强度 {effort}，由 {cli} 判断')
            elif entry['coverage'] == 'candidates' or (cli == 'codebuddy' and (not selected or selected['efforts'] is None)):
                notes.append(f'请求的推理强度为 {effort}，模型是否采用由 {cli} 决定')
        if cli == 'antigravity' and model_id and selected and model_id != selected['id']:
            notes.append(f'{model_id} 请求的推理强度 {effort} 对应 CLI 变体 {selected["id"]}')
            request = replace(request, model=selected['id'])
        return request, notes

    def validate(self, request) -> list[str]:
        return self.prepare(request)[1]
