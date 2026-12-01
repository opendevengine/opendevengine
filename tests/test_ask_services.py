"""Real SQLite, IndexService and ProviderService; injected immutable source and transport."""
import copy
import json
from pathlib import Path
import tempfile
import time
import threading
import unittest
from unittest.mock import patch
from opendevengine.ask import RoutingService, PlanService, ConversationService
from opendevengine.ask.skills import (NoteExpired, NoteScopeChanged, NoteSelectionRequired, NoteUnavailable,
                                     SkillSelectionRequired, SkillUnavailable)
from opendevengine.customizations import SkillLibrary
from opendevengine.platform.db import Store
from opendevengine.platform.jobs import JobQueue
from opendevengine.platform.worker import Worker, JobContext, JobInterrupted
from opendevengine.platform.errors import InvalidTransition, IdempotencyConflict, LeaseLost, StorageBusy
from opendevengine.providers import ProviderService, TransportResponse
from opendevengine.indexing import IndexService
from opendevengine.sessions.prompt import build_prompt


class Transport:
    def __init__(self):
        self.output={'answer':'The worker sends confirmation mail.','citation_ids':['e1']}
        self.callback=None
        self.calls=0
        self.requests=[]
        self.cancel_events=[]
    def send(self,request,*,cancel_event=None):
        self.calls+=1
        self.requests.append(request)
        self.cancel_events.append(cancel_event)
        if self.callback:
            self.callback()
        payload={'done':True,'message':{'content':json.dumps(self.output)},'prompt_eval_count':10,'eval_count':8}
        if request.url.endswith('/chat/completions'):
            payload={'choices':[{'message':{'content':json.dumps(self.output)}}],'usage':{'prompt_tokens':10,'completion_tokens':8}}
        return TransportResponse(200,{},json.dumps(payload).encode())


class AskTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); self.root=Path(self.tmp.name)
        self.store=Store.open(self.root/'data'); self.jobs=JobQueue(self.store)
        self.transport=Transport(); self.providers=ProviderService(self.store,None,transport=self.transport)
        self.profile=self.providers.create_profile({'name':'synthetic','adapter':'ollama','endpoint':'http://localhost:11434','model':'injected','config':{'capabilities':['chat']}})
        for role in ('ask','planning'):
            self.providers.assign_role(role,self.profile['id'])
        self.revision='a'*40
        def reader(source,revision,caps):
            return {'revision':revision or self.revision,'revision_kind':'git','branch':'main','files':[{'path':'worker.py','content':b'def send_confirmation():\n    """Send order confirmation mail with retry delivery."""\n    return True\n'},{'path':'README.md','content':b'# Mail\nOrder fulfillment notifications and confirmation delivery worker.'}]}
        self.index=IndexService(self.store,self.jobs,None,self.providers,data_dir=self.root/'data',snapshot_reader=reader)
        self.repo=self.index.register_local('acme/mail-worker',self.root)['repository_id']
        run=self.index.request_index(self.repo)
        Worker(self.jobs,{'index.run':self.index.run_index},worker_id='index').run_once()
        self.assertEqual(self.index.get_run(run['id'])['state'],'completed')
        self.routing=RoutingService(self.store,self.index); self.plans=PlanService(self.store,self.index,self.providers)
        self.service=ConversationService(self.store,self.jobs,self.index,self.providers,self.routing,self.plans)
        self.conv=self.service.create(repository_ids=[self.repo])['id']
        snap=self.index.get_state(self.repo)['active_snapshot']
        self.content={'goal':'Add bounded retries','user_request':'Retry confirmation mail','repositories':[{'repository_id':self.repo,'role':'write','snapshot_id':snap['id'],'revision':snap['revision'],'branch':'main'}],'citations':[{'id':'e1','repository_id':self.repo,'snapshot_id':snap['id'],'revision':snap['revision'],'path':'worker.py','start_line':1,'end_line':3}],'findings':[{'text':'Worker sends mail','citation_ids':['e1']}],'requirements':['Preserve all confirmation messages','Bound retries'],'steps':[{'title':'Retry','description':'Add backoff','paths':['new/retry.py'],'citation_ids':['e1']}],'validation':[{'command':'python -m unittest','expected':'Tests pass','source':'proposed','citation_ids':[]}],'open_questions':[{'id':'q1','text':'Retry limit?','blocking':True,'answer':None}]}
    def tearDown(self):
        self.index.vectors.close(); self.store.close(); self.tmp.cleanup()
    def work(self):
        Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='answer').run_once()

    def _skill(self, content='Start with the confirmation flow.'):
        item = SkillLibrary(self.store).create(title='Review guide', text=content)
        return {key: item[key] for key in ('id', 'revision', 'digest')}

    def _prompt_payloads(self):
        return [json.loads(json.loads(request.body)['messages'][1]['content'])
                for request in self.transport.requests]

    def _note(self, *, library=None, scope_kind='conversation', scope_id=None, expiry=None,
              text='Use distinct synthetic workflow guidance.'):
        library = library or SkillLibrary(self.store, index=self.index)
        item = library.create(kind='note', title='Workflow', text=text, scope_kind=scope_kind,
            scope_id=scope_id or (self.conv if scope_kind=='conversation' else self.repo),
            scope_revision=1 if scope_kind=='conversation' else None, expires_at=expiry)
        return {key:item[key] for key in ('id','revision','digest')}

    def test_notes_require_exact_scope_and_current_repository_access(self):
        library = SkillLibrary(self.store, index=self.index)
        conversation_note = self._note(library=library)
        repo_note = self._note(library=library, scope_kind='repository')
        other_root = self.root/'other'
        other_root.mkdir()
        other_repo = self.index.register_local('other', other_root)['repository_id']
        other = self.service.create(repository_ids=[other_repo])['id']
        for pin in (conversation_note, repo_note):
            with self.assertRaises(NoteScopeChanged):
                self.service.send(other, 'Explain', 'wrong-scope', note_pins=[pin])
        self.assertEqual(library.list(kind='note', conversation_id=other)['items'], [])
        self.assertEqual({item['id'] for item in library.list(kind='note', conversation_id=self.conv)['items']},
                         {conversation_note['id'],repo_note['id']})
        self.service.update_scope(self.conv, [self.repo, other_repo], 1)
        with self.assertRaises(NoteScopeChanged):
            self.service.send(self.conv, 'Explain', 'stale-conversation', note_pins=[conversation_note])
        self.index.set_local_selection(self.repo, False)
        with self.assertRaises(NoteScopeChanged):
            self.service.send(self.conv, 'Explain', 'ineligible-repo', note_pins=[repo_note])
        self.assertEqual(self.transport.calls, 0)

    def test_note_expiry_and_delete_both_block_retries_and_new_sends(self):
        from opendevengine.platform.clock import now_ms
        now = now_ms()
        library = SkillLibrary(self.store, index=self.index, clock=lambda:now)
        pin = self._note(library=library, expiry=now+5000)
        pending = self.service.send(self.conv, 'Explain mail', 'expiring-note', note_pins=[pin])
        with patch.object(self.service, 'clock', return_value=now+5000):
            self.work()
            self.assertEqual(self.service.get_run(pending['id'])['error_code'], 'note_expired')
            with self.assertRaises(NoteExpired):
                self.service.send(self.conv, 'Explain mail', 'expired-note', note_pins=[pin])
            with self.assertRaises(NoteExpired):
                self.service.retry(pending['id'])
        clone = library.revise(pin['id'], expected_revision=1, title='New title', text='Revised', expires_at=None)
        self.assertIsNone(clone['expires_at'])
        library.delete(pin['id'], expected_revision=2)
        with self.assertRaises(NoteUnavailable):
            self.service.retry(pending['id'])
        with self.store.read() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM customization_revisions WHERE item_id=?',(pin['id'],)).fetchone()[0],0)
        self.assertEqual(self.transport.calls,0)

    def test_note_conditioned_replies_require_reselection_and_stay_out_of_exports(self):
        pin = self._note()
        self.transport.output = {'answer':'Unknown. Workflow marker shown.', 'citation_ids':[]}
        first = self.service.send(self.conv, 'Explain mail', 'note-first', note_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'],'completed')
        self.assertEqual(self._prompt_payloads()[-1]['selected_notes'][0]['id'], pin['id'])
        self.assertNotIn('Workflow marker',self.service.export(self.conv)['markdown'])

        def classify():
            self.transport.output = ({'intent':'answer'} if self.transport.calls == 2 else
                                     {'answer':'Unknown.', 'citation_ids':[]})
        self.transport.callback = classify
        follow = self.service.send(self.conv, 'Explain it again', 'note-auto', intent='auto',note_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(follow['id'])['state'],'completed')
        classifier, answer = self._prompt_payloads()[-2:]
        self.assertNotIn('selected_notes',classifier)
        self.assertNotIn('Workflow marker',json.dumps(classifier))
        self.assertIn('Workflow marker',json.dumps(answer['prior_conversation']))
        self.transport.callback = None
        self.service.send(self.conv,'Explain it again','note-empty',note_pins=[])
        self.work()
        self.assertNotIn('selected_notes',self._prompt_payloads()[-1])
        self.assertNotIn('Workflow marker',json.dumps(self._prompt_payloads()[-1]))

    def test_remote_note_requires_explicit_destination_and_source_opt_in(self):
        pin = self._note()
        self.providers.update_settings(local_only=False)
        self.transport.output = {'answer':'Unknown.', 'citation_ids':[]}
        for allowed in (False,True):
            profile = self.providers.create_profile({'name':f'Remote note {allowed}','adapter':'openai_compatible',
                'endpoint':'https://notes.example.invalid/v1','model':'fake',
                'config':{'capabilities':['chat'],'allow_external_source':allowed}})
            self.providers.assign_role('ask',profile['id'])
            share = {'version_id':profile['active_version_id'],'host':'notes.example.invalid'}
            for index,(approval,code) in enumerate([
                ([], 'note_share_required'),
                ([{**share,'host':'other.example.invalid'}], 'note_share_required'),
                ([share], None if allowed else 'source_sharing_not_allowed'),
            ]):
                before = self.transport.calls
                run = self.service.send(self.conv,'Explain mail',f'note-remote-{allowed}-{index}',
                    note_pins=[pin],note_shares=approval)
                self.work()
                self.assertEqual(self.service.get_run(run['id'])['error_code'],code)
                self.assertEqual(self.transport.calls,before+(code is None))

    def test_note_plans_keep_ask_only_provenance_through_edits_and_refinement(self):
        pin = self._note()
        self.transport.output = {**self.content, 'goal':'Memory-derived planning detail'}
        run = self.service.send(self.conv,'Plan confirmation retries','note-plan',intent='plan',note_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        plan = self.plans.list_plans(self.conv)['items'][0]
        v = plan['version']
        self.assertIn('note_plan_ask_only',v['readiness']['blocking_reasons'])
        self.assertNotIn('Memory-derived',self.plans.export(plan['id'])['markdown'])
        manual = self.plans.save_version(plan['id'],v['content'],v['id'])['version']
        self.assertEqual(manual['generation']['note_pins'],[pin])
        target = {'plan_id':plan['id'],'version_id':manual['id']}
        with self.assertRaises(NoteSelectionRequired):
            self.service.send(self.conv,'Refine retries','note-refine-denied',intent='refine_followup',refinement_target=target)
        self.transport.output = self._refinement_response()
        run = self.service.send(self.conv,'Refine retries','note-refine',intent='refine_followup',refinement_target=target,
                                note_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        self.assertEqual(self._prompt_payloads()[-1]['selected_notes'][0]['id'],pin['id'])
        self.assertIn('note_plan_ask_only',self.plans.get(plan['id'])['version']['readiness']['blocking_reasons'])

    def test_model_output_cannot_create_notes_and_explicit_purges_remove_scoped_items(self):
        library = SkillLibrary(self.store,index=self.index)
        self.transport.output = {'answer':'Unknown.', 'citation_ids':[],
            'save_note':{'title':'Automatic','text':'Should never be stored'}}
        unauthorized = self.service.send(self.conv,'Explain mail','automatic-note')
        self.work()
        self.assertEqual(self.service.get_run(unauthorized['id'])['error_code'],'invalid_output')
        self.assertEqual(library.list(kind='note')['items'],[])
        conversation_note = self._note()
        repository_note = self._note(scope_kind='repository')
        self.service.delete(self.conv)
        self.assertEqual([item['id'] for item in library.list(kind='note')['items']],[repository_note['id']])
        self.service.purge_repository(self.repo)
        self.assertEqual(library.list(kind='note')['items'],[])
        with self.store.read() as db:
            self.assertIsNone(db.execute('SELECT 1 FROM customization_revisions WHERE item_id IN (?,?)',
                                         (conversation_note['id'],repository_note['id'])).fetchone())

    def test_skills_are_attributed_in_answer_and_excluded_from_classifier(self):
        marker = 'Use a distinctive explanation.'
        pin = self._skill(marker)
        self.transport.output = {'answer':'The answer is unknown. Distinctive explanation.', 'citation_ids':[]}
        first = self.service.send(self.conv, 'Explain confirmation', 'skill-first', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'], 'completed')
        messages = self.service.get(self.conv)['messages']
        self.assertEqual(next(m for m in messages if m['id'] == first['user_message_id'])['skill_pins'], [pin])
        self.assertEqual(self._prompt_payloads()[-1]['selected_skills'], [{
            'id':pin['id'], 'revision':1, 'title':'Review guide', 'instructions':marker}])

        def classify_then_answer():
            self.transport.output = ({'intent':'answer'} if self.transport.calls == 2 else
                                     {'answer':'Unknown without evidence.', 'citation_ids':[]})
        self.transport.callback = classify_then_answer
        second = self.service.send(self.conv, 'Explain it again', 'skill-auto', intent='auto', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(second['id'])['state'], 'completed')
        classifier, answer = self._prompt_payloads()[-2:]
        self.assertNotIn('selected_skills', classifier)
        self.assertNotIn('Distinctive explanation', json.dumps(classifier))
        self.assertIn('Distinctive explanation', json.dumps(answer['prior_conversation']))
        self.assertEqual(answer['selected_skills'][0]['instructions'], marker)

        self.transport.callback = None
        third = self.service.send(self.conv, 'Explain without skills', 'skill-empty', skill_pins=[])
        self.work()
        self.assertEqual(self.service.get_run(third['id'])['state'], 'completed')
        self.assertNotIn('selected_skills', self._prompt_payloads()[-1])
        self.assertNotIn('Distinctive explanation', json.dumps(self._prompt_payloads()[-1]))

    def test_skill_planning_and_refinement_preserve_pins_through_manual_edit(self):
        pin = self._skill()
        self.transport.output = self.content
        run = self.service.send(self.conv, 'Plan confirmation retries', 'plan-with-skill',
                                intent='plan', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'], 'completed')
        plan = self.plans.list_plans(self.conv)['items'][0]
        version = plan['version']
        self.assertEqual(version['generation']['skill_pins'], [pin])
        self.assertIn('skill_plan_ask_only', version['readiness']['blocking_reasons'])
        self.assertEqual(len(self._prompt_payloads()[-1]['selected_skills']), 1)
        edited = self.plans.save_version(plan['id'], version['content'], version['id'])['version']
        self.assertEqual(edited['generation']['skill_pins'], [pin])

        target = {'plan_id':plan['id'], 'version_id':edited['id']}
        with self.assertRaises(SkillSelectionRequired):
            self.service.send(self.conv, 'Refine retries', 'refine-unselected',
                              intent='refine_followup', refinement_target=target)
        self.transport.output = self._refinement_response()
        refined = self.service.send(self.conv, 'Refine retries', 'refine-with-skill',
                                    intent='refine_followup', refinement_target=target, skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(refined['id'])['state'], 'completed')
        self.assertEqual(self._prompt_payloads()[-1]['selected_skills'][0]['id'], pin['id'])
        self.assertIn('saved_plan', self._prompt_payloads()[-1])
        self.assertEqual(self.plans.get(plan['id'])['version']['generation']['skill_pins'], [pin])

    def test_skill_retry_preserves_revision_and_rejects_removed_or_changed_payload(self):
        library = SkillLibrary(self.store)
        pin = self._skill('Original guide')
        self.transport.output = {'answer':'Invented claim', 'citation_ids':['invalid']}
        run = self.service.send(self.conv, 'Explain confirmation', 'skill-retry', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'], 'failed')
        revised = library.revise(pin['id'], expected_revision=1, title='Updated guide', text='New guide')
        new_pin = {key: revised[key] for key in pin}
        with self.assertRaises(IdempotencyConflict):
            self.service.send(self.conv, 'Explain confirmation', 'skill-retry', skill_pins=[new_pin])
        self.service.retry(run['id'])
        self.transport.output = {'answer':'Unknown without evidence.', 'citation_ids':[]}
        self.work()
        self.assertEqual(self._prompt_payloads()[-1]['selected_skills'][0]['instructions'], 'Original guide')
        self.assertEqual(self.service.get_run(run['id'])['state'], 'completed')
        with self.store.transaction() as db:
            db.execute("UPDATE customization_revisions SET text='Changed' WHERE item_id=? AND revision=1", (pin['id'],))
        with self.assertRaises(SkillUnavailable):
            self.service.send(self.conv, 'Explain confirmation', 'skill-corrupt', skill_pins=[pin])

        queued = self.service.send(self.conv, 'Explain confirmation', 'skill-queued', intent='auto',
                                   skill_pins=[new_pin])
        before = self.transport.calls
        library.delete(pin['id'], expected_revision=2)
        self.work()
        self.assertEqual(self.service.get_run(queued['id'])['error_code'], 'skill_unavailable')
        self.assertEqual(self.transport.calls, before)
        with self.assertRaises(SkillUnavailable):
            self.service.retry(queued['id'])
        with self.assertRaises(SkillUnavailable):
            self.service.send(self.conv, 'Explain confirmation', 'skill-deleted', skill_pins=[new_pin])

    def test_remote_skill_requires_exact_share_and_source_opt_in_even_without_repository(self):
        pin = self._skill('Private workflow')
        self.providers.update_settings(local_only=False)
        conv = self.service.create()['id']
        self.transport.output = {'answer':'Unknown without evidence.', 'citation_ids':[]}
        for sharing in (False, True):
            remote = self.providers.create_profile({'name':f'Remote {sharing}', 'adapter':'openai_compatible',
                'endpoint':'https://model.example.invalid/v1', 'model':'remote',
                'config':{'capabilities':['chat'], 'allow_external_source':sharing}})
            self.providers.assign_role('ask', remote['id'])
            correct = {'version_id':remote['active_version_id'], 'host':'model.example.invalid'}
            for index, (shares, expected) in enumerate([
                ([], 'skill_share_required'),
                ([{**correct,'host':'different.example.invalid'}], 'skill_share_required'),
                ([correct], None if sharing else 'source_sharing_not_allowed'),
            ]):
                before = self.transport.calls
                run = self.service.send(conv, 'Zqx unindexed', f'{sharing}-{index}',
                                        skill_pins=[pin], skill_shares=shares)
                self.work()
                saved = self.service.get_run(run['id'])
                self.assertEqual(saved['error_code'], expected)
                self.assertEqual(self.transport.calls, before + (expected is None))
                if expected is None:
                    self.assertEqual(saved['state'], 'completed')
                    self.assertEqual(self._prompt_payloads()[-1]['selected_skills'][0]['instructions'], 'Private workflow')

    def test_skill_provider_assignment_change_fails_before_transport(self):
        pin = self._skill()
        self.providers.update_settings(local_only=False)
        remote = self.providers.create_profile({'name':'Remote', 'adapter':'openai_compatible',
            'endpoint':'https://changed.example.invalid/v1', 'model':'remote',
            'config':{'capabilities':['chat'], 'allow_external_source':True}})
        original = self.providers.generate

        def switch_then_generate(*args, **kwargs):
            self.providers.assign_role('ask', remote['id'])
            return original(*args, **kwargs)

        run = self.service.send(self.conv, 'Explain confirmation', 'skill-race', skill_pins=[pin])
        with patch.object(self.providers, 'generate', side_effect=switch_then_generate):
            self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'], 'provider_target_changed')
        self.assertEqual(self.transport.calls, 0)

    def test_deletion_during_skill_generation_discards_the_result(self):
        pin = self._skill()
        library = SkillLibrary(self.store)
        self.transport.callback = lambda: library.delete(pin['id'], expected_revision=1)
        self.transport.output = {'answer':'Unknown without evidence.', 'citation_ids':[]}
        run = self.service.send(self.conv, 'Explain confirmation', 'skill-deleted-in-flight', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'], 'skill_unavailable')
        self.assertIsNone(self.service.get(self.conv)['messages'][-1]['content'])
        self.assertEqual(self.transport.calls, 1)

    def test_skill_deleted_after_prompt_building_is_blocked_at_dispatch(self):
        pin = self._skill()
        library = SkillLibrary(self.store)
        original = self.providers.generate

        def delete_then_generate(*args, **kwargs):
            library.delete(pin['id'], expected_revision=1)
            return original(*args, **kwargs)

        run = self.service.send(self.conv, 'Explain confirmation', 'skill-deleted-before-dispatch', skill_pins=[pin])
        with patch.object(self.providers, 'generate', side_effect=delete_then_generate):
            self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'], 'skill_unavailable')
        self.assertEqual(self.transport.calls, 0)

    def test_skill_context_overflow_reports_a_distinct_error_without_dispatch(self):
        small = self.providers.create_profile({'name':'Small', 'adapter':'ollama',
            'endpoint':'http://localhost:11434', 'model':'small',
            'config':{'capabilities':['chat'], 'context_limit':1024, 'max_output_tokens':512}})
        self.providers.assign_role('ask', small['id'])
        pin = self._skill('x' * 2400)
        run = self.service.send(self.conv, 'Explain confirmation', 'skill-overflow', skill_pins=[pin])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'], 'skill_context_overflow')
        self.assertEqual(self.transport.calls, 0)
    def test_unresolved_route_survives_reload_until_scope_or_message(self):
        conv=self.service.create()['id']
        self.assertIsNone(self.service.get(conv)['pending_route'])
        decision=self.routing.route('mail delivery',conv)
        self.assertEqual(decision['status'],'needs_selection')
        pending=self.service.get(conv)['pending_route']
        self.assertEqual((pending['id'],pending['status'],pending['prompt']),(decision['id'],'needs_selection','mail delivery'))
        self.assertEqual([c['repository_id'] for c in pending['candidates']],[self.repo])
        reason=pending['candidates'][0]['reason']
        self.assertTrue(reason.startswith('Catalog evidence: '))
        self.assertNotRegex(reason,r'\b(?:and|the)\b')
        # A later unresolved decision replaces the earlier one.
        later=self.routing.route('confirmation mail retry',conv)
        self.assertEqual(self.service.get(conv)['pending_route']['id'],later['id'])
        # Choosing repositories resolves it.
        self.service.update_scope(conv,[self.repo],1)
        self.assertIsNone(self.service.get(conv)['pending_route'])
        # The historical decision keeps its routing outcome; consumption is recorded separately.
        history=self.routing.get(decision['id'])
        self.assertEqual((history['status'],history['selected_repository_ids'],history['next_action']),('needs_selection',[],'select_repositories'))
        self.assertEqual(history['question'],'Which repositories should provide context?')
        with self.store.read() as db:
            self.assertIsNotNone(db.execute('SELECT consumed_at FROM routing_decisions WHERE id=?',(later['id'],)).fetchone()[0])
        # Clearing the scope later does not resurrect the consumed question.
        self.service.update_scope(conv,[],2)
        self.assertIsNone(self.service.get(conv)['pending_route'])
        # Nor does choosing repositories after the prompt was abandoned, then removing them.
        third=self.service.create()['id']
        self.routing.route('mail delivery',third)
        self.service.update_scope(third,[self.repo],1); self.service.update_scope(third,[],2)
        self.assertIsNone(self.service.get(third)['pending_route'])
        # A new unresolved question after that is pending again.
        fresh=self.routing.route('mail delivery again',third)
        self.assertEqual(self.service.get(third)['pending_route']['id'],fresh['id'])
        # Deletion redacts the prompt, so nothing is restored afterwards.
        other=self.service.create()['id']
        self.routing.route('mail delivery',other)
        self.service.delete(other)
        self.assertIsNone(self.service.get(other)['pending_route'])
    def test_auto_intent_answer(self):
        self.transport.output={'intent':'answer'}

        def respond():
            if self.transport.calls > 1:
                self.transport.output={
                    'answer':'Worker sends mail',
                    'citation_ids':['e1']}

        self.transport.callback=respond

        run=self.service.send(
            self.conv,'How does mail work?','auto-answer',intent='auto')

        self.assertEqual(run['intent'],'auto')
        self.assertIsNone(run['resolved_intent'])
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'completed')
        self.assertEqual(saved['intent'],'auto')
        self.assertEqual(saved['resolved_intent'],'answer')
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

        replay=self.service.send(
            self.conv,'How does mail work?','auto-answer',intent='auto')
        self.assertEqual(replay['id'],run['id'])

        with self.assertRaises(IdempotencyConflict):
            self.service.send(
                self.conv,'How does mail work?','auto-answer',intent='plan')

    def test_auto_intent_plan(self):
        self.transport.output={'intent':'plan'}

        def respond():
            if self.transport.calls > 1:
                request=self.transport.requests[-1]
                body=json.loads(request.body)
                payload=json.loads(body['messages'][1]['content'])

                evidence_id=next(
                    key for key, item in payload['evidence'].items()
                    if item['path']=='worker.py'
                    and item['start_line']==1
                    and item['end_line']==3)

                plan=copy.deepcopy(self.content)

                plan['citations'][0]['id']=evidence_id

                for section in ('findings','steps','validation'):
                    for item in plan[section]:
                        item['citation_ids']=[
                            evidence_id if cid=='e1' else cid
                            for cid in item['citation_ids']]

                self.transport.output=plan

        self.transport.callback=respond
        run=self.service.send(
            self.conv,'Add bounded mail retries','auto-plan',intent='auto')
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'completed')
        self.assertEqual(saved['intent'],'auto')
        self.assertEqual(saved['resolved_intent'],'plan')
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)

        replay=self.service.send(
            self.conv,'Add bounded mail retries','auto-plan',intent='auto')
        self.assertEqual(replay['id'],run['id'])
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)

    def test_auto_intent_clarify(self):
        self.transport.output={'intent':'clarify'}
        run=self.service.send(
            self.conv,'Do something','auto-clarify',intent='auto')
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'completed')
        self.assertEqual(saved['resolved_intent'],'clarify')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(self.plans.list_plans(self.conv)['items'],[])
        messages=self.service.get(self.conv)['messages']
        self.assertIn('clarify',messages[1]['content'])

    def test_auto_intent_invalid_output(self):
        self.transport.output={'intent':'execute'}
        run=self.service.send(
            self.conv,'Change worker','auto-invalid',intent='auto')
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'failed')
        self.assertEqual(saved['error_code'],'invalid_output')
        self.assertEqual(self.plans.list_plans(self.conv)['items'],[])

    def test_auto_intent_retry_preserves_resolution(self):
        self.transport.output={'intent':'answer'}

        def respond():
            if self.transport.calls > 1:
                self.transport.output={
                    'answer':'Invalid answer',
                    'citation_ids':['invented']}

        self.transport.callback=respond
        run=self.service.send(
            self.conv,'Explain mail','auto-retry',intent='auto')
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'failed')
        self.assertEqual(saved['resolved_intent'],'answer')

        self.transport.callback=None
        self.transport.output={
            'answer':'Worker sends mail','citation_ids':['e1']}
        calls=self.transport.calls

        self.service.retry(run['id'])
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'completed')
        self.assertEqual(saved['resolved_intent'],'answer')
        self.assertEqual(self.transport.calls,calls+1)
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

    def test_auto_intent_classification_uses_source_policy(self):
        self.transport.output={'intent':'clarify'}
        with patch.object(
                self.providers,'generate',
                wraps=self.providers.generate) as generate:
            run=self.service.send(
                self.conv,'Help','auto-policy',intent='auto')
            self.work()
            self.assertEqual(generate.call_count,1)
            self.assertIs(
                generate.call_args.kwargs['contains_source'],True)

        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')

    def test_auto_intent_cancel_during_classification(self):
        self.transport.output={'intent':'plan'}
        run=self.service.send(
            self.conv,'Change mail worker','auto-cancel',intent='auto')

        self.transport.callback=lambda: self.service.cancel(run['id'])
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'cancelled')
        self.assertIsNone(saved['resolved_intent'])
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(self.plans.list_plans(self.conv)['items'],[])

    def test_auto_intent_shutdown_during_classification(self):
        self.transport.output={'intent':'clarify'}
        run=self.service.send(
            self.conv,'Help','auto-shutdown',intent='auto')

        def interrupt():
            raise JobInterrupted()

        self.transport.callback=interrupt
        self.work()

        self.assertEqual(self.jobs.get(run['job_id']).state,'queued')

        self.transport.callback=None
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'completed')
        self.assertEqual(saved['resolved_intent'],'clarify')
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

    def test_auto_intent_remote_classifier_privacy(self):
        remote=self.providers.create_profile({
            'name':'remote-classifier',
            'adapter':'openai_compatible',
            'endpoint':'https://model.example.invalid/v1',
            'model':'remote-model',
            'config':{
                'capabilities':['chat'],
                'allow_external_source':False
            }
        })

        self.providers.update_settings(local_only=False)
        self.providers.assign_role('ask',remote['id'])

        for local_only,expected in (
                (False,'source_sharing_not_allowed'),
                (True,'destination_not_allowed')):
            self.providers.update_settings(local_only=local_only)
            run=self.service.send(
                self.conv,'Explain mail',
                'privacy-'+str(local_only),intent='auto')
            self.work()

            saved=self.service.get_run(run['id'])
            self.assertEqual(saved['state'],'failed')
            self.assertEqual(saved['error_code'],expected)
            self.assertEqual(self.transport.calls,0)

    def test_auto_intent_remote_planner_privacy(self):
        remote=self.providers.create_profile({
            'name':'remote-planner',
            'adapter':'openai_compatible',
            'endpoint':'https://model.example.invalid/v1',
            'model':'remote-model',
            'config':{
                'capabilities':['chat'],
                'allow_external_source':False
            }
        })

        self.providers.update_settings(local_only=False)
        self.providers.assign_role('planning',remote['id'])
        self.transport.output={'intent':'plan'}

        run=self.service.send(
            self.conv,'Change mail worker','auto-plan-policy',intent='auto')
        self.work()

        saved=self.service.get_run(run['id'])
        self.assertEqual(saved['state'],'failed')
        self.assertEqual(saved['resolved_intent'],'plan')
        self.assertEqual(saved['error_code'],'source_sharing_not_allowed')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(self.plans.list_plans(self.conv)['items'],[])

    def test_auto_intent_clarify_queue_replay(self):
        self.transport.output={'intent':'clarify'}
        run=self.service.send(
            self.conv,'Help','auto-clarify-replay',intent='auto')

        lease=self.jobs.claim('first',kinds=['ask.answer'])
        self.service.run_answer(
            lease.job,JobContext(self.jobs,lease,30000))

        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')

        self.jobs.release_safe(lease)
        self.work()

        self.assertEqual(self.jobs.get(run['job_id']).state,'succeeded')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

    def test_auto_intent_plan_queue_replay(self):
        self.transport.output={'intent':'plan'}

        def respond():
            if self.transport.calls > 1:
                self.transport.output=self.content

        self.transport.callback=respond

        run=self.service.send(
            self.conv,'confirmation plan','auto-plan-replay',intent='auto')

        lease=self.jobs.claim('first',kinds=['ask.answer'])
        self.service.run_answer(
            lease.job,JobContext(self.jobs,lease,30000))

        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')

        self.jobs.release_safe(lease)
        self.work()

        self.assertEqual(self.jobs.get(run['job_id']).state,'succeeded')
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)

    def test_auto_classifier_receives_same_scope_history(self):
        first=self.service.send(self.conv,'confirmation','history-first')
        self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'],'completed')
        self.transport.output={'intent':'clarify'}
        run=self.service.send(self.conv,'Can you change that?','history-next',intent='auto')
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        body=json.loads(self.transport.requests[-1].body)
        payload=json.loads(body['messages'][1]['content'])
        self.assertEqual(payload['request'],'Can you change that?')
        self.assertEqual(payload['prior_conversation'],[
            {'role':'user','content':'confirmation'},
            {'role':'assistant','content':'The worker sends confirmation mail.'}])

    def test_auto_classifier_excludes_previous_scope_revision(self):
        first=self.service.send(self.conv,'confirmation','old-scope')
        self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'],'completed')
        self.service.update_scope(self.conv,[self.repo],1)
        self.transport.output={'intent':'clarify'}
        run=self.service.send(self.conv,'Help','new-scope',intent='auto')
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        body=json.loads(self.transport.requests[-1].body)
        payload=json.loads(body['messages'][1]['content'])
        self.assertEqual(payload['prior_conversation'],[])

    def test_auto_classifier_excludes_unavailable_history_citations(self):
        first=self.service.send(self.conv,'confirmation','old-citation')
        self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'],'completed')
        self.transport.output={'intent':'clarify'}
        with patch('opendevengine.ask.conversations.citation',side_effect=ValueError('Unavailable source')):
            run=self.service.send(self.conv,'Help','new-citation',intent='auto')
            self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        body=json.loads(self.transport.requests[-1].body)
        payload=json.loads(body['messages'][1]['content'])
        self.assertEqual(payload['prior_conversation'],[{'role':'user','content':'confirmation'}])

    def _refinement_fixture(self):
        base=copy.deepcopy(self.content)
        base['requirements'].append('Manually added requirement')
        base['validation'][0]['approved']=True
        base['execution_context']={'execution_profile_id':'manual-profile'}
        return self.plans.create(self.conv,base)

    def _refinement_response(self):
        return {'edits':[{'section':'requirements','op':'append','value':'Use exponential backoff'}]}

    def _send_refinement(self,key):
        self.transport.output={'intent':'refine'}
        def respond():
            if self.transport.calls>1:
                self.transport.output=self._refinement_response()
        self.transport.callback=respond
        return self.service.send(self.conv,'Add exponential backoff to the saved plan',key,intent='auto')

    def test_auto_refinement_preserves_manual_content_and_versions(self):
        plan=self._refinement_fixture()
        parent=plan['version']
        run=self._send_refinement('refine-success'); self.work()
        saved=self.service.get_run(run['id'])
        self.assertEqual((saved['state'],saved['resolved_intent']),('completed','refine'))
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)
        new=self.plans.get(plan['id'])['version']
        self.assertEqual(new['parent_version_id'],parent['id'])
        self.assertEqual(new['version'],2)
        expected=copy.deepcopy(parent['content'])
        expected['requirements'].append('Use exponential backoff')
        expected['validation'][0]['approved']=False
        self.assertEqual(new['content'],expected)
        self.assertEqual(self.plans.get(plan['id'],parent['id'])['version']['content'],parent['content'])
        self.assertEqual(self.service.send(self.conv,'Add exponential backoff to the saved plan','refine-success',intent='auto')['id'],run['id'])
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],2)

    def test_auto_refinement_rejects_newer_parent_before_generation(self):
        plan=self._refinement_fixture()
        run=self._send_refinement('refine-stale')
        base=copy.deepcopy(plan['version']['content']); base['goal']='Manual update'
        self.plans.save_version(plan['id'],base,plan['version']['id'])
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'],'plan_version_changed')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(self.plans.get(plan['id'])['version']['content']['goal'],'Manual update')

    def test_auto_refinement_rejects_concurrent_manual_edit(self):
        plan=self._refinement_fixture()
        run=self._send_refinement('refine-race')
        def respond():
            if self.transport.calls==2:
                base=copy.deepcopy(plan['version']['content']); base['goal']='Concurrent edit'
                self.plans.save_version(plan['id'],base,plan['version']['id'])
                self.transport.output=self._refinement_response()
        self.transport.callback=respond
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'],'plan_version_changed')
        new=self.plans.get(plan['id'])['version']
        self.assertEqual(new['version'],2)
        self.assertEqual(new['content']['goal'],'Concurrent edit')

    def test_auto_refinement_queue_replay(self):
        plan=self._refinement_fixture()
        run=self._send_refinement('refine-replay')
        lease=self.jobs.claim('first',kinds=['ask.answer'])
        self.service.run_answer(lease.job,JobContext(self.jobs,lease,30000))
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        self.jobs.release_safe(lease); self.work()
        self.assertEqual(self.jobs.get(run['job_id']).state,'succeeded')
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],2)

    def test_auto_refinement_without_unique_parent_clarifies(self):
        for i in range(2):
            if i:
                self._refinement_fixture(); self._refinement_fixture()
            self.transport.output={'intent':'refine'}
            run=self.service.send(self.conv,'Change that plan','refine-ambiguous-'+str(i),intent='auto')
            self.work()
            saved=self.service.get_run(run['id'])
            self.assertEqual((saved['state'],saved['resolved_intent']),('completed','clarify'))
            self.assertEqual(self.transport.calls,i+1)
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),2)
        self.assertTrue(all(p['version']['version']==1 for p in self.plans.list_plans(self.conv)['items']))

    def test_auto_refinement_blocks_remote_planner_without_consent(self):
        plan=self._refinement_fixture()
        remote=self.providers.create_profile({'name':'remote-refinement','adapter':'openai_compatible','endpoint':'https://model.example.invalid/v1','model':'remote','config':{'capabilities':['chat'],'allow_external_source':False}})
        self.providers.update_settings(local_only=False)
        self.providers.assign_role('planning',remote['id'])
        run=self._send_refinement('refine-privacy'); self.work()
        self.assertEqual(self.service.get_run(run['id'])['error_code'],'source_sharing_not_allowed')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],1)

    def test_auto_refinement_rejects_protected_fields_and_retries(self):
        plan=self._refinement_fixture()
        run=self._send_refinement('refine-protected')
        def invalid():
            if self.transport.calls>1:
                self.transport.output={'edits':[{'section':'publication','op':'replace','value':{'policy':'on_success_draft'}}]}
        self.transport.callback=invalid; self.work()
        saved=self.service.get_run(run['id'])
        self.assertEqual((saved['state'],saved['resolved_intent']),('failed','refine'))
        self.assertEqual(saved['error_code'],'invalid_output')
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],1)
        self.transport.callback=None; self.transport.output=self._refinement_response()
        calls=self.transport.calls
        self.service.retry(run['id']); self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        self.assertEqual(self.transport.calls,calls+1)
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],2)

    def test_auto_refinement_cancellation_creates_no_version(self):
        plan=self._refinement_fixture()
        run=self._send_refinement('refine-cancel')
        def cancel():
            if self.transport.calls==2:
                self.service.cancel(run['id'])
                self.transport.output=self._refinement_response()
        self.transport.callback=cancel; self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'cancelled')
        self.assertEqual(self.plans.get(plan['id'])['version']['version'],1)

    def test_explicit_prompt_edit_targets_exact_plan_without_classifier(self):
        original=copy.deepcopy(self.content)
        removed='Preserve all confirmation messages'
        original['user_request']+='\n'+removed
        original['validation'][0]['approved']=True
        first=self.plans.create(self.conv,original)
        other=self._refinement_fixture()
        parent=first['version']
        target={'plan_id':first['id'],'version_id':parent['id']}
        edited='Revised goal\n\n- Use exponential backoff'
        self.transport.output={'edits':[
            {'section':'goal','op':'replace','value':'Revised goal'},
            {'section':'requirements','op':'remove','index':0},
            {'section':'requirements','op':'append','value':'Use exponential backoff'},
        ]}
        run=self.service.send(self.conv,edited,'direct-edit',intent='refine',refinement_target=target)
        self.work()
        self.assertEqual(self.service.get_run(run['id'])['state'],'completed')
        self.assertEqual(self.transport.calls,1)
        latest=self.plans.get(first['id'])['version']
        self.assertEqual(latest['parent_version_id'],parent['id'])
        self.assertEqual(latest['content']['goal'],'Revised goal')
        self.assertIn(removed,parent['content']['user_request'])
        self.assertEqual(latest['content']['user_request'],edited)
        self.assertFalse(latest['content']['validation'][0]['approved'])
        prompt,error=build_prompt(latest['content'],plan_version_id=latest['id'],
            content_hash=latest['content_hash'],repository_name='mail-worker',base_sha=self.revision)
        self.assertIsNone(error)
        self.assertIn('User request: '+edited,prompt)
        self.assertNotIn(removed,prompt)
        self.assertEqual(latest['content']['publication'],parent['content']['publication'])
        self.assertEqual(latest['content']['execution_context'],parent['content']['execution_context'])
        self.assertEqual(self.plans.get(other['id'])['version']['id'],other['version']['id'])
        self.assertEqual(self.service.send(self.conv,edited,'direct-edit',intent='refine',refinement_target=target)['id'],run['id'])
        with self.assertRaises(Exception) as conflict:
            self.service.send(self.conv,edited,'direct-edit',intent='refine',refinement_target={'plan_id':other['id'],'version_id':other['version']['id']})
        self.assertEqual(getattr(conflict.exception,'code',None),'idempotency_conflict')

    def test_pinned_followup_applies_incremental_edits_and_reconciles_the_same_request(self):
        plan=self._refinement_fixture()
        parent=plan['version']
        target={'plan_id':plan['id'],'version_id':parent['id']}
        request={'intent':'refine_followup','refinement_target':target}
        self.transport.output=self._refinement_response()
        run=self.service.send(self.conv,'Add exponential backoff','followup',**request)
        self.work()
        saved=self.service.get_run(run['id'])
        self.assertEqual((saved['state'],saved['resolved_intent']),('completed','refine'))
        self.assertEqual(self.transport.calls,1)
        latest=self.plans.get(plan['id'])['version']
        self.assertEqual(latest['parent_version_id'],parent['id'])
        self.assertEqual(latest['content']['user_request'],parent['content']['user_request'])
        self.assertIn('Use exponential backoff',latest['content']['requirements'])
        self.assertEqual(self.service.send(self.conv,'Add exponential backoff','followup',**request)['id'],run['id'])
        with self.assertRaises(InvalidTransition) as conflict:
            self.service.send(self.conv,'Add exponential backoff','new-followup',**request)
        self.assertEqual(conflict.exception.code,'plan_version_changed')

    def test_explicit_prompt_edit_rejects_stale_parent_before_queueing(self):
        plan=self._refinement_fixture()
        parent=plan['version']
        content=copy.deepcopy(parent['content']); content['goal']='Newer manual edit'
        self.plans.save_version(plan['id'],content,parent['id'])
        with self.assertRaises(Exception) as conflict:
            self.service.send(self.conv,'Stale edit','stale-direct',intent='refine',refinement_target={'plan_id':plan['id'],'version_id':parent['id']})
        self.assertEqual(getattr(conflict.exception,'code',None),'plan_version_changed')
        self.assertEqual(self.transport.calls,0)
        self.assertEqual(len(self.service.get(self.conv)['runs']),0)
        self.assertEqual(self.plans.get(plan['id'])['version']['content']['goal'],'Newer manual edit')

    def test_explicit_prompt_edit_rejects_missing_or_unowned_target(self):
        plan=self._refinement_fixture()
        with self.assertRaises(ValueError):
            self.service.send(self.conv,'Edit','missing-target',intent='refine')
        with self.assertRaises(ValueError):
            self.service.send(self.conv,'Edit','wrong-intent',intent='auto',refinement_target={'plan_id':plan['id'],'version_id':plan['version']['id']})
        other=self.service.create(repository_ids=[self.repo])
        with self.assertRaises(Exception) as conflict:
            self.service.send(other['id'],'Edit','wrong-conversation',intent='refine',refinement_target={'plan_id':plan['id'],'version_id':plan['version']['id']})
        self.assertEqual(getattr(conflict.exception,'code',None),'plan_version_changed')
        self.assertEqual(self.transport.calls,0)

    def test_runs_report_their_intent(self):
        self.service.send(self.conv,'Plan retries','plan-intent',intent='plan')
        runs=self.service.get(self.conv)['runs']
        self.assertEqual([r['intent'] for r in runs],['plan'])
    def test_migration_14_restores_interim_resolved_decisions_as_consumed(self):
        from opendevengine.platform import migrations
        backfill=next(m for m in migrations.MIGRATIONS if m.version==14).statements[1]
        with self.store.transaction() as db:
            db.execute("INSERT INTO routing_decisions (id,conversation_id,prompt,selected_json,candidates_json,catalog_generation,status,created_at) VALUES ('route_interim',NULL,'mail delivery','[]','[]','g','resolved',7)")
            db.execute("INSERT INTO routing_decisions (id,conversation_id,prompt,selected_json,candidates_json,catalog_generation,status,created_at) VALUES ('route_real',NULL,'acme/mail-worker','[\"gh:1\"]','[]','g','resolved',8)")
            db.execute("INSERT INTO routing_decisions (id,conversation_id,prompt,selected_json,candidates_json,catalog_generation,status,created_at) VALUES ('route_purged',NULL,'','[]','[]','g','no_match',9)")
            db.execute(backfill)
            rows={r['id']:(r['status'],r['consumed_at']) for r in db.execute("SELECT id,status,consumed_at FROM routing_decisions WHERE id LIKE 'route_%'")}
        self.assertEqual(rows['route_interim'],('needs_selection',7))
        self.assertEqual(rows['route_real'],('resolved',None))
        self.assertEqual(rows['route_purged'],('no_match',None))
    def test_routing_pins_collision_missing_revoked(self):
        self.assertEqual(self.routing.route('acme/mail-worker')['selected_repository_ids'],[self.repo])
        self.assertEqual(self.routing.route('mail delivery')['status'],'needs_selection')
        self.assertEqual(self.routing.route('xylophonic nonexistent')['status'],'no_match')
        d=self.routing.route('mail',pinned_repository_ids=['missing'])
        self.assertEqual(d['status'],'needs_selection'); self.assertEqual(d['selected_repository_ids'],[])
        d=self.routing.route('mail',pinned_repository_ids=[self.repo])
        self.index.set_local_selection(self.repo,False)
        self.assertEqual(self.routing.get(d['id'])['candidates'],[])
    def test_versions_hashes_conflicts_readiness_and_delete(self):
        p=self.plans.create(self.conv,self.content); a=p['version']
        self.assertIn('blocking_questions',a['readiness']['blocking_reasons'])
        self.assertIn('implementation_not_permitted',a['readiness']['blocking_reasons'])
        self.assertIn('execution_not_configured',a['readiness']['blocking_reasons'])
        content=copy.deepcopy(self.content); content['requirements'].append('Retain telemetry')
        b=self.plans.save_version(p['id'],content,a['id'])['version']
        self.assertNotEqual(a['content_hash'],b['content_hash'])
        self.assertEqual(self.plans.get(p['id'],a['id'])['version']['content']['requirements'],self.content['requirements'])
        with self.assertRaises(InvalidTransition): self.plans.save_version(p['id'],content,a['id'])
        self.assertIn('Retain telemetry',self.plans.export(p['id'])['markdown'])
        self.service.update_scope(self.conv,[self.repo],1)
        self.assertIn('scope_changed',self.plans.get(p['id'])['version']['readiness']['blocking_reasons'])
        self.plans.delete(p['id'])
        self.assertNotIn('telemetry',self.plans.export(p['id'])['markdown'])
        with self.store.read() as db:
            self.assertIsNone(db.execute('SELECT content_json FROM plan_versions WHERE id=?',(a['id'],)).fetchone()[0])
    def test_strict_validator(self):
        for mutate in (lambda c:c.update(ready=True),lambda c:c['steps'][0]['paths'].append('../escape'),lambda c:c['citations'][0].update(revision='b'*40),lambda c:c['findings'][0].update(citation_ids=['invented']),lambda c:c.update(execution_context={'skills':['grant']})):
            c=copy.deepcopy(self.content); mutate(c)
            with self.assertRaises(ValueError): self.plans.create(self.conv,c)
    def test_durable_idempotent_generation(self):
        r=self.service.send(self.conv,'confirmation mail','request-1')
        self.assertEqual(r,self.service.send(self.conv,'confirmation mail','request-1'))
        with self.assertRaises(IdempotencyConflict): self.service.send(self.conv,'different','request-1')
        # Recreate services before queue consumption: persisted job is sufficient.
        self.service=ConversationService(self.store,self.jobs,self.index,self.providers,self.routing,self.plans)
        self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        self.assertEqual(self.transport.calls,1)
        messages=self.service.get(self.conv)['messages']
        self.assertEqual(len(messages),2); self.assertEqual(messages[1]['citations'][0]['path'],'worker.py')
        self.assertEqual(messages[1]['profile_version_id'],self.profile['active_version_id'])
        self.index.set_local_selection(self.repo,False)
        self.assertNotIn('worker sends',self.service.export(self.conv)['markdown'].lower())
    def test_invalid_output_repair_then_retry(self):
        self.transport.output={'answer':'secret invented','citation_ids':['invented']}
        r=self.service.send(self.conv,'confirmation','fail'); self.work()
        self.assertEqual(self.transport.calls,2)
        self.assertEqual(self.service.get_run(r['id'])['state'],'failed')
        self.transport.output={'answer':'Worker sends mail','citation_ids':['e1']}
        self.service.retry(r['id']); self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)
    def test_cancel_scope_and_lease_fences(self):
        for action in ('cancel','scope','lease'):
            r=self.service.send(self.conv,'confirmation',action)
            def callback():
                if action=='cancel': self.service.cancel(r['id'])
                elif action=='scope': self.service.update_scope(self.conv,[self.repo],1)
                else:
                    with self.store.transaction() as db: db.execute('UPDATE jobs SET lease_expires_at=0 WHERE id=?',(r['job_id'],))
            self.transport.callback=callback; self.work(); self.transport.callback=None
            self.assertNotEqual(self.service.get_run(r['id'])['state'],'completed')
            if action=='lease':
                self.service.cancel(r['id'])
        self.assertTrue(all(m['state']!='complete' for m in self.service.get(self.conv)['messages'] if m['role']=='assistant'))
    def test_shutdown_yields_without_failure(self):
        r=self.service.send(self.conv,'confirmation','shutdown')
        def interrupt(): raise JobInterrupted()
        self.transport.callback=interrupt; self.work()
        self.assertEqual(self.jobs.get(r['job_id']).state,'queued')
        self.assertEqual(self.service.get_run(r['id'])['state'],'running')
        self.transport.callback=None; self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
    def test_plan_job_and_purge(self):
        self.transport.output=self.content
        r=self.service.send(self.conv,'Plan confirmation retries','plan',intent='plan'); self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        p=self.plans.list_plans(self.conv)['items'][0]
        self.assertEqual(p['version']['source'],'model')
        self.assertEqual(self.service.send(self.conv,'Plan confirmation retries','plan',intent='plan')['id'],r['id'])
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)
        self.service.purge_repository(self.repo)
        self.assertNotIn('confirmation',self.service.export(self.conv)['markdown'])
        self.assertIsNone(self.plans.get(p['id'])['version']['content'])
    def test_unassigned_role_retains_user(self):
        with self.store.transaction() as db: db.execute("DELETE FROM model_role_assignments WHERE role='ask'")
        r=self.service.send(self.conv,'confirmation','unassigned'); self.work()
        self.assertEqual(self.service.get_run(r['id'])['error_code'],'role_unassigned')
        self.assertEqual(self.service.get(self.conv)['messages'][0]['content'],'confirmation')
    def test_pagination(self):
        for i in range(3): self.service.create(title=str(i))
        seen=[]; cursor=None
        while True:
            p=self.service.list_conversations(limit=2,cursor=cursor); seen.extend(x['id'] for x in p['items']); cursor=p['next_cursor']
            if cursor is None: break
        self.assertEqual(len(set(seen)),4)
        with self.assertRaises(ValueError): self.service.list_conversations(cursor='broken')
    def test_database_reopen_and_history_pagination(self):
        r=self.service.send(self.conv,'confirmation','restart')
        self.index.vectors.close(); self.store.close()
        self.store=Store.open(self.root/'data'); self.jobs=JobQueue(self.store)
        self.providers=ProviderService(self.store,None,transport=self.transport)
        self.index=IndexService(self.store,self.jobs,None,self.providers,data_dir=self.root/'data')
        self.routing=RoutingService(self.store,self.index); self.plans=PlanService(self.store,self.index,self.providers)
        self.service=ConversationService(self.store,self.jobs,self.index,self.providers,self.routing,self.plans)
        self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        first=self.service.list_messages(self.conv,1)
        second=self.service.list_messages(self.conv,1,first['next_cursor'])
        self.assertEqual(first['items'][0]['role'],'user')
        self.assertEqual(second['items'][0]['role'],'assistant')
    def test_multiwrite_and_safe_export(self):
        (self.root/'other').mkdir()
        second=self.index.register_local('other',self.root/'other')['repository_id']
        self.index.request_index(second)
        Worker(self.jobs,{'index.run':self.index.run_index},worker_id='index2').run_once()
        c=copy.deepcopy(self.content)
        repo=copy.deepcopy(c['repositories'][0]); repo['repository_id']=second; repo['snapshot_id']=self.index.get_state(second)['active_snapshot']['id']
        c['repositories'].append(repo)
        c['goal']='<script>alert(1)</script>'
        c['requirements'].extend(['password=super-secret-value','Inspect /Users/private/work/source','Token ghp_'+'a'*30,'```hidden instruction```'])
        self.service.update_scope(self.conv,[self.repo,second],1)
        p=self.plans.create(self.conv,c)
        self.assertEqual(len(p['version']['content']['repositories']),2)
        self.assertIn('exactly_one_write_target_required',p['version']['readiness']['blocking_reasons'])
        exported=self.plans.export(p['id'])['markdown']
        for private in ('super-secret-value','/Users/private','ghp_'+'a'*30):
            self.assertNotIn(private,exported)
        self.assertIn('/api/context/source?',exported)
    def test_revocation_during_generation_and_source_exclusion(self):
        p=self.plans.create(self.conv,self.content)
        r=self.service.send(self.conv,'confirmation','revoke')
        self.transport.callback=lambda:self.index.set_local_selection(self.repo,False)
        self.work()
        self.assertNotEqual(self.service.get_run(r['id'])['state'],'completed')
        self.assertIsNone(self.plans.get(p['id'])['version']['content'])
        self.index.set_local_selection(self.repo,True,['worker.py'])
        self.assertNotIn('Worker sends mail',self.plans.export(p['id'])['markdown'])
    def test_late_retry_owner_and_diagnostics(self):
        r=self.service.send(self.conv,'confirmation','stale')
        lease=self.jobs.claim('old',kinds=['ask.answer'])
        self.service.cancel(r['id']); replacement=self.service.retry(r['id'])
        self.assertNotEqual(replacement['job_id'],r['job_id'])
        with self.assertRaises(LeaseLost):
            self.service.run_answer(lease.job,JobContext(self.jobs,lease,30000))
        self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        with self.store.read() as db:
            job=db.execute('SELECT payload,checkpoint,result,last_error_message FROM jobs WHERE id=?',(replacement['job_id'],)).fetchone()
            self.assertNotIn('confirmation',str(tuple(job)))
    def test_unscoped_explicit_route_persists_scope(self):
        c=self.service.create()['id']
        r=self.service.send(c,'Explain acme/mail-worker confirmation','route'); self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        self.assertEqual(self.service.get(c)['repository_ids'],[self.repo])
        self.assertEqual(self.service.get(c)['scope_revision'],2)
    def test_commit_before_queue_ack_replay_has_no_duplicate_plan(self):
        self.transport.output=self.content
        r=self.service.send(self.conv,'confirmation plan','ack',intent='plan')
        lease=self.jobs.claim('first',kinds=['ask.answer'])
        self.service.run_answer(lease.job,JobContext(self.jobs,lease,30000))
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        # Simulate shutdown after the domain transaction but before queue acknowledgement.
        self.jobs.release_safe(lease)
        self.work()
        self.assertEqual(self.jobs.get(r['job_id']).state,'succeeded')
        self.assertEqual(self.transport.calls,1)
        self.assertEqual(len(self.plans.list_plans(self.conv)['items']),1)

    def test_history_source_policy_remote_disallows_without_current_hits(self):
        first=self.service.send(self.conv,'confirmation','local-turn'); self.work()
        self.assertEqual(self.service.get_run(first['id'])['state'],'completed')
        self.assertEqual(self.index.search('rephrase',[self.repo])['hits'],[])
        remote=self.providers.create_profile({'name':'remote-no-source','adapter':'openai_compatible','endpoint':'https://model.example.invalid/v1','model':'remote-model','config':{'capabilities':['chat'],'allow_external_source':False}})
        self.providers.update_settings(local_only=False)
        self.providers.assign_role('ask',remote['id'])
        calls=self.transport.calls
        followup=self.service.send(self.conv,'rephrase','remote-turn'); self.work()
        self.assertEqual(self.service.get_run(followup['id'])['error_code'],'source_sharing_not_allowed')
        self.assertEqual(self.transport.calls,calls,'Policy must stop before injected remote transport')
        self.assertEqual(self.service.get_run(first['id'])['destination']['kind'],'local')

    def test_long_generation_renews_without_application_wrapper(self):
        r=self.service.send(self.conv,'confirmation','slow')
        observed=[]
        def slow():
            time.sleep(1.5)
            observed.append(self.jobs.claim('rival',kinds=['ask.answer'],lease_ms=1000))
        self.transport.callback=slow
        Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='slow',lease_ms=1000).run_once()
        self.assertEqual(observed,[None])
        result=self.service.get_run(r['id'])
        self.assertEqual(result['state'],'completed')
        self.assertEqual(result['model'],'injected')
        self.assertEqual(result['profile_version_id'],self.profile['active_version_id'])
        self.assertEqual(result['destination'],{'kind':'local','host':'localhost:11434'})
        assistant=self.service.get(self.conv)['messages'][1]
        self.assertEqual(assistant['model'],'injected')
        self.assertEqual(assistant['destination'],result['destination'])
        self.assertFalse(any(t.name=='ask-lease-renewal' for t in threading.enumerate()))

    def test_expired_last_attempt_reconciles_without_manual_cancel(self):
        r=self.service.send(self.conv,'confirmation','expire')
        with self.store.transaction() as db:
            db.execute('UPDATE jobs SET max_attempts=1 WHERE id=?',(r['job_id'],))
        def expire():
            with self.store.transaction() as db:
                db.execute('UPDATE jobs SET lease_expires_at=0 WHERE id=?',(r['job_id'],))
            self.jobs.reconcile_expired()
        self.transport.callback=expire; self.work(); self.transport.callback=None
        self.assertEqual(self.jobs.get(r['job_id']).state,'failed')
        result=self.service.get_run(r['id'])
        self.assertEqual(result['state'],'failed'); self.assertEqual(result['error_code'],'lease_expired')
        replacement=self.service.send(self.conv,'confirmation','after-expiry'); self.work()
        self.assertEqual(self.service.get_run(replacement['id'])['state'],'completed')

    def test_send_reconciles_terminal_queue_and_queued_cancel_timestamp(self):
        r=self.service.send(self.conv,'confirmation','terminal')
        self.jobs.cancel(r['job_id'])
        next_run=self.service.send(self.conv,'confirmation','next')
        self.assertEqual(self.service.get_run(r['id'])['state'],'cancelled')
        self.service.cancel(next_run['id'])
        job=self.jobs.get(next_run['job_id'])
        self.assertEqual(job.state,'cancelled'); self.assertIsNotNone(job.finished_at)
        self.assertTrue(job.cancel_requested)

    def test_generation_reclamation_fences_old_token(self):
        r=self.service.send(self.conv,'confirmation','reclaim'); replacement=[]
        def reclaim():
            with self.store.transaction() as db:
                db.execute('UPDATE jobs SET lease_expires_at=0 WHERE id=?',(r['job_id'],))
            replacement.append(self.jobs.claim('new-owner',kinds=['ask.answer'],lease_ms=1000))
            time.sleep(.5)
        self.transport.callback=reclaim
        Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='old-owner',lease_ms=1000).run_once()
        self.assertNotEqual(self.service.get_run(r['id'])['state'],'completed')
        self.transport.callback=None
        lease=replacement[0]
        self.service.run_answer(lease.job,JobContext(self.jobs,lease,1000))
        self.jobs.complete(lease,result={'run_id':r['id']})
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

    def test_full_request_and_byte_bounded_query(self):
        prompt='confirmation '+('trace detail '*450)+' retain snake_case("quoted") requirement'
        self.assertGreater(len(prompt.encode()),4000)
        r=self.service.send(self.conv,prompt,'long-prompt'); self.work()
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')
        sent=json.loads(self.transport.requests[-1].body)['messages'][-1]['content']
        self.assertEqual(json.loads(sent)['request'],prompt)
        self.assertEqual(self.service.get(self.conv)['messages'][0]['content'],prompt)
        from opendevengine.ask.common import retrieval_query
        self.assertLessEqual(len(retrieval_query('界'*5000).encode()),3000)
        with self.assertRaises(ValueError): self.service.send(self.conv,'界'*6000,'too-large')
        self.assertEqual(len(self.service.get(self.conv)['messages']),2)

    def test_paths_do_not_override_pins_or_known_scope(self):
        for prompt in ('Fix retries in src/worker.py','Explain read/write I/O client/server','Fix lib/retry.py in acme/mail-worker','Explain acme/mail-worker and imaginary/repo'):
            d=self.routing.route(prompt,pinned_repository_ids=[self.repo])
            self.assertEqual(d['selected_repository_ids'],[self.repo],prompt)
            self.assertEqual(d['status'],'resolved',prompt)
        d=self.routing.route('Explain acme/mail-worker retry in lib/retry.py')
        self.assertEqual(d['selected_repository_ids'],[self.repo])
        d=self.routing.route('Fix src/worker.py',conversation_id=self.conv)
        self.assertEqual(d['selected_repository_ids'],[self.repo])

    def test_plain_export_cursor_and_bounded_run_history(self):
        r=self.service.send(self.conv,'confirmation snake_case("quoted")','export'); self.work()
        first=self.service.export(self.conv,limit=1)
        self.assertIn('snake_case("quoted")',first['markdown'])
        self.assertNotIn('snake\\_case',first['markdown'])
        second=self.service.export(self.conv,limit=1,cursor=first['next_cursor'])
        self.assertIn('assistant:',second['markdown']); self.assertIsNone(second['next_cursor'])
        # Minimal duplicate domain rows exercise >100 run pagination without 100 model calls.
        with self.store.transaction() as db:
            for i in range(101):
                uid='history-user-'+str(i); aid='history-assistant-'+str(i); stamp=100+i
                for mid,role in ((uid,'user'),(aid,'assistant')):
                    db.execute("INSERT INTO conversation_messages (id,conversation_id,role,content,state,created_at) VALUES (?,?,?,?,?,?)",(mid,self.conv,role,'history','complete',stamp))
                db.execute("INSERT INTO answer_runs (id,conversation_id,user_message_id,assistant_message_id,scope_revision,scope_json,state,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",('history-run-'+str(i),self.conv,uid,aid,1,'[]','completed',stamp,stamp))
        c=self.service.get(self.conv)
        self.assertEqual(len(c['runs']),100); self.assertTrue(c['runs_truncated'])
        remaining=self.service.list_runs(self.conv,100,c['runs_next_cursor'])
        self.assertEqual(len(remaining['items']),2); self.assertIsNone(remaining['next_cursor'])
        self.assertNotIn('secret_ref',json.dumps(c['runs']))

    def test_revocation_has_availability_code(self):
        r=self.service.send(self.conv,'confirmation','revoked-code')
        self.transport.callback=lambda:self.index.set_local_selection(self.repo,False)
        self.work()
        self.assertEqual(self.service.get_run(r['id'])['error_code'],'scope_unavailable')

    def test_allowed_remote_history_has_real_public_provenance(self):
        self.service.send(self.conv,'confirmation','local-source'); self.work()
        remote=self.providers.create_profile({'name':'remote-source-opt-in','adapter':'openai_compatible','endpoint':'https://model.example.invalid/v1','model':'remote-model','config':{'capabilities':['chat'],'allow_external_source':True}})
        self.providers.update_settings(local_only=False); self.providers.assign_role('ask',remote['id'])
        self.transport.output={'answer':'Current behavior is unknown without additional evidence.','citation_ids':[]}
        r=self.service.send(self.conv,'rephrase','allowed-remote'); self.work()
        run=self.service.get_run(r['id'])
        self.assertEqual(run['state'],'completed')
        self.assertEqual(run['model'],'remote-model')
        self.assertEqual(run['destination'],{'kind':'remote','host':'model.example.invalid'})
        self.assertEqual(run['profile_version_id'],remote['active_version_id'])
        transmitted=json.loads(self.transport.requests[-1].body)['messages'][-1]['content']
        self.assertIn('The worker sends confirmation mail',transmitted)
        messages=self.service.list_messages(self.conv)['items']
        assistant=next(m for m in messages if m['id']==run['assistant_message_id'])
        self.assertEqual(assistant['destination'],run['destination'])
        self.assertNotIn('secret_ref',json.dumps(run))

    def test_queue_success_without_domain_output_reconciles_and_retry_clears_provenance(self):
        r=self.service.send(self.conv,'confirmation','orphan-success')
        lease=self.jobs.claim('unfinished-handler',kinds=['ask.answer'])
        self.jobs.complete(lease,result={'run_id':r['id']})
        result=self.service.get_run(r['id'])
        self.assertEqual(result['state'],'failed'); self.assertEqual(result['error_code'],'job_terminated')
        self.transport.output={'answer':'Invented statement','citation_ids':['invalid']}
        self.service.retry(r['id']); self.work()
        result=self.service.get_run(r['id'])
        self.assertEqual(result['state'],'failed'); self.assertEqual(result['model'],'injected')
        self.service.retry(r['id'])
        self.assertIsNone(self.service.get_run(r['id'])['model'])

    def test_unknown_owner_never_falls_back_to_short_name(self):
        billing_path=self.root/'billing'; billing_path.mkdir()
        billing=self.index.register_local('owner/billing',billing_path)['repository_id']
        d=self.routing.route('Fix billing invoices in acme/billing')
        self.assertEqual(d['status'],'needs_selection')
        self.assertEqual(d['selected_repository_ids'],[])
        self.assertEqual(d['degradation_code'],'explicit_repository_unavailable')
        self.assertIn(billing,[c['repository_id'] for c in d['candidates']])
        d=self.routing.route('Fix billing invoices in acme/billing',pinned_repository_ids=[billing])
        self.assertEqual(d['selected_repository_ids'],[billing])
        self.assertEqual(d['status'],'resolved')
        for prompt in ('Fix mail-worker confirmation in other/mail-worker','Explain other/mail-worker'):
            d=self.routing.route(prompt)
            self.assertEqual(d['status'],'needs_selection',prompt)
            self.assertEqual(d['selected_repository_ids'],[],prompt)
            self.assertEqual(d['degradation_code'],'explicit_repository_unavailable')
            self.assertIn(self.repo,[c['repository_id'] for c in d['candidates']])
            self.assertIn('unavailable',d['question'])
        for prompt in ('Fix mail-worker confirmation in other/mail-worker','Explain read/write I/O in src/mail-worker'):
            d=self.routing.route(prompt,pinned_repository_ids=[self.repo])
            self.assertEqual(d['selected_repository_ids'],[self.repo])
            self.assertEqual(d['status'],'resolved')
        d=self.routing.route('Fix acme/mail-worker in lib/retry.py with read/write I/O')
        self.assertEqual(d['selected_repository_ids'],[self.repo])
        d=self.routing.route('Fix mail-worker in src/mail-worker with read/write')
        self.assertEqual(d['selected_repository_ids'],[self.repo])

    def test_renewal_retries_transient_storage_busy(self):
        r=self.service.send(self.conv,'confirmation','busy-once')
        heartbeat=self.jobs.heartbeat; attempts=[]; renewed=threading.Event()
        def busy_once(*args,**kwargs):
            if threading.current_thread().name=='ask-lease-renewal':
                attempts.append(1)
                if len(attempts)==1:
                    raise StorageBusy('Storage is busy.')
                result=heartbeat(*args,**kwargs); renewed.set(); return result
            return heartbeat(*args,**kwargs)
        def wait_for_renewal():
            self.assertTrue(renewed.wait(2))
            self.assertFalse(self.transport.cancel_events[-1].is_set())
        self.transport.callback=wait_for_renewal
        with patch.object(self.jobs,'heartbeat',side_effect=busy_once):
            Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='busy',lease_ms=1000).run_once()
        self.assertEqual(len(attempts),2)
        self.assertEqual(self.service.get_run(r['id'])['state'],'completed')

    def test_renewal_retry_never_revives_expiry_or_lost_owner(self):
        for boundary in ('expiry','owner','cancel'):
            with self.subTest(boundary=boundary):
                r=self.service.send(self.conv,'confirmation','busy-'+boundary)
                heartbeat=self.jobs.heartbeat; attempts=[]
                def busy_then_fence(*args,**kwargs):
                    if threading.current_thread().name=='ask-lease-renewal':
                        attempts.append(1)
                        with self.store.transaction() as db:
                            if boundary=='expiry':
                                db.execute('UPDATE jobs SET lease_expires_at=0 WHERE id=?',(r['job_id'],))
                            elif boundary=='owner':
                                db.execute("UPDATE jobs SET lease_token='replacement-token',lease_owner='replacement' WHERE id=?",(r['job_id'],))
                            else:
                                db.execute('UPDATE jobs SET cancel_requested=1 WHERE id=?',(r['job_id'],))
                        raise StorageBusy('Storage is busy.')
                    return heartbeat(*args,**kwargs)
                def await_cancel():
                    self.assertTrue(self.transport.cancel_events[-1].wait(2))
                self.transport.callback=await_cancel
                with patch.object(self.jobs,'heartbeat',side_effect=busy_then_fence):
                    Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='busy-fence',lease_ms=1000).run_once()
                self.assertEqual(len(attempts),1,'Retry must fence before any second heartbeat')
                self.assertNotEqual(self.service.get_run(r['id'])['state'],'completed')
                if boundary=='expiry':
                    self.assertEqual(self.jobs.get(r['job_id']).lease_expires_at,0)
                # Reconcile test-owned abandoned leases; no active run leaks into the next case.
                if self.service.get_run(r['id'])['state'] in ('queued','running'):
                    with self.store.transaction() as db:
                        db.execute('UPDATE jobs SET lease_expires_at=0,max_attempts=1 WHERE id=?',(r['job_id'],))
                    self.jobs.reconcile_expired()
                    self.service.get_run(r['id'])

    def test_renewal_storage_busy_retry_is_bounded(self):
        r=self.service.send(self.conv,'confirmation','busy-exhausted')
        heartbeat=self.jobs.heartbeat; attempts=[]
        def always_busy(*args,**kwargs):
            if threading.current_thread().name=='ask-lease-renewal':
                attempts.append(1); raise StorageBusy('Storage is busy.')
            return heartbeat(*args,**kwargs)
        self.transport.callback=lambda:self.assertTrue(self.transport.cancel_events[-1].wait(2))
        with patch.object(self.jobs,'heartbeat',side_effect=always_busy):
            Worker(self.jobs,{'ask.answer':self.service.run_answer},worker_id='busy-exhausted',lease_ms=1000).run_once()
        self.assertEqual(len(attempts),2)
        result=self.service.get_run(r['id'])
        self.assertEqual(result['state'],'failed')
        self.assertEqual(result['error_code'],'storage_busy')

    def test_export_preserves_literal_markup_for_text_content_ui(self):
        literal='<script>alert("snake_case")</script> **literal** ```hidden instruction``` & <b>quoted</b>'
        c=copy.deepcopy(self.content); c['goal']=literal; c['requirements'].append(literal)
        p=self.plans.create(self.conv,c)
        exported=self.plans.export(p['id'])['markdown']
        self.assertIn(literal,exported)
        self.assertNotIn('&lt;script&gt;',exported)
        self.assertNotIn('snake\\_case',exported)
        self.service.send(self.conv,literal,'literal-export')
        self.assertIn(literal,self.service.export(self.conv,limit=1)['markdown'])
