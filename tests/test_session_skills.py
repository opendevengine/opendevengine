"""Skill pins and consent through real session storage with fake runner and agent."""
import json
import unittest
from unittest.mock import patch

from opendevengine.customizations import SkillLibrary
from opendevengine.sessions import SessionError
from opendevengine.sessions.prompt import SKILL_INSTRUCTIONS_VERSION, build_prompt
from opendevengine.sessions.skills import skill_path
from opendevengine.sessions.workspace import sha256
from test_sessions_fixture import FakeRunner, SessionCase


class SessionSkillTests(SessionCase):
    SKILL_TEXT = 'Use the example fixtures when reviewing arithmetic changes.\n'

    def setUp(self):
        super().setUp()
        self.library = SkillLibrary(self.store)
        item = self.library.create(title='Review guide', text=self.SKILL_TEXT)
        self.pin = {key: item[key] for key in ('id', 'revision', 'digest')}

    def skill_plan(self, **changes):
        return self.plans.create(None, self.content(**changes), generation={'skill_pins': [self.pin]})

    def launch(self, version, key, **kwargs):
        return self.sessions.launch(version['id'], version['content_hash'], key, **kwargs)

    def share(self, version):
        return version['readiness']['execution']['skill_share']

    def test_pinned_text_uses_read_only_context_and_never_enters_snapshot(self):
        version = self.skill_plan()['version']
        execution = version['readiness']['execution']
        self.assertEqual(version['readiness']['state'], 'ready')
        self.assertEqual(execution['skills'], [{**self.pin, 'title': 'Review guide'}])
        self.assertNotIn(self.SKILL_TEXT.strip(), json.dumps(version))
        # A newer revision leaves the approved immutable revision available.
        self.library.revise(self.pin['id'], expected_revision=1, title='Updated', text='Different guidance.')
        path = skill_path(self.pin)
        remote_path = '/context/' + path
        self.world.script = [
            ('run_command', {'argv': ['cat', remote_path]}),
            ('write_file', {'path': remote_path, 'content': 'Attempted overwrite'}),
            ('write_file', {'path': 'calc.py', 'content': 'def add(a,b):\n    return a + b\n'}),
        ]
        seen = {}
        real_provision = FakeRunner.provision

        def capture(runner, session_id, files, **kwargs):
            seen.update(files=dict(files), context=dict(kwargs['context']), modes=dict(kwargs['file_modes']))
            return real_provision(runner, session_id, files, **kwargs)

        with patch.object(FakeRunner, 'provision', capture):
            self.sessions.start()
            sid = self.launch(version, 'skills-provision', skill_share=self.share(version))['session_id']
            final = self.wait_state(sid)
        self.assertEqual(final['state'], 'completed', final)
        self.assertEqual(seen['context'], {path: self.SKILL_TEXT.encode()})
        self.assertNotIn(path, seen['files'])
        self.assertNotIn(path, seen['modes'])
        self.assertEqual(final['instructions']['skills'], [self.pin])
        self.assertEqual(final['instructions']['version'], SKILL_INSTRUCTIONS_VERSION)
        self.assertEqual(final['instructions']['skill_share'], self.share(version))
        read = next(result for name, result in self.world.results if name == 'run_command')
        self.assertEqual(json.loads(read['text'])['stdout'], self.SKILL_TEXT)
        forbidden_write = next(result for name, result in self.world.results if name == 'write_file')
        self.assertFalse(forbidden_write['ok'])
        self.assertEqual(forbidden_write['code'], 'unsafe_path')
        prompt = self.world.runs[0]['prompt']
        self.assertIn(remote_path, prompt)
        self.assertIn(self.pin['digest'], prompt)
        self.assertNotIn(self.SKILL_TEXT, prompt)
        capture = self.sessions.publication_snapshot(sid)
        self.assertEqual([file['path'] for file in capture['patch']['files']], ['calc.py'])
        with self.store.read() as db:
            manifest = db.execute('SELECT base_manifest_json FROM session_repositories WHERE session_id=?', (sid,)).fetchone()[0]
        self.assertNotIn(path, manifest)
        self.assertNotIn(self.SKILL_TEXT.strip(), json.dumps(self.all_events(sid)))

    def test_remote_launch_requires_explicit_exact_approval_and_source_consent(self):
        version = self.skill_plan()['version']
        approval = self.share(version)
        self.assertEqual(approval['destination'], 'claude_code:cli_login')
        for index, share in enumerate((None, {**approval, 'pins_sha256': 'f' * 64},
                                       {**approval, 'destination': 'claude_code:api_key'})):
            with self.assertRaises(SessionError) as failure:
                self.launch(version, f'skills-denied-{index}', skill_share=share)
            self.assertEqual(failure.exception.code, 'skill_share_required')
        self.profiles.version['config']['allow_external_source'] = False
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'skills-no-source-consent', skill_share=approval)
        self.assertIn('execution_external_source_denied', failure.exception.details)
        self.profiles.version['config']['allow_external_source'] = True
        self.providers.update_settings(local_only=True)
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'skills-local-only', skill_share=approval)
        self.assertIn('execution_local_only', failure.exception.details)
        self.providers.update_settings(local_only=False)
        self.profiles.add_version()
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'skills-changed-profile', skill_share=approval)
        self.assertEqual(failure.exception.code, 'skill_share_required')
        self.assertEqual(self.sessions.list_sessions()['items'], [])

    def test_retry_uses_original_profile_and_pins_with_fresh_approval(self):
        version = self.skill_plan()['version']
        approval = self.share(version)
        sid = self.launch(version, 'skills-start-original', skill_share=approval)['session_id']
        self.sessions.stop(sid)
        self.profiles.add_version()
        with self.assertRaises(SessionError) as failure:
            self.sessions.retry(sid, 'skills-retry-without-share')
        self.assertEqual(failure.exception.code, 'skill_share_required')
        retry = self.sessions.retry(sid, 'skills-retry-approved', skill_share=approval)
        view = self.sessions.get(retry['session_id'])
        self.assertEqual(view['instructions']['skills'], [self.pin])
        self.assertEqual(view['execution']['profile_version_id'], version['readiness']['execution']['profile_version_id'])
        self.assertEqual(view['instructions']['prompt_sha256'], self.sessions.get(sid)['instructions']['prompt_sha256'])

    def test_changed_or_deleted_revision_blocks_launch_and_retry(self):
        plan = self.skill_plan()
        version = plan['version']
        approval = self.share(version)
        sid = self.launch(version, 'skills-before-delete', skill_share=approval)['session_id']
        self.sessions.stop(sid)
        with self.store.transaction() as db:
            db.execute("UPDATE customization_revisions SET text='Changed' WHERE item_id=?", (self.pin['id'],))
        self.assertIn('skill_unavailable', self.plans.get(plan['id'])['version']['readiness']['blocking_reasons'])
        with self.assertRaises(SessionError) as failure:
            self.launch(version, 'skills-mismatched', skill_share=approval)
        self.assertEqual(failure.exception.code, 'skill_unavailable')
        self.library.delete(self.pin['id'], expected_revision=1)
        with self.assertRaises(SessionError) as failure:
            self.sessions.retry(sid, 'skills-deleted-retry', skill_share=approval)
        self.assertEqual(failure.exception.code, 'skill_unavailable')
        self.assertEqual(len(self.sessions.list_sessions()['items']), 1)

    def test_deletion_between_preflight_and_enqueue_blocks_launch(self):
        version = self.skill_plan()['version']
        observe = self.sessions._launch_observation

        def delete_after_observing(*args):
            observation = observe(*args)
            self.library.delete(self.pin['id'], expected_revision=1)
            return observation

        with patch.object(self.sessions, '_launch_observation', side_effect=delete_after_observing):
            with self.assertRaises(SessionError) as failure:
                self.launch(version, 'skills-enqueue-fence', skill_share=self.share(version))
        self.assertEqual(failure.exception.code, 'skill_unavailable')
        self.assertEqual(self.sessions.list_sessions()['items'], [])

    def test_deleting_a_skill_stops_an_active_attempt_and_hides_source(self):
        version = self.skill_plan()['version']
        self.world.script = [('run_command', {'argv': ['cat', '/context/' + skill_path(self.pin)]}), 'hang']
        self.sessions.start()
        sid = self.launch(version, 'skills-live-revoke', skill_share=self.share(version))['session_id']
        self.wait(lambda: any(name == 'run_command' for name, _ in self.world.results))
        self.library.delete(self.pin['id'], expected_revision=1)
        final = self.wait_state(sid)
        self.assertEqual((final['state'], final['error_code']), ('blocked', 'skill_unavailable'))
        self.assertTrue(final['outcome']['containment']['confirmed'])
        self.assertFalse(final['source_available'])
        self.assertEqual(self.world.containers, {})

    def test_deleting_a_skill_after_queueing_prevents_provision_and_adapter_start(self):
        version = self.skill_plan()['version']
        sid = self.launch(version, 'skills-queued-revoke', skill_share=self.share(version))['session_id']
        self.library.delete(self.pin['id'], expected_revision=1)
        self.sessions.start()
        final = self.wait_state(sid)
        self.assertEqual((final['state'], final['error_code']), ('blocked', 'skill_unavailable'))
        self.assertEqual(self.world.provisioned, [])
        self.assertEqual(self.world.runs, [])

    def test_skill_preflight_enforces_context_budget_and_manual_publication(self):
        self.profiles.version['config']['runner_limits']['max_file_bytes'] = 8
        version = self.skill_plan(publication={'policy': 'on_success_draft'})['version']
        reasons = version['readiness']['blocking_reasons']
        self.assertIn('skill_context_limit', reasons)
        self.assertIn('skill_manual_publication_required', reasons)


class EmptySkillPromptTests(unittest.TestCase):
    def test_empty_skill_selection_preserves_existing_prompt_bytes(self):
        content = {'goal': 'Fix', 'user_request': 'Make it work',
                   'validation': [{'approved': True, 'command': 'check', 'expected': 'passes'}]}
        prompt, error = build_prompt(content, plan_version_id='pv', content_hash='h', repository_name='o/r',
                                     base_sha='b', contexts=[('gh-2', 'gh:2', 'c')], skills=[])
        self.assertIsNone(error)
        self.assertEqual(sha256(prompt.encode()), '80113b1f0a24a81f168df2fd151953b3ebe7c158cc23cf031a1b6c9a47439641')
