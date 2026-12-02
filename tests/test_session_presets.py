"""Preset authorization, containment wiring and MCP inventory with fakes only."""
import hashlib
import inspect
import json
import threading
from unittest import TestCase
from unittest.mock import Mock, patch

from opendevengine.execution import presets, runner
from opendevengine.execution.adapter_process import ProcessOutcome
from opendevengine.execution.broker import TOOL_NAMES
from opendevengine.execution.claude import AdapterError, ClaudeAdapter, TRUSTED_TOOLS
from opendevengine.execution.mcp_server import BrokerClient, _Session, validate_endpoint
from opendevengine.platform import migrations
from opendevengine.platform.db import Store
from opendevengine.platform.worker import Worker
from opendevengine.sessions import SessionError
from opendevengine.sessions.broker import SessionBroker
from opendevengine.sessions import presets as session_presets
from opendevengine.sessions.workspace import Workspace, canonical, sha256
from test_sessions_fixture import FakeRunner, SessionCase

NAME = presets.TOOL_NAME
PATH = '/context/gh-2/shared/money.py'


def selector():
    catalog = presets.catalog()
    return {'catalog_id': catalog['id'], 'revision': catalog['revision'],
            'catalog_digest': catalog['catalog_digest'], 'repository_id': 'gh:2', 'subtree': 'shared'}


class PresetContractTests(TestCase):
    def test_catalog_digest_pins_implementation_and_descriptor(self):
        catalog = presets.catalog()
        implementation = '\n'.join([
            inspect.getsource(presets.valid_query), inspect.getsource(presets.canonical_path),
            runner._PRESET_SEARCH_SCRIPT, inspect.getsource(runner.DockerRunner.search_readonly_context),
            inspect.getsource(session_presets.candidates), inspect.getsource(session_presets.execute),
        ])
        self.assertEqual(catalog['tools'][0]['implementation_digest'],
                         hashlib.sha256(implementation.encode()).hexdigest())
        self.assertEqual(catalog.pop('catalog_digest'), presets.digest(catalog))

    @staticmethod
    def workspace(files, *, omitted=(), omitted_dirs=(), exclusions=()):
        return Workspace('a' * 40, files, {'base_sha': 'a' * 40, 'omitted': list(omitted),
            'omitted_dirs': list(omitted_dirs), 'exclusions': list(exclusions),
            'files': {path: {'mode': '100644'} for path in files}})

    def test_candidates_intersect_scope_omit_private_paths_and_bound_scan(self):
        grant = {**selector(), 'base_sha': 'a' * 40}
        files = {'shared/a': b'x', 'shared/omit': b'x', 'shared/deep/omit': b'x',
                 'shared/skip': b'x', 'shared/.git/config': b'x', 'shared/../other': b'x',
                 'shared-other/a': b'x', 'other/a': b'x', 'shared/binary': b'\0',
                 'shared/invalid': b'\xff'}
        candidates, truncated = session_presets.candidates(grant, 'gh-2', self.workspace(
            files, omitted=['shared/omit'], omitted_dirs=['shared/deep'], exclusions=['shared/skip']))
        self.assertEqual(candidates, {'/context/gh-2/shared/a': 'shared/a'})
        self.assertFalse(truncated)
        for alias in ('gh-3', '../gh-2', '_opendevengine_skills'):
            with self.assertRaises(SessionError):
                session_presets.candidates(grant, alias, self.workspace(files))
        many = self.workspace({f'shared/{i:02d}': b'x' for i in range(65)})
        self.assertEqual(len(session_presets.candidates(grant, 'gh-2', many)[0]), 64)
        big = self.workspace({**{f'shared/{i:02d}': b'x' * 65536 for i in range(17)},
                              'shared/too-large': b'x' * 65537})
        candidates, truncated = session_presets.candidates(grant, 'gh-2', big)
        self.assertEqual(len(candidates), 16)
        self.assertTrue(truncated)

    def test_runner_only_invokes_fixed_literal_search_in_context(self):
        docker = object.__new__(runner.DockerRunner)
        docker._handle_limits = Mock(return_value={'max_output_bytes': 20000})
        docker._exec = Mock(return_value=runner.BoundedResult(
            0, PATH.encode() + b'\x002:a.*b\n', b'', False, False, False))
        records, partial = docker.search_readonly_context('handle', (PATH,), 'a.*b', 3.5)
        self.assertEqual((records, partial), ([(PATH, 2, 'a.*b')], False))
        handle, argv = docker._exec.call_args.args
        self.assertEqual(handle, 'handle')
        self.assertEqual(argv[-2:], ['a.*b', PATH])
        self.assertIn('grep -n -H -Z -I -F', argv[6])
        self.assertIn('test ! -L "$path"', argv[6])
        self.assertIn('test ! -w "$path"', argv[6])
        self.assertEqual(docker._exec.call_args.kwargs, {'timeout': 3.5, 'max_stdout': 20000})
        for paths in (('/workspace/shared/a',), ('/context/gh-2/../a',), (PATH, PATH),
                      (PATH, '/context/gh-3/shared/a'), ('/context/_opendevengine_skills/a',)):
            with self.assertRaises(runner.RunnerError):
                docker.search_readonly_context('handle', paths, 'x', 3)
        for outcome, code in [
            (runner.BoundedResult(90, b'', b'', False, False, False), 'unsafe_path'),
            (runner.BoundedResult(None, b'', b'', True, False, False), 'timeout'),
            (runner.BoundedResult(0, b'invalid\n', b'', False, False, False), 'search_failed'),
        ]:
            docker._exec.return_value = outcome
            with self.assertRaises(runner.RunnerError) as failure:
                docker.search_readonly_context('handle', (PATH,), 'x', 3)
            self.assertEqual(failure.exception.code, code)

    def test_schema_literal_validation_output_and_deadline_bounds(self):
        backend = Mock()
        backend.search_readonly_context.return_value = ([(PATH, i, 'x' * 300) for i in range(1, 22)], False)
        calls = []
        files = {PATH: 'shared/money.py'}
        broker = SessionBroker(backend, 'handle', annotate=lambda _: self.fail('JSON result must stay intact'),
            guard=lambda: None, emit=lambda kind, info: calls.append((kind, info)),
            checkpoint=lambda *args: self.fail('Read-only search must not checkpoint'),
            preset_handler=lambda args: session_presets.execute(backend, 'handle', files, False, args, 2, 'digest'))
        for args in ({}, {'query': ' '}, {'query': '\ud800'}, {'query': 'á' * 65},
                     {'query': 'x\n'}, {'query': '\u0085x'}, {'query': 'x', 'path': 'outside'},
                     {'query': 'x', 'limit': True}, {'query': 'x', 'limit': 0}, {'query': 'x', 'limit': 21}):
            result = broker.call(NAME, args)
            self.assertEqual(result['code'], 'invalid_arguments', args)
        backend.search_readonly_context.assert_not_called()
        result = broker.call(NAME, {'query': 'x'})
        payload = json.loads(result['text'])
        self.assertEqual(len(payload['hits']), 10)
        self.assertTrue(payload['truncated'])
        self.assertEqual(len(payload['hits'][0]['text'].encode()), 240)
        self.assertEqual(backend.search_readonly_context.call_args.args[-1], 2)
        self.assertNotIn('x' * 10, json.dumps(calls))

        long_path = 'shared/' + 'a' * 990
        backend.search_readonly_context.return_value = ([(PATH, i, 'x' * 240) for i in range(1, 21)], False)
        text, _ = session_presets.execute(backend, 'handle', {PATH: long_path}, False, {'query': 'x', 'limit': 20}, 30, 'digest')
        self.assertLessEqual(len(text.encode()), presets.MAX_RESULT_BYTES)
        self.assertTrue(json.loads(text)['truncated'])
        self.assertEqual(backend.search_readonly_context.call_args.args[-1], 5)
        backend.search_readonly_context.return_value = ([('/context/gh-3/a', 1, 'x')], False)
        with self.assertRaises(runner.RunnerError):
            session_presets.execute(backend, 'handle', files, False, {'query': 'x'}, 1, 'digest')
        with self.assertRaises(runner.RunnerError):
            session_presets.execute(backend, 'handle', files, False, {'query': 'x'}, 0, 'digest')
        backend.write_file.assert_not_called()
        backend.run_command.assert_not_called()

    def test_single_authenticated_mcp_endpoint_and_pre_inventory_denial(self):
        ready = False
        broker = SessionBroker(Mock(), 'handle', annotate=lambda _: None, emit=lambda *_: None,
            guard=lambda: None if ready else 'policy_denied',
            preset_handler=lambda args: ('{"hits":[],"truncated":false}', {}))
        endpoint = broker.start()
        self.addCleanup(broker.close)
        client = BrokerClient(endpoint['socket_path'], validate_endpoint(endpoint['socket_path'], endpoint['token_file']))
        self.addCleanup(client.close)
        try:
            session = _Session(client)
            def request(method, params=None):
                return session.handle({'jsonrpc':'2.0', 'id':1, 'method':method, 'params':params or {}})
            self.assertIn('error', request('tools/list'))
            request('initialize', {'protocolVersion': '2025-06-18', 'clientInfo': {'name':'fake','version':'1'}})
            tools = request('tools/list')['result']['tools']
            self.assertEqual([tool['name'] for tool in tools], [*TOOL_NAMES, NAME])
            self.assertEqual(tools[-1]['annotations'], {'readOnlyHint': True, 'openWorldHint': False})
            self.assertTrue(request('tools/call', {'name': NAME, 'arguments': {'query':'x'}})['result']['isError'])
            ready = True
            self.assertFalse(request('tools/call', {'name': NAME, 'arguments': {'query':'x'}})['result']['isError'])
            self.assertIn('error', request('tools/call', {'name': 'injected'}))
        finally:
            client.close()

    def test_revocation_between_broker_completion_and_release_discards_json(self):
        checks = iter((None, None, 'policy_denied'))
        broker = SessionBroker(Mock(), 'handle', annotate=lambda _: None, emit=lambda *_: None,
            guard=lambda: next(checks), preset_handler=lambda args: ('private output', {}))
        result = broker.call(NAME, {'query': 'x'})
        self.assertEqual(result['code'], 'policy_denied')
        self.assertNotIn('private output', result['text'])

    def test_preexisting_database_adds_empty_revocation_table(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as path:
            with patch.object(migrations, 'MIGRATIONS', migrations.MIGRATIONS[:-1]), patch.object(migrations, 'LATEST_VERSION', 17):
                old = Store.open(path)
                old.close()
            store = Store.open(path)
            try:
                with store.read() as db:
                    self.assertEqual(db.execute('SELECT count(*) FROM preset_revocations').fetchone()[0], 0)
            finally:
                store.close()


class AdapterPresetTests(TestCase):
    def run_events(self, events, expected):
        agent = object.__new__(ClaudeAdapter)
        agent.binary = '/synthetic/claude'
        ready, arguments = Mock(), []
        def run_stream(argv, *, on_line, **kwargs):
            arguments.extend(argv)
            for event in events:
                on_line(json.dumps(event).encode())
            return ProcessOutcome(0, 'exited', True, 0)
        with (patch.object(agent, '_check_policy'), patch.object(agent, '_check_auth_profile'),
              patch.object(agent, '_disabled_plugins', return_value={}),
              patch.object(agent, '_endpoint', return_value={'mcpServers': {'opendevengine': {}}}),
              patch('opendevengine.execution.claude.run_stream', side_effect=run_stream)):
            try:
                agent.run({}, 'Task', auth_mode='cli_login', emit=Mock(), on_inventory_verified=ready,
                          local_only=False, external_source_consent=True, stop_event=threading.Event(),
                          expected_tools=expected)
            except AdapterError as error:
                return error.code, ready.call_count, arguments
        return None, ready.call_count, arguments

    def test_exact_inventory_for_granted_and_empty_sessions(self):
        full = sorted(TRUSTED_TOOLS | {'mcp__opendevengine__' + NAME})
        def init(names, servers=None):
            return {'type':'system', 'subtype':'init', 'tools':names,
                    'mcp_servers':servers or [{'name':'opendevengine','status':'connected'}]}
        result = {'type':'result','subtype':'success'}
        expected = frozenset([*TOOL_NAMES, NAME])
        for invalid in (full[:-1], [*full, 'injected'], [*full[:-1], full[0]]):
            self.assertEqual(self.run_events([init(invalid)], expected)[:2], ('unexpected_tool_inventory', 0))
        self.assertEqual(self.run_events([init(full, [{'name':'other','status':'connected'}])], expected)[:2],
                         ('unexpected_tool_inventory', 0))
        self.assertEqual(self.run_events([init(full)], None)[:2], ('unexpected_tool_inventory', 0))
        self.assertEqual(self.run_events([result], expected)[:2], ('missing_initialization', 0))
        self.assertEqual(self.run_events([init(full), {'type':'assistant','message':{'content':[
            {'type':'tool_use','name':'injected'}]}}], expected)[:2], ('unexpected_tool_inventory', 1))
        for names, allow in ((full, expected), (sorted(TRUSTED_TOOLS), None)):
            error, opened, argv = self.run_events([init(names), result], allow)
            self.assertEqual((error, opened), (None, 1))
            self.assertEqual(argv[argv.index('--allowedTools') + 1], ','.join(names))


class PlanPresetTests(SessionCase):
    def setUp(self):
        super().setUp()
        queued = self.index.request_index('gh:2')
        Worker(self.jobs, {'index.run': self.index.run_index}, worker_id='preset-index').run_once()
        self.assertEqual(self.index.get_run(queued['id'])['state'], 'completed')
        snap = self.index.get_state('gh:2')['active_snapshot']
        self.read = {'repository_id':'gh:2', 'role':'read', 'snapshot_id':snap['id'],
                     'revision':snap['revision'], 'branch':'main'}
        self.plans.execution_preflight = self.sessions.preflight

    def approved_plan(self):
        content = self.content()
        content['repositories'].append(self.read)
        old = self.plans.create(None, content)
        return self.plans.save_version(old['id'], old['version']['content'], old['version']['id'],
                                       preset_selection=selector())

    def launch(self, plan, key, share=True):
        version = plan['version']
        approval = version['readiness']['execution']['preset_share'] if share is True else share
        return self.sessions.launch(version['id'], version['content_hash'], key, preset_share=approval)

    def test_manual_selection_is_only_way_to_add_grant_and_versions_bind_approval(self):
        plan = self.approved_plan()
        first = plan['version']
        with self.assertRaises(ValueError):
            self.plans.save_version(plan['id'], first['content'], first['id'])
        content = self.content()
        for selection in ({**selector(), 'repository_id':'gh:1'}, {**selector(), 'repository_id':'gh:999'},
                          {**selector(), 'subtree':'shared/../secret'}, {**selector(), 'revision':2},
                          {**selector(), 'catalog_digest':'f'*64}):
            with self.assertRaises(ValueError):
                self.plans.save_version(plan['id'], content, first['id'], preset_selection=selection)
        with self.assertRaises(ValueError):
            self.plans.save_version(plan['id'], content, first['id'], source='model', preset_selection=selector())
        content['repositories'].append(self.read)
        newer = self.plans.save_version(plan['id'], content, first['id'])
        self.assertEqual(newer['version']['content']['execution_context']['plugins'],
                         first['content']['execution_context']['plugins'])
        self.assertNotEqual(newer['version']['readiness']['execution']['preset_share'],
                            first['readiness']['execution']['preset_share'])
        with self.assertRaises(SessionError) as error:
            self.launch(newer, 'prior-approval', first['readiness']['execution']['preset_share'])
        self.assertEqual(error.exception.code, 'preset_share_required')

    def test_approval_opt_in_retry_and_revocation_before_worker(self):
        plan = self.approved_plan()
        version = plan['version']
        self.assertEqual(version['readiness']['state'], 'ready')
        with self.assertRaises(SessionError) as error:
            self.launch(plan, 'missing-approval', None)
        self.assertEqual(error.exception.code, 'preset_share_required')
        approval = version['readiness']['execution']['preset_share']
        with self.assertRaises(SessionError):
            self.launch(plan, 'wrong-destination', {**approval, 'destination':'claude_code:api_key'})
        self.profiles.version['config']['allow_external_source'] = False
        with self.assertRaises(SessionError) as error:
            self.launch(plan, 'profile-denied')
        self.assertIn('execution_external_source_denied', error.exception.details)
        self.profiles.version['config']['allow_external_source'] = True
        sid = self.launch(plan, 'first')['session_id']
        self.sessions.stop(sid)
        self.profiles.add_version()
        second = self.sessions.retry(sid, 'retry', preset_share=approval)['session_id']
        self.assertEqual(self.sessions.get(second)['instructions']['preset_share'], approval)
        for _ in range(2):
            self.assertEqual(self.plans.revoke_preset(plan['id'], version['id']), {'revoked':True})
        with self.assertRaises(SessionError) as error:
            self.launch(plan, 'revoked')
        self.assertEqual(error.exception.code, 'preset_revoked')
        self.sessions.start()
        self.assertEqual(self.wait_state(second)['error_code'], 'preset_revoked')
        self.assertEqual(self.world.provisioned, [])
        self.assertEqual(self.world.runs, [])

    def test_launch_runs_read_only_preset_on_exact_snapshot(self):
        plan = self.approved_plan()
        self.world.script = [(NAME, {'query':'round_half_even'})]
        self.sessions.start()
        sid = self.launch(plan, 'run-search')['session_id']
        self.assertEqual(self.wait_state(sid)['state'], 'completed')
        data = next(item for name, item in self.world.results if name == NAME)
        self.assertEqual(json.loads(data['text'])['hits'][0]['path'], 'shared/money.py')
        self.assertIn(NAME, self.world.runs[0]['expected_tools'])
        self.assertEqual(self.sessions.diff(sid)['files'], [])
        events = self.all_events(sid)
        self.assertNotIn('round_half_even', json.dumps(events))
        self.assertTrue(any(event['type'] == 'tool.finished' and event['payload']['tool'] == NAME
                            for event in events))

    def test_live_revoke_during_search_fences_results_and_stops_container(self):
        plan = self.approved_plan()
        version = plan['version']
        self.world.script = [(NAME, {'query':'round_half_even'}), 'hang']
        entered, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        real = FakeRunner.search_readonly_context
        def wait_then_return(runner, handle, paths, query, seconds):
            value = real(runner, handle, paths, query, seconds)
            entered.set()
            release.wait(5)
            return value
        with patch.object(FakeRunner, 'search_readonly_context', wait_then_return):
            self.sessions.start()
            sid = self.launch(plan, 'live-search')['session_id']
            self.assertTrue(entered.wait(5))
            self.plans.revoke_preset(plan['id'], version['id'])
            release.set()
            final = self.wait_state(sid)
        self.assertEqual((final['state'], final['error_code']), ('blocked','preset_revoked'))
        self.assertFalse(final['source_available'])
        self.assertEqual(self.world.containers, {})
        self.assertTrue(all(not item['ok'] for name, item in self.world.results if name == NAME))

    def test_revocation_before_tool_admission_never_calls_runner(self):
        plan = self.approved_plan()
        self.world.script = [lambda: self.plans.revoke_preset(plan['id'], plan['version']['id']),
                             (NAME, {'query':'round_half_even'})]
        with patch.object(FakeRunner, 'search_readonly_context') as search:
            self.sessions.start()
            sid = self.launch(plan, 'before-admit')['session_id']
            self.assertEqual(self.wait_state(sid)['error_code'], 'preset_revoked')
        search.assert_not_called()

    def test_restart_contains_preset_session_without_reopening_inventory(self):
        plan = self.approved_plan()
        sid = self.launch(plan, 'orphan')['session_id']
        lease = self.jobs.claim('runtime:deadbeef:0', kinds=['session.run'], lease_ms=600000)
        instance = self.sessions.instance_id()
        fake = FakeRunner(instance, self.world)
        handle = fake.provision(sid, {}, image='python:3.12-slim', limits={},
                                context={'gh-2/shared/money.py': b'private'})
        with self.store.transaction() as db:
            db.execute("UPDATE sessions SET state='running',phase='agent' WHERE id=?", (sid,))
            db.execute("INSERT INTO session_runners (session_id,instance_id,container_id,state,updated_at) "
                       "VALUES (?,?,?,'running',1)", (sid, instance, handle.container_id))
        self.sessions.start()
        self.assertEqual(self.wait_state(sid)['error_code'], 'runtime_interrupted')
        self.assertEqual(self.world.containers, {})
        self.assertEqual(self.world.provisioned, [sid])
        self.assertEqual(self.world.runs, [])
        self.assertEqual(self.jobs.get(lease.job.id).state, 'failed')

    def test_catalog_drift_blocks_saved_grants_without_upgrading(self):
        plan = self.approved_plan()
        catalog = presets.catalog()
        changed = {**catalog, 'revision': 2}
        with patch.object(presets, 'catalog', return_value=changed):
            version = self.plans.get(plan['id'])['version']
            self.assertIn('preset_unavailable', version['readiness']['blocking_reasons'])
            with self.assertRaises(SessionError) as error:
                self.launch(plan, 'catalog-changed')
            self.assertEqual(error.exception.code, 'preset_unavailable')

    def test_protected_api_contract_accepts_selection_and_revocation(self):
        from opendevengine.ask_api import AskAPI
        from opendevengine.session_api import ExecutionAPI

        api = AskAPI(None, self.plans, None)
        self.assertEqual(api.dispatch('GET', '/api/customizations/catalog').body, {'items':[presets.catalog()]})
        content = self.content()
        content['repositories'].append(self.read)
        plan = self.plans.create(None, content)
        versions = '/api/plans/' + plan['id'] + '/versions'
        response = api.dispatch('POST', versions, body={'content':plan['version']['content'],
            'parent_version_id':plan['version']['id'], 'preset_selection':selector()})
        self.assertEqual(response.status, 201)
        version = response.body['version']
        launch = ExecutionAPI(sessions=self.sessions).dispatch('POST', '/api/sessions', body={
            'plan_version_id':version['id'], 'content_hash':version['content_hash'], 'idempotency_key':'api',
            'preset_share':version['readiness']['execution']['preset_share']})
        self.assertEqual(launch.status, 202)
        result = api.dispatch('DELETE', versions + '/' + version['id'] + '/preset-grant', body={})
        self.assertEqual(result.body, {'revoked': True})

    def test_empty_launch_identity_is_unchanged(self):
        _, version = self.ready_plan()
        launch_data = {'kind':'launch', 'plan_version_id':version['id'], 'content_hash':version['content_hash']}
        sid = self.sessions.launch(version['id'], version['content_hash'], 'old-id')['session_id']
        with self.store.read() as db:
            stored = db.execute('SELECT launch_hash FROM sessions WHERE id=?', (sid,)).fetchone()[0]
        self.assertEqual(stored, sha256(canonical(launch_data).encode()))
