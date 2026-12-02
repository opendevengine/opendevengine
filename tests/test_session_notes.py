"""Scoped memory consent, provisioning and revocation with fake session runtime."""
import json
import unittest
from unittest.mock import patch

from opendevengine.customizations import SkillLibrary
from opendevengine.platform.clock import now_ms
from opendevengine.platform.worker import Worker
from opendevengine.sessions import SessionError
from opendevengine.sessions.notes import note_path, read_pinned_notes
from opendevengine.sessions.prompt import NOTE_INSTRUCTIONS_VERSION, build_prompt
from opendevengine.sessions.workspace import sha256
from test_sessions_fixture import FakeRunner, SessionCase


class SessionNoteTests(SessionCase):
    NOTE = 'Review the arithmetic edge cases before changing the implementation.\n'

    def setUp(self):
        super().setUp()
        self.library = SkillLibrary(self.store, index=self.index)
        self.conversation = self.make_conversation([self.repo])

    def make_conversation(self, repositories):
        with self.store.transaction() as db:
            ident = 'conv_' + str(db.execute('SELECT count(*) FROM conversations').fetchone()[0])
            db.execute('INSERT INTO conversations (id,title,scope_json,created_at,updated_at) VALUES (?,?,?,?,?)',
                       (ident, 'Arithmetic', json.dumps(repositories), 1, 1))
        return ident

    def note(self, repository=None, expires_at=None):
        scope = {'scope_kind': 'repository', 'scope_id': repository} if repository else {
            'scope_kind': 'conversation', 'scope_id': self.conversation, 'scope_revision': 1}
        item = self.library.create(kind='note', title='Review reminder', text=self.NOTE,
                                   expires_at=expires_at, **scope)
        return {key: item[key] for key in ('id', 'revision', 'digest')}

    def plan_with(self, pin, *, conversation=None, **changes):
        return self.plans.create(conversation or self.conversation, self.content(**changes),
                                 generation={'note_pins': [pin]})

    def launch(self, version, key, **kwargs):
        return self.sessions.launch(version['id'], version['content_hash'], key, **kwargs)['session_id']

    def share(self, version):
        return version['readiness']['execution']['note_share']

    def test_exact_revision_is_read_only_and_excluded_from_manifests_and_artifacts(self):
        pin = self.note()
        version = self.plan_with(pin)['version']
        self.assertEqual(version['readiness']['state'], 'ready', version['readiness'])
        self.assertEqual(version['readiness']['execution']['notes'], [{**pin, 'title': 'Review reminder'}])
        self.library.revise(pin['id'], expected_revision=1, title='Updated', text='Use newer guidance.')
        path = note_path(pin)
        remote = '/context/' + path
        self.world.script = [
            ('run_command', {'argv': ['cat', remote]}),
            ('write_file', {'path': remote, 'content': 'Attempted overwrite'}),
            ('write_file', {'path': 'calc.py', 'content': 'def add(a,b):\n    return a + b\n'}),
        ]
        provision = FakeRunner.provision
        seen = {}

        def capture(runner, session_id, files, **kwargs):
            seen.update(files=dict(files), context=dict(kwargs['context']), modes=dict(kwargs['file_modes']))
            return provision(runner, session_id, files, **kwargs)

        with patch.object(FakeRunner, 'provision', capture):
            self.sessions.start()
            session_id = self.launch(version, 'note-provision', note_share=self.share(version))
            final = self.wait_state(session_id)
        self.assertEqual(final['state'], 'completed', final)
        self.assertEqual(final['instructions']['notes'], [pin])
        self.assertEqual(final['instructions']['version'], NOTE_INSTRUCTIONS_VERSION)
        self.assertEqual(final['publication']['policy'], 'manual_draft')
        self.assertFalse(final['outcome']['publication_eligible'])
        self.assertEqual(seen['context'], {path: self.NOTE.encode()})
        self.assertNotIn(path, seen['files'])
        self.assertNotIn(path, seen['modes'])
        read = next(result for name, result in self.world.results if name == 'run_command')
        denied = next(result for name, result in self.world.results if name == 'write_file')
        self.assertEqual(json.loads(read['text'])['stdout'], self.NOTE)
        self.assertEqual(denied['code'], 'unsafe_path')
        prompt = self.world.runs[0]['prompt']
        self.assertIn(f"{remote} (sha256 {pin['digest']})", prompt)
        self.assertNotIn(self.NOTE.strip(), prompt)
        with self.store.read() as db:
            manifest = db.execute('SELECT base_manifest_json,source_manifest_json FROM session_repositories '
                                  'WHERE session_id=?', (session_id,)).fetchone()
        self.assertNotIn(path, ' '.join(manifest))
        released = self.sessions.publication_snapshot(session_id)
        self.assertEqual([file['path'] for file in released['patch']['files']], ['calc.py'])
        self.assertNotIn(self.NOTE.strip(), json.dumps(self.all_events(session_id)))
        self.library.delete(pin['id'], expected_revision=2)
        with self.assertRaises(SessionError) as failure:
            self.sessions.publication_snapshot(session_id)
        self.assertEqual(failure.exception.code, 'source_unavailable')

    def test_start_and_retry_require_exact_note_approval_and_source_opt_in(self):
        version = self.plan_with(self.note())['version']
        approval = self.share(version)
        self.assertEqual(approval['destination'], 'claude_code:cli_login')
        for index, share in enumerate((None, {**approval, 'pins_sha256': 'f' * 64},
                                       {**approval, 'destination': 'claude_code:api_key'})):
            with self.assertRaises(SessionError) as failure:
                self.launch(version, f'note-denied-{index}', note_share=share)
            self.assertEqual(failure.exception.code, 'note_share_required')
        self.profiles.version['config']['allow_external_source'] = False
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'note-no-source', note_share=approval)
        self.assertIn('execution_external_source_denied', failure.exception.details)
        self.profiles.version['config']['allow_external_source'] = True
        session_id = self.launch(version, 'note-allowed', note_share=approval)
        self.sessions.stop(session_id)
        self.profiles.add_version()
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'note-old-profile', note_share=approval)
        self.assertEqual(failure.exception.code, 'note_share_required')
        with self.assertRaises(SessionError) as failure:
            self.sessions.retry(session_id, 'note-retry-no-approval')
        self.assertEqual(failure.exception.code, 'note_share_required')
        retried = self.sessions.retry(session_id, 'note-retry-approved', note_share=approval)
        self.assertEqual(self.sessions.get(retried['session_id'])['instructions']['note_share'], approval)

    def test_notes_need_matching_plan_conversation_and_session_repositories(self):
        outside = self.make_conversation([self.repo])
        version = self.plan_with(self.note(), conversation=outside)['version']
        self.assertIn('note_scope_changed', version['readiness']['blocking_reasons'])
        second = 'gh:2'
        run = self.index.request_index(second)
        Worker(self.jobs, {'index.run': self.index.run_index}, worker_id='index2').run_once()
        self.assertEqual(self.index.get_run(run['id'])['state'], 'completed')
        conversation = self.make_conversation([self.repo, second])
        pin = self.note(repository=second)
        version = self.plan_with(pin, conversation=conversation)['version']
        self.assertIn('note_scope_changed', version['readiness']['blocking_reasons'])
        self.assertNotIn('notes', version['readiness']['execution'])
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'note-repository-outside-session')
        self.assertEqual(failure.exception.code, 'note_scope_changed')
        content = self.content()
        snapshot = self.index.get_state(second)['active_snapshot']
        content['repositories'].append({'repository_id': second, 'role': 'read', 'snapshot_id': snapshot['id'],
                                        'revision': snapshot['revision'], 'branch': 'main'})
        version = self.plans.create(conversation, content, generation={'note_pins': [pin]})['version']
        self.assertEqual(version['readiness']['state'], 'ready', version['readiness'])

    def test_expiry_deletion_and_scope_loss_stop_active_attempt_and_block_new_use(self):
        for reason in ('note_expired', 'note_unavailable', 'note_scope_changed'):
            with self.subTest(reason=reason):
                self.conversation = self.make_conversation([self.repo])
                expiry = now_ms() + 60000 if reason == 'note_expired' else None
                pin = self.note(expires_at=expiry)
                version = self.plan_with(pin)['version']
                approval = self.share(version)
                simulated_time = None

                def note_clock(db, pins, plan_version_id, repositories, index, now):
                    return read_pinned_notes(db, pins, plan_version_id, repositories, index, simulated_time or now)

                self.world.script = [('run_command', {'argv': ['cat', '/context/' + note_path(pin)]}), 'hang']
                with patch('opendevengine.sessions.service.read_pinned_notes', side_effect=note_clock):
                    self.sessions.start()
                    session_id = self.launch(version, reason + '-before', note_share=approval)
                    self.wait_state(session_id, ('running',))
                    if reason == 'note_expired':
                        simulated_time = expiry
                    elif reason == 'note_unavailable':
                        self.library.delete(pin['id'], expected_revision=1)
                    else:
                        with self.store.transaction() as db:
                            db.execute('UPDATE conversations SET scope_revision=2 WHERE id=?', (self.conversation,))
                    final = self.wait_state(session_id)
                    self.assertEqual((final['state'], final['error_code']), ('blocked', reason))
                    self.assertTrue(final['outcome']['containment']['confirmed'])
                    self.assertFalse(final['source_available'])
                    with self.assertRaises(SessionError) as launch_failure:
                        self.launch(version, reason + '-after', note_share=approval)
                    with self.assertRaises(SessionError) as retry_failure:
                        self.sessions.retry(session_id, reason + '-retry', note_share=approval)
                    self.assertEqual(launch_failure.exception.code, reason)
                    self.assertEqual(retry_failure.exception.code, reason)

    def test_deletion_after_queue_prevents_provisioning_and_adapter_start(self):
        pin = self.note()
        version = self.plan_with(pin)['version']
        session_id = self.launch(version, 'note-deleted-after-queue', note_share=self.share(version))
        self.library.delete(pin['id'], expected_revision=1)
        self.sessions.start()
        final = self.wait_state(session_id)
        self.assertEqual((final['state'], final['error_code']), ('blocked', 'note_unavailable'))
        self.assertEqual(self.world.provisioned, [])
        self.assertEqual(self.world.runs, [])

    def test_enqueue_revalidates_notes_after_the_base_observation(self):
        pin = self.note()
        version = self.plan_with(pin)['version']
        observe = self.sessions._launch_observation

        def revoke(*args):
            observation = observe(*args)
            self.library.delete(pin['id'], expected_revision=1)
            return observation

        with patch.object(self.sessions, '_launch_observation', side_effect=revoke):
            with self.assertRaises(SessionError) as failure:
                self.launch(version, 'note-enqueue-fence', note_share=self.share(version))
        self.assertEqual(failure.exception.code, 'note_unavailable')
        self.assertEqual(self.sessions.list_sessions()['items'], [])

    def test_note_preflight_requires_manual_publication_and_applies_context_limits(self):
        self.profiles.version['config']['runner_limits']['max_file_bytes'] = 8
        version = self.plan_with(self.note(), publication={'policy': 'on_success_draft'})['version']
        self.assertIn('note_context_limit', version['readiness']['blocking_reasons'])
        self.assertIn('note_manual_publication_required', version['readiness']['blocking_reasons'])


class EmptyNotePromptTests(unittest.TestCase):
    def test_empty_note_selection_preserves_existing_prompt_bytes(self):
        content = {'goal': 'Fix', 'user_request': 'Make it work',
                   'validation': [{'approved': True, 'command': 'check', 'expected': 'passes'}]}
        prompt, error = build_prompt(content, plan_version_id='pv', content_hash='h', repository_name='o/r',
                                     base_sha='b', contexts=[('gh-2', 'gh:2', 'c')], notes=[])
        self.assertIsNone(error)
        self.assertEqual(sha256(prompt.encode()), '80113b1f0a24a81f168df2fd151953b3ebe7c158cc23cf031a1b6c9a47439641')
