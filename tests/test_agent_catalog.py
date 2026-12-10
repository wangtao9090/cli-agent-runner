import asyncio
import errno
import json
import multiprocessing
import os
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from helpers import make_fake_cli, read_calls, set_behavior
from agent_types import Request
from agent_catalog import Catalog, CatalogError
from agent_probes import (
    CLIS, ProbeError, parse_acp, parse_agy, parse_claude, parse_codex, parse_copilot, parse_doubao,
    parse_grok_models, parse_opencode_models, parse_session_models, probe_catalog,
)


def request(cli, model=None, effort=None):
    return Request(cli, '测试', Path.cwd(), 'read', model=model, effort=effort)


def sample(model='alpha'):
    return parse_doubao({'result': {'models': [{'id': model, 'name': '公开模型', 'efforts': ['swift', 'deep'], 'is_default': True, 'default_effort': 'swift'}]}})


class ParserTests(unittest.TestCase):
    def test_experimental_catalogs_keep_public_models_and_preserve_coverage(self):
        open_code = parse_opencode_models("Reading catalog\nprovider/alpha\nprovider/alpha\nprovider/beta")
        self.assertEqual(open_code["coverage"], "candidates")
        self.assertEqual([model["id"] for model in open_code["models"]], ["provider/alpha", "provider/beta"])
        grok = parse_grok_models(
            "You are logged in with private@example.com.\nDefault model: default-model\n"
            "Available models:\n  * default-model (default)\n  - other-model\n"
        )
        self.assertEqual(grok["coverage"], "candidates")
        self.assertEqual(grok["default_model"], "default-model")
        self.assertNotIn("private@example", json.dumps(grok))
        acp = parse_session_models({
            "configOptions": [
                {"id": "model", "currentValue": "one", "options": [
                    {"group": "provider", "options": [{"value": "one", "name": "One"}]},
                    {"value": "two", "name": "Two"},
                ]},
            ],
            "account": "private@example.com",
        }, "fixture session")
        self.assertEqual(acp["coverage"], "session")
        self.assertEqual(acp["default_model"], "one")
        self.assertEqual([model["id"] for model in acp["models"]], ["one", "two"])
        native = parse_session_models({"models": {"currentModelId": "solo", "availableModels": [
            {"modelId": "solo", "name": "Solo"}],
        }}, "native session")
        self.assertEqual(native["default_model"], "solo")
        self.assertNotIn("private@example", json.dumps(acp))
        with self.assertRaises(ProbeError):
            parse_grok_models("Please log in.")

    def test_codebuddy_acp_efforts_are_model_specific(self):
        data = {'account': 'secret@example.com', 'configOptions': [{'id': 'model', 'currentValue': 'blue', 'options': [
            {'value': 'blue', 'name': '蓝', '_meta': {'effortOptions': [{'value': 'swift'}, {'value': 'enabled'}]}},
            {'value': 'red', '_meta': {'effortOptions': [{'value': 'deep'}]}}, {'value': 'black'},
            {'value': 'white', '_meta': {'effortOptions': []}},
        ]}]}
        snapshot = parse_acp(data, ['swift', 'deep'])
        self.assertEqual([m['efforts'] for m in snapshot['models']], [['swift'], ['deep'], None, []])
        self.assertEqual(snapshot['default_model'], 'blue')
        self.assertNotIn('secret', json.dumps(snapshot))
        self.assertNotIn('enabled', json.dumps(snapshot))

    def test_parsers_only_copy_public_fields(self):
        codex = parse_codex({'models': [{'slug': 'blue', 'display_name': 'Blue', 'supported_reasoning_levels': [{'effort': 'swift'}], 'default_reasoning_level': 'swift', 'instructions': 'secret'}]})
        self.assertEqual(codex['models'][0]['efforts'], ['swift'])
        self.assertEqual(codex['coverage'], 'candidates')
        claude = parse_claude({'models': [{'value': 'default', 'resolvedModel': 'blue', 'displayName': 'Blue', 'supportedEffortLevels': ['deep']}, {'value': 'plain'}], 'identity': 'secret'})
        self.assertEqual(claude['default_model'], 'blue')
        self.assertEqual(claude['models'][1]['efforts'], [])
        self.assertNotIn('secret', json.dumps([codex, claude]))
        doubao = sample()
        self.assertEqual((doubao['default_model'], doubao['default_effort']), ('alpha', 'swift'))
        copilot = parse_copilot('  `model`: Allowed\n    - "blue"\n  `voiceModel`: Voice\n    - "other"', ' --reasoning-effort <level>\n    [possible values: swift, deep]\n --another <level>')
        self.assertEqual([m['id'] for m in copilot['models']], ['blue'])
        self.assertEqual(copilot['efforts'], ['swift', 'deep'])
        agy = parse_agy('Fetching...\nalpha-deep\tAlpha (Deep)\nplain\tPlain', ' --effort  Select (swift|deep)')
        self.assertEqual(agy['models'][0]['efforts'], ['deep'])


class RefreshTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.clock = 1000
        self.calls = []
        self.ver = '1.0'
        self.versions = 0
        self.offline = False
        def probe(cli, **kwargs):
            self.calls.append(cli)
            if self.offline:
                raise ProbeError('离线')
            return sample()
        def version(cli, **kwargs):
            self.versions += 1
            return self.ver
        self.catalog = Catalog(self.root, probe=probe, version=version, monotonic=lambda: self.clock)

    def test_catalog_uses_shared_expanded_data_root(self):
        with patch.dict(os.environ, {'HOME': str(self.root), 'CLI_AGENT_RUNNER_DATA_DIR': '~/new',
                                     'AI_CREW_DATA_DIR': '~/old'}):
            cat = Catalog(probe=lambda *a, **k: sample(), version=lambda *a, **k: '1')
            cat.refresh('doubao')
            self.assertEqual(cat.path, self.root.resolve() / 'new' / 'catalog.json')
            self.assertTrue(cat.path.is_file())
            self.assertFalse((self.root / 'old').exists())

    def test_manual_scope_version_cache_and_unknown_model(self):
        self.assertEqual(len(self.catalog.list()), len(CLIS))
        self.catalog.list('doubao', refresh=True)
        self.catalog.list('doubao', refresh=True)
        self.assertEqual(self.calls, ['doubao'] * 2)
        self.catalog.validate(request('doubao', 'alpha'))
        n = self.versions
        self.catalog.validate(request('doubao', 'alpha'))
        self.assertEqual(self.versions, n)
        self.ver = '2.0'
        self.clock += 3601
        self.catalog.validate(request('doubao', 'alpha'))
        self.assertEqual(len(self.calls), 3)
        with self.assertRaisesRegex(CatalogError, 'alpha'):
            self.catalog.validate(request('doubao', 'missing'))
        self.assertEqual(len(self.calls), 4)
        self.catalog.list(refresh=True)
        self.assertCountEqual(self.calls[-len(CLIS):], CLIS)

    def test_write_and_full_profiles_defer_model_availability_to_their_own_cli_session(self):
        for cli in ('kimi', 'kiro'):
            self.catalog.refresh(cli)
            with self.assertRaises(CatalogError):
                self.catalog.validate(request(cli, 'alpha', 'other-effort'))
            for mode in ('write', 'full'):
                with self.subTest(cli=cli, mode=mode):
                    probes = len(self.calls)
                    job = Request(cli, 'Test editing.', self.root, mode, model='edit-model', effort='other-effort')
                    resolved, notices = self.catalog.prepare(job)
                    self.assertEqual(resolved, job)
                    self.assertTrue(any(f'{mode} 档由自己的原生配置校验' in note for note in notices))
                    self.assertEqual(len(self.calls), probes)
                    with self.assertRaises(CatalogError):
                        self.catalog.prepare(Request(cli, 'Test editing.', self.root, mode, model='--flag'))

    def test_failure_preserves_cache_and_never_accepts_unsafe_value(self):
        self.catalog.refresh('doubao')
        self.offline = True
        entry = self.catalog.refresh('doubao')
        self.assertEqual(entry['models'][0]['id'], 'alpha')
        self.assertIn('离线', entry['error'])
        notes = self.catalog.validate(request('doubao', 'absent', 'unconfirmed'))
        self.assertIn('离线', ' '.join(notes))
        self.assertIn('由 doubao 判断', ' '.join(notes))
        self.assertTrue(self.catalog.validate(request('claude', 'unknown', 'new')))
        with self.assertRaises(CatalogError):
            self.catalog.validate(request('claude', '--flag'))
        (self.root / 'catalog.json').write_text('broken')
        self.assertEqual(self.catalog.list('doubao')[0]['coverage'], 'unknown')

    def test_unusable_cache_timestamp_is_discarded(self):
        saved = self.catalog.refresh('codex')
        saved['last_attempt'] = 10 ** 400
        self.catalog.path.write_text(json.dumps({'codex': saved}))
        self.assertEqual(self.catalog.list('codex')[0]['coverage'], 'unknown')
        self.assertEqual(self.catalog.prepare(request('codex', 'alpha'))[0].model, 'alpha')

    def test_version_change_failure_does_not_reject_new_effort_and_retries(self):
        req = request('codex', 'alpha', 'new-level')
        with patch('agent_catalog.time.time', return_value=4000) as wall:
            self.catalog.refresh('codex')
            with self.assertRaisesRegex(CatalogError, '不支持请求的推理强度'):
                self.catalog.prepare(req)
            wall.return_value = 8000
            self.ver = '2.0'
            self.clock += 3601
            self.offline = True
            for _ in range(2):
                prepared, notes = self.catalog.prepare(req)
                self.assertEqual(prepared, req)
                self.assertIn('离线', ' '.join(notes))
            self.assertEqual(self.calls, ['codex', 'codex'])
            self.assertEqual(self.catalog.list('codex')[0]['version'], '1.0')
            wall.return_value = 8061
            self.offline = False
            def new_catalog(cli, **kwargs):
                self.calls.append(cli)
                fresh = sample()
                fresh['models'][0]['efforts'] = ['new-level']
                return fresh
            self.catalog._probe = new_catalog
            self.assertEqual(self.catalog.prepare(req), (req, []))
            self.assertEqual(self.catalog.list('codex')[0]['version'], '2.0')
            with self.assertRaisesRegex(CatalogError, '不支持请求的推理强度'):
                self.catalog.prepare(request('codex', 'alpha', 'swift'))

    def test_automatic_misses_observe_failure_backoff(self):
        def probe(cli, **kwargs):
            self.calls.append(cli)
            if self.offline:
                raise ProbeError('离线')
            if cli == 'antigravity':
                return parse_agy('alpha-low\tAlpha Low', ' --effort choices (low|high)')
            return sample()

        cat = Catalog(self.root, probe=probe, version=lambda *a, **k: '1')
        cases = (request('codex', 'new-model'), request('antigravity', 'alpha', 'high'))
        with patch('agent_catalog.time.time', return_value=4000) as wall:
            for req in cases:
                cat.refresh(req.cli)
            self.offline = True
            wall.return_value = 4001
            for req in cases:
                for _ in range(2):
                    prepared, notices = cat.prepare(req)
                    self.assertEqual(prepared, req)
                    self.assertIn('离线', ' '.join(notices))
            self.assertCountEqual(self.calls, ['codex', 'antigravity'] * 2)
            wall.return_value = 4062
            for req in cases:
                cat.prepare(req)
            self.assertCountEqual(self.calls, ['codex', 'antigravity'] * 3)
            # 手动调用始终可以刷新。
            wall.return_value = 4063
            self.assertIn('离线', cat.list('codex', refresh=True)[0]['error'])
            self.assertEqual(self.calls.count('codex'), 4)

    def test_saved_legacy_codex_file_catalog_is_advisory(self):
        catalog = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: sample())
        old = catalog.refresh('codex')
        old['source'] = 'Codex models_cache.json'
        catalog.path.write_text(json.dumps({'codex': old}))
        loaded = catalog.list('codex')[0]
        self.assertEqual(loaded['coverage'], 'cached')
        self.assertIsNone(loaded['last_success'])
        self.assertIsNone(loaded['source_fetched_at'])
        self.assertEqual(loaded['last_attempt'], old['last_attempt'])
        self.assertEqual(loaded['models'], old['models'])
        req = request('codex', 'alpha', 'new-level')
        prepared, notes = catalog.prepare(req)
        self.assertEqual(prepared, req)
        self.assertIn('仅有本机缓存', ' '.join(notes))

    def test_saved_legacy_codex_debug_models_are_candidates(self):
        catalog = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: parse_codex({
            'models': [{'slug': 'alpha', 'supported_reasoning_levels': [{'effort': 'old-level'}]}],
        }))
        old = catalog.refresh('codex')
        old['coverage'] = 'account'
        catalog.path.write_text(json.dumps({'codex': old}))
        loaded = catalog.list('codex')[0]
        self.assertEqual(loaded['coverage'], 'candidates')
        self.assertEqual(loaded['last_success'], old['last_success'])
        for req in (request('codex', 'alpha', 'new-level'), request('codex', 'unlisted-model', 'new-level')):
            prepared, notes = catalog.prepare(req)
            self.assertEqual(prepared, req)
            self.assertIn('由 codex 判断', ' '.join(notes))

    def test_doubao_accepts_exact_names_prefers_ids_and_reports_ambiguity(self):
        rows = [{'id': mid, 'name': name, 'efforts': ['swift']} for mid, name in (
            ('blue', '甲（预览）'), ('red', '同名'), ('black', '同名'), ('white', 'blue'))]
        cat = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: parse_doubao({'models': rows}))
        cat.refresh('doubao')
        resolved, notes = cat.prepare(request('doubao', '甲（预览）', 'swift'))
        self.assertEqual(resolved.model, 'blue')
        self.assertIn('甲（预览）', ''.join(notes))
        for bad in ('不存在（预览）', '--flag', ''):
            with self.assertRaisesRegex(CatalogError, '格式'):
                cat.prepare(request('doubao', bad))

        self.assertEqual(cat.validate(request('doubao', 'blue', 'swift')), [])
        with self.assertRaisesRegex(CatalogError, 'red、black'):
            cat.validate(request('doubao', '同名', 'swift'))

    def test_agy_family_variants_take_precedence_over_unsuffixed_model(self):
        native = parse_agy('alpha\tAlpha\nalpha-deep\tAlpha Deep\nbeta-swift\tBeta Swift',
                           ' --effort choices (deep|swift)')
        cat = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: native)
        cat.refresh('antigravity')
        self.assertEqual(cat.prepare(request('antigravity', 'alpha', 'deep'))[0].model, 'alpha-deep')
        self.assertEqual(cat.prepare(request('antigravity', 'alpha'))[0].model, 'alpha')
        with self.assertRaisesRegex(CatalogError, '可选：deep'):
            cat.prepare(request('antigravity', 'alpha', 'swift'))

    def test_agy_refreshes_before_rejecting_a_missing_variant(self):
        snapshots = iter([
            parse_agy('alpha-low\tAlpha Low', ' --effort choices (low|high)'),
            parse_agy('alpha-low\tAlpha Low\nalpha-high\tAlpha High', ' --effort choices (low|high)'),
        ])
        cat = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: next(snapshots))
        cat.refresh('antigravity')
        resolved, notes = cat.prepare(request('antigravity', 'alpha', 'high'))
        self.assertEqual(resolved.model, 'alpha-high')
        self.assertIn('alpha-high', ''.join(notes))

    def test_candidate_outside_catalog_and_unconfirmed_efforts(self):
        cat = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: parse_claude(
            {'models': [{'value': 'example'}]}, candidate=True, efforts=['deep']))
        cat.refresh('codebuddy')
        notes = cat.validate(request('codebuddy', '厂商/custom:model', 'deep'))
        self.assertIn('目录里没有', ''.join(notes))
        self.assertIn('请求的推理强度', ''.join(notes))
        with self.assertRaisesRegex(CatalogError, 'deep'):
            cat.validate(request('codebuddy', 'example', 'swift'))

    def test_concurrent_refresh_coalesces(self):
        started = threading.Event()
        release = threading.Event()
        calls = []
        def probe(cli, **kwargs):
            calls.append(cli)
            started.set()
            release.wait(5)
            return sample()
        cats = [Catalog(self.root, probe=probe, version=lambda *a, **k: '1') for _ in range(2)]
        with ThreadPoolExecutor(2) as pool:
            one = pool.submit(cats[0].refresh, 'codex')
            self.assertTrue(started.wait(2))
            two = pool.submit(cats[1].refresh, 'codex')
            time.sleep(0.05)
            self.assertEqual(cats[0].list('codex')[0]['coverage'], 'unknown')
            release.set()
            self.assertEqual(one.result(), two.result())
        self.assertEqual(calls, ['codex'])


class ProbeCommandTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def fake(self, name):
        fake = make_fake_cli(self.root / name, name)
        env = patch.dict(os.environ, {name.upper() + '_BIN': str(fake)})
        env.start()
        self.addCleanup(env.stop)
        return fake

    def test_codex_native_cache_fallback_and_secret_free_failures(self):
        fake = self.fake('codex')
        (self.root / 'models_cache.json').write_text(json.dumps({
            'account_id': 'PRIVATE', 'fetched_at': '2001-01-01T00:00:00Z',
            'models': [{'slug': 'alpha', 'base_instructions': 'PRIVATE'}],
        }))
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root)}):
            set_behavior(fake, exit_code=2, stderr='unrecognized subcommand models')
            cat = Catalog(self.root / 'runner-state')
            entry = cat.refresh('codex')
            self.assertIn('models_cache', entry['source'])
            self.assertEqual(entry['coverage'], 'cached')
            self.assertEqual(entry['source_fetched_at'], 978307200)
            self.assertIsNone(entry['last_success'])
            self.assertIn('不支持', entry['error'])
            self.assertNotIn('fallback_reason', entry)
            self.assertNotIn('PRIVATE', json.dumps(entry))
            with patch.dict(os.environ, {'CODEX_BIN': str(self.root / 'missing')}):
                missing = cat.refresh('codex')
            self.assertEqual(missing['coverage'], 'cached')
            self.assertEqual(missing['source_fetched_at'], entry['source_fetched_at'])
            self.assertIsNone(missing['last_success'])
            self.assertIn('找不到', missing['error'])
            self.assertGreater(missing['last_attempt'], entry['last_attempt'])
            set_behavior(fake, routes=[
                {'prefix': ['--version'], 'stdout': 'codex-cli 1.2.3'},
                {'prefix': ['debug', 'models'], 'stdout': json.dumps({'models': [{'slug': 'current'}]})},
            ])
            found = cat.refresh('codex')
            self.assertEqual(found['coverage'], 'candidates')
            self.assertEqual(found['version'], '1.2.3')
            self.assertNotIn('source_fetched_at', found)
            self.assertIsNotNone(found['last_success'])
            set_behavior(fake, routes=[
                {'prefix': ['--version'], 'stdout': 'codex-cli 2.0.0'},
                {'prefix': ['debug', 'models'], 'exit_code': 2, 'stderr': 'unrecognized subcommand models'},
            ])
            retained = cat.refresh('codex')
            for key in ('models', 'source', 'version', 'last_success', 'coverage'):
                self.assertEqual(retained[key], found[key], key)
            self.assertIn('不支持', retained['error'])
            set_behavior(fake, exit_code=1, stderr='OAuth failed, local token PRIVATE')
            with self.assertRaisesRegex(ProbeError, '登录') as err:
                probe_catalog('codex')
            self.assertNotIn('PRIVATE', str(err.exception))

    def test_time_limit_and_network_errors_leave_success_intact(self):
        fake = self.fake('doubao')
        cat = Catalog(self.root, version=lambda *a, **k: '1', probe=lambda *a, **k: probe_catalog(*a, **k, timeout=1.5))
        set_behavior(fake, stdout=json.dumps({'result': {'models': [{'id': 'alpha'}]}}))
        old = cat.refresh('doubao')
        self.assertEqual(read_calls(fake)[0]['argv'][1:], ['model', 'list', '--json'])
        for behavior, summary in [({'sleep': 10}, '超时'), ({'exit_code': 1, 'stderr': 'offline PRIVATE'}, '网络')]:
            set_behavior(fake, **behavior)
            new = cat.refresh('doubao')
            self.assertEqual((new['models'], new['last_success']), (old['models'], old['last_success']))
            self.assertIn(summary, new['error'])
            self.assertNotIn('PRIVATE', (self.root / 'catalog.json').read_text())

    def test_acp_and_stream_initialize_handshakes(self):
        # 脱敏 ACP 样本保留 configOptions/option/_meta 的嵌套；业务数据只用假模型。
        fake = self.fake('codebuddy')
        fake.write_text(f'#!{sys.executable}\n' + r'''
import json, os, sys
from pathlib import Path
here = Path(__file__).parent
with (here / 'log').open('a') as log:
    print(json.dumps({'args':sys.argv[1:], 'cwd':os.getcwd(), 'env': sorted(os.environ), 'updater':os.getenv('DISABLE_AUTOUPDATER')}), file=log)
if '--help' in sys.argv:
    print(' --effort <level> Reasoning (swift, deep)')
    sys.exit(0)
for line in sys.stdin:
    req = json.loads(line)
    with (here / 'log').open('a') as log:
        print(json.dumps(req), file=log)
    if '--acp' in sys.argv:
        if (here / 'broken').exists():
            print(json.dumps({'id':req['id'],'error':{'message':'PRIVATE'}}), flush=True)
        else:
            data = {'configOptions':[{'id':'model','currentValue':'alpha', 'options':[{'value':'alpha','name':'A','_meta':{'effortOptions':[{'value':'swift'},{'value':'enabled'}]}}, {'value':'beta'}]}], 'account':'PRIVATE'}
            print(json.dumps({'id':'stray','result':{'identity':'PRIVATE'}}), flush=True)
            print(json.dumps({'id':req['id'],'result':data if req['method']=='session/new' else {}}), flush=True)
    else:
        print(json.dumps({'type':'control_response', 'response':{'subtype':'success','request_id':req['request_id'], 'response':{'models':[{'value':'fallback','supportedEffortLevels':['deep']}], 'account':'PRIVATE'}}}), flush=True)
''')
        cat = Catalog(self.root, version=lambda *a, **k: '1')
        with patch.dict(os.environ, {'UNRELATED_SECRET':'PRIVATE'}):
            entry = cat.refresh('codebuddy')
        log = [json.loads(line) for line in (fake.parent / 'log').read_text().splitlines()]
        self.assertEqual([v['method'] for v in log if 'method' in v], ['initialize', 'session/new'])
        args = next(v for v in log if '--acp' in v.get('args', []))
        self.assertNotIn('UNRELATED_SECRET', args['env'])
        self.assertEqual(args['updater'], '1')
        self.assertFalse(Path(args['cwd']).exists())
        self.assertIn('--no-session-persistence', args['args'])
        self.assertIn('--strict-mcp-config', args['args'])
        self.assertEqual(args['args'][args['args'].index('--tools') + 1], '')
        self.assertTrue(all(v['params']['protocolVersion'] == 1 for v in log if v.get('method') == 'initialize'))
        self.assertTrue(all(v['params']['mcpServers'] == [] for v in log if v.get('method') == 'session/new'))
        self.assertEqual([m['efforts'] for m in entry['models']], [['swift'], None])
        self.assertNotIn('PRIVATE', (self.root / 'catalog.json').read_text())
        (fake.parent / 'broken').touch()
        stale = cat.refresh('codebuddy')
        self.assertEqual(stale['coverage'], 'session')
        self.assertTrue(stale['error'])
        self.assertNotIn('stream-json', (fake.parent / 'log').read_text())
        fallback = Catalog(self.root / 'fresh', version=lambda *a, **k:'1').refresh('codebuddy')
        self.assertEqual(fallback['coverage'], 'candidates')
        self.assertIsNone(fallback['models'][0]['efforts'])
        self.assertEqual(fallback['efforts'], ['swift', 'deep'])
        self.assertNotIn('session/prompt', (fake.parent / 'log').read_text())
        with patch.dict(os.environ, {'CLAUDE_BIN': str(fake)}):
            result = probe_catalog('claude')
            self.assertEqual(result['models'][0]['efforts'], ['deep'])
        last = json.loads((fake.parent / 'log').read_text().splitlines()[-1])
        self.assertEqual(last['request'], {'subtype':'initialize'})

    def test_real_commands_for_static_help_and_agy_variants(self):
        from agent_types import Request
        for cli, name, listing, help_text, expected in [
            ('copilot', 'copilot', '  `model`: Choices\n    - "alpha"', ' --reasoning-effort <level>\n   [possible values: swift, deep]', ['help','config']),
            ('antigravity', 'agy', 'alpha-deep\tAlpha Deep\nalpha-swift\tAlpha Swift', ' --effort  choices (swift|deep)', ['models']),
        ]:
            with self.subTest(cli=cli):
                fake = self.fake(name)
                set_behavior(fake, sequence=[{'stdout':listing}, {'stderr':help_text}])
                cat = Catalog(self.root, version=lambda *a, **k: '1')
                entry = cat.refresh(cli)
                self.assertIsNone(entry['error'])
                self.assertEqual([line['argv'][1:] for line in read_calls(fake)], [expected, ['--help']])
                if cli == 'copilot':
                    notes = cat.validate(request(cli, 'alpha', 'deep'))
                    self.assertIn('请求', ''.join(notes))
                else:
                    req = Request(cli, 'p', self.root, 'read', 'alpha', 'deep')
                    normalized, notes = cat.prepare(req)
                    self.assertEqual((normalized.model, normalized.effort), ('alpha-deep', 'deep'))
                    self.assertIn('alpha-deep', ''.join(notes))
                    with self.assertRaisesRegex(CatalogError, 'swift'):
                        cat.validate(request(cli, 'alpha-swift', 'deep'))


def _process_refresh(directory, cli, ready, go, started):
    ready.put(cli)
    go.wait(5)
    def probe(provider, **kwargs):
        started.put(provider)
        time.sleep(0.4)
        return sample()
    Catalog(directory, version=lambda *a, **k: '1', probe=probe).refresh(cli)


class SharingTests(unittest.TestCase):
    def test_cross_process_merge_and_inflight(self):
        ctx = multiprocessing.get_context('spawn')
        with tempfile.TemporaryDirectory() as directory:
            ready, started, go = ctx.Queue(), ctx.Queue(), ctx.Event()
            processes = [ctx.Process(target=_process_refresh, args=(directory, cli, ready, go, started)) for cli in ('claude', 'codex', 'codex')]
            for proc in processes:
                proc.start()
            for proc in processes:
                ready.get(timeout=8)
            go.set()
            for proc in processes:
                proc.join(8)
                self.assertEqual(proc.exitcode, 0)
            self.assertCountEqual([started.get(timeout=2), started.get(timeout=2)], ['claude', 'codex'])
            self.assertTrue(started.empty())
            self.assertEqual(set(json.loads((Path(directory) / 'catalog.json').read_bytes())), {'codex', 'claude'})

    def test_hosts_with_different_enabled_providers_keep_each_others_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            kwargs = {'version': lambda *a, **k: '1', 'probe': lambda cli, **k: sample(cli)}
            codex = Catalog(directory, enabled_clis=('codex',), **kwargs)
            claude = Catalog(directory, enabled_clis=('claude',), **kwargs)
            codex.refresh('codex')
            claude.refresh('claude')
            self.assertEqual(set(json.loads(codex.path.read_bytes())), {'codex', 'claude'})
            self.assertEqual([e['models'][0]['id'] for e in codex.list()], ['codex'])
            self.assertEqual([e['models'][0]['id'] for e in claude.list()], ['claude'])
            with self.assertRaises(CatalogError):
                codex.list('claude')


class TimerTests(unittest.IsolatedAsyncioTestCase):
    async def test_start_and_monotonic_24_48_hours_even_after_manual_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            for seed in ('missing', 'current', 'expired'):
                with self.subTest(seed=seed):
                    root = Path(directory) / seed
                    clock = [100.0]
                    calls = []
                    rounds = asyncio.Queue()
                    resume = asyncio.Queue()
                    def probe(cli, **kw):
                        calls.append((clock[0], cli))
                        return sample()
                    async def sleep(delay):
                        await rounds.put(delay)
                        await resume.get()
                    cat = Catalog(root, monotonic=lambda: clock[0], sleep=sleep, probe=probe, version=lambda *a, **k:'1')
                    if seed != 'missing':
                        with patch('agent_catalog.time.time', return_value=time.time() - (100000 if seed == 'expired' else 0)):
                            cat.list(refresh=True)
                    calls.clear()
                    task = asyncio.create_task(cat.run_periodic())
                    try:
                        for i in range(3):
                            self.assertEqual(await asyncio.wait_for(rounds.get(), 5), 86400)
                            self.assertCountEqual([c for t,c in calls if t == 100 + i * 86400], CLIS)
                            if i == 0:
                                clock[0] += 12 * 3600
                                cat.list('claude', refresh=True)
                            clock[0] = 100 + (i + 1) * 86400
                            if i < 2:
                                resume.put_nowait(True)
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task

    async def test_disk_full_keeps_previous_entry_and_next_scheduled_refresh(self):
        with tempfile.TemporaryDirectory() as directory:
            moment = [100]
            model_id = ['old']
            sleeps = asyncio.Queue()
            wake = asyncio.Event()
            async def sleep(delay):
                await sleeps.put(delay)
                await wake.wait()
                wake.clear()
            cat = Catalog(directory, version=lambda *a, **k: '1', probe=lambda *a, **k: sample(model_id[0]),
                          sleep=sleep, monotonic=lambda: moment[0])
            old = cat.refresh('codex')
            model_id[0] = 'new'
            replace_file = os.replace
            def fail_codex(src, dst):
                content = json.loads(Path(src).read_bytes())
                if content.get('codex', {}).get('models', [{}])[0].get('id') == 'new':
                    raise OSError(errno.ENOSPC, 'disk full')
                return replace_file(src, dst)
            with self.assertLogs('agent_catalog', level='WARNING') as log:
                with patch('agent_catalog.os.replace', side_effect=fail_codex):
                    failed = cat.refresh('codex')
                    self.assertEqual(failed['models'], old['models'])
                    self.assertIn('ENOSPC', failed['error'])
                    task = asyncio.create_task(cat.run_periodic())
                    try:
                        self.assertEqual(await asyncio.wait_for(sleeps.get(), 5), 86400)
                        self.assertEqual(cat.list('codex')[0], old)
                        self.assertEqual([e['models'][0]['id'] for e in cat.list() if e['cli'] != 'codex'], ['new'] * (len(CLIS) - 1))
                        model_id[0] = 'recovered'
                        moment[0] += 86400
                        wake.set()
                        self.assertEqual(await asyncio.wait_for(sleeps.get(), 5), 86400)
                        self.assertEqual([e['models'][0]['id'] for e in cat.list()], ['recovered'] * len(CLIS))
                    finally:
                        task.cancel()
                        with self.assertRaises(asyncio.CancelledError):
                            await task
                self.assertTrue(any('ENOSPC' in message for message in log.output))

    async def test_periodic_refresh_survives_unexpected_failure_with_corrupt_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            clock = [100]
            sleeps = asyncio.Queue()
            wake = asyncio.Event()
            calls = []

            async def sleep(delay):
                await sleeps.put(delay)
                await wake.wait()
                wake.clear()

            def probe(cli, **kw):
                calls.append(cli)
                if len(calls) == 1:
                    raise RuntimeError('fixture failure')
                return sample()

            cat = Catalog(directory, enabled_clis=('codex',), version=lambda *a, **k: '1',
                          probe=probe, monotonic=lambda: clock[0], sleep=sleep)
            # Python 3.11 拒绝超过递归限制的 JSON。构造临时损坏缓存验证启动仍会探测。
            depth = sys.getrecursionlimit() + 100
            cat.path.write_text('[' * depth + ']' * depth)
            self.assertEqual(cat.list('codex')[0]['coverage'], 'unknown')
            with self.assertLogs('agent_catalog', level='WARNING') as log:
                task = asyncio.create_task(cat.run_periodic())
                try:
                    self.assertEqual(await asyncio.wait_for(sleeps.get(), 5), 86400)
                    self.assertEqual(calls, ['codex'])
                    clock[0] += 86400
                    wake.set()
                    self.assertEqual(await asyncio.wait_for(sleeps.get(), 5), 86400)
                    self.assertEqual(calls, ['codex', 'codex'])
                    self.assertEqual(cat.list('codex')[0]['models'][0]['id'], 'alpha')
                finally:
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
            self.assertIn('RuntimeError', ' '.join(log.output))

    async def test_shutdown_stops_pending_probes_despite_cleanup_error(self):
        with tempfile.TemporaryDirectory() as directory:
            started = threading.Event()
            stopped = threading.Event()
            def probe(cli, *, stop, **kw):
                started.set()
                if not stop.wait(5):
                    raise AssertionError('未收到关闭信号')
                stopped.set()
                raise RuntimeError('模拟探测清理失败')
            cat = Catalog(directory, probe=probe, version=lambda *a, **k:'1')
            task = asyncio.create_task(cat.run_periodic())
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            self.assertTrue(stopped.is_set())

    async def test_shutdown_stops_waiting_for_catalog_commit_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            ready = threading.Event()

            def probe(cli, **kw):
                ready.set()
                return sample()

            cat = Catalog(directory, enabled_clis=('codex',), version=lambda *a, **k: '1', probe=probe)
            with cat._lock('catalog'):
                task = asyncio.create_task(cat.run_periodic())
                self.assertTrue(await asyncio.to_thread(ready.wait, 3))
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 2)
