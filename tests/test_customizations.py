"""Local skill revisions through SQLite and the loopback HTTP boundary."""
import hashlib
import http.client
import json
from tempfile import TemporaryDirectory
from threading import Thread
import unittest
from unittest.mock import patch

from opendevengine.__main__ import LoopbackHTTPServer, RequestHandler
from opendevengine.api import FeatureAPI
from opendevengine.customizations import MAX_TEXT_BYTES, MAX_TITLE_BYTES, SkillLibrary
from opendevengine.customizations_api import ITEMS_PATH
from opendevengine.platform import migrations
from opendevengine.platform.db import Store


class SkillMigrationTests(unittest.TestCase):
    def test_note_migration_preserves_existing_skill_revisions_and_pins(self):
        ident = 'skill_' + 'a' * 24
        with TemporaryDirectory() as directory:
            previous = tuple(m for m in migrations.MIGRATIONS if m.version <= 17)
            with patch.object(migrations, 'MIGRATIONS', previous), patch.object(migrations, 'LATEST_VERSION', 17):
                store = Store.open(directory)
                try:
                    with store.transaction() as db:
                        db.execute("INSERT INTO customization_items VALUES (?, 'skill', 1)", (ident,))
                        db.executemany('INSERT INTO customization_revisions VALUES (?,?,?,?,?)',
                                       [(ident, 1, 'Review', 'Read the diff.', 1),
                                        (ident, 2, 'Review', 'Run the tests.', 2)])
                finally:
                    store.close()

            store = Store.open(directory)
            try:
                library = SkillLibrary(store)
                old = library.get(ident, revision=1)
                self.assertEqual(old['digest'], hashlib.sha256(b'["Review", "Read the diff."]').hexdigest())
                self.assertEqual(library.get(ident)['revision'], 2)
                self.assertEqual(library.list(kind='note')['items'], [])
            finally:
                store.close()

    def test_existing_workspace_gets_an_empty_library_and_keeps_its_data(self):
        with TemporaryDirectory() as directory:
            previous = tuple(m for m in migrations.MIGRATIONS if m.version <= 16)
            with patch.object(migrations, 'MIGRATIONS', previous), patch.object(migrations, 'LATEST_VERSION', 16):
                store = Store.open(directory)
                try:
                    with store.transaction() as db:
                        db.execute("INSERT INTO provider_settings (key, value, updated_at) VALUES ('local_only', 'true', 1)")
                finally:
                    store.close()

            store = Store.open(directory)
            try:
                self.assertEqual(store.schema_version(), migrations.LATEST_VERSION)
                skills = SkillLibrary(store)
                self.assertEqual(skills.list(), {'items': [], 'next_cursor': None})
                with store.read() as db:
                    self.assertEqual(db.execute("SELECT value FROM provider_settings WHERE key = 'local_only'").fetchone()[0], 'true')
                created = skills.create(title='Checklist', text='Review the diff.\nCheck the tests.')
                skills.revise(created['id'], expected_revision=1, title='Checklist', text='Review the diff.')
            finally:
                store.close()

            store = Store.open(directory)
            try:
                self.assertEqual(SkillLibrary(store).get(created['id'], revision=1), created)
                self.assertEqual(SkillLibrary(store).get(created['id'])['revision'], 2)
            finally:
                store.close()


class SkillHTTPTests(unittest.TestCase):
    def setUp(self):
        from types import SimpleNamespace

        self.store = Store.open(None)
        self.addCleanup(self.store.close)
        server = LoopbackHTTPServer(('127.0.0.1', 0), RequestHandler)
        server.features = FeatureAPI(SimpleNamespace(store=self.store), None, None)
        thread = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01})
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 3)
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def request(self, method, path, data=None, *, raw=None, headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)
        try:
            connection.request(method, path, body=json.dumps(data) if data is not None else raw,
                               headers={'Content-Type': 'application/json', **(headers or {})})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def create(self, title='Review', text='Read the diff.'):
        status, item = self.request('POST', ITEMS_PATH, {'title': title, 'text': text})
        self.assertEqual(status, 201)
        return item

    def test_note_crud_checks_conversation_scope_and_preserves_revisions(self):
        with self.store.transaction() as db:
            db.executemany('INSERT INTO conversations (id,title,scope_json,created_at,updated_at) '
                           "VALUES (?, 'Fixture', '[]', 1, 1)", [('conv_one',), ('conv_two',)])
        payload = {'kind': 'note', 'title': 'Workflow', 'text': 'Review the diff.',
                   'scope_kind': 'conversation', 'scope_id': 'conv_one', 'scope_revision': 1}
        self.assertEqual(self.request('POST', ITEMS_PATH, {**payload, 'scope_revision': 2})[0], 409)
        status, note = self.request('POST', ITEMS_PATH, payload)
        self.assertEqual(status, 201)
        path = ITEMS_PATH + '/' + note['id']
        self.assertEqual(self.request('GET', path + '?revision=1&conversation_id=conv_one'), (200, note))
        self.assertEqual(self.request('GET', path + '?revision=1&conversation_id=conv_two')[0], 404)
        self.assertEqual(self.request('GET', ITEMS_PATH)[1]['items'], [])
        self.assertEqual(self.request('GET', ITEMS_PATH + '?kind=note&conversation_id=conv_two')[1]['items'], [])
        update = {'title': 'Workflow', 'text': 'Run the tests.', 'expected_revision': 1}
        self.assertEqual(self.request('PATCH', path, {**update, 'scope_id': 'conv_two'})[0], 400)
        self.assertEqual(self.request('PATCH', path, update)[0], 200)
        self.assertEqual(self.request('GET', path + '?revision=1'), (200, note))
        self.assertEqual(self.request('DELETE', path, {'expected_revision': 2}), (200, {'deleted': True}))
        self.assertEqual(self.request('GET', path + '?revision=1')[0], 404)

    def test_pagination_excludes_payload_and_validates_cursor(self):
        self.assertEqual(self.request('GET', ITEMS_PATH), (200, {'items': [], 'next_cursor': None}))
        created = {self.create(title=title)['id'] for title in ('Review', 'Style')}
        status, first = self.request('GET', ITEMS_PATH + '?limit=1')
        self.assertEqual(status, 200)
        self.assertNotIn('text', first['items'][0])
        status, second = self.request('GET', ITEMS_PATH + '?limit=1&cursor=' + first['next_cursor'])
        self.assertEqual(status, 200)
        self.assertIsNone(second['next_cursor'])
        self.assertEqual({item['id'] for item in first['items'] + second['items']}, created)
        for query in ('limit=0', 'cursor=broken', 'limit=1&limit=2'):
            self.assertEqual(self.request('GET', ITEMS_PATH + '?' + query)[0], 400)

    def test_version_conflict_and_delete_purges_every_revision(self):
        first = self.create(text='One\nTwo\t雪')
        path = ITEMS_PATH + '/' + first['id']
        patch_data = {'expected_revision': 1, 'title': 'Updated', 'text': '<script>example</script>'}
        status, second = self.request('PATCH', path, patch_data)
        self.assertEqual((status, second['revision'], second['text']), (200, 2, patch_data['text']))
        self.assertEqual(self.request('GET', path), (200, second))
        self.assertEqual(self.request('GET', path + '?revision=1'), (200, first))
        self.assertEqual(self.request('GET', path + '?revision=3')[0], 404)
        self.assertEqual(self.request('GET', path + '?revision=9223372036854775808')[0], 400)
        self.assertEqual(self.request('PATCH', path, patch_data)[0], 409)
        self.assertEqual(self.request('PATCH', path, {**patch_data, 'expected_revision': True})[0], 400)
        self.assertEqual(self.request('DELETE', path, {'expected_revision': 1})[0], 409)
        self.assertEqual(self.request('DELETE', path, {'expected_revision': 2}), (200, {'deleted': True}))
        self.assertEqual(self.request('GET', path + '?revision=1')[0], 404)
        self.assertEqual(self.request('GET', ITEMS_PATH), (200, {'items': [], 'next_cursor': None}))
        with self.store.read() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM customization_revisions').fetchone()[0], 0)

    def test_text_and_request_validation(self):
        for title, text in [
            ('', 'Read the diff.'), ('Multi\nline', 'Read the diff.'), ('é' * (MAX_TITLE_BYTES // 2 + 1), 'Text'),
            ('Review', ' '), ('Review', 'Control\x00'), ('Review', '\ud800'),
            ('Review', {'path': './script.sh'}), ('Review', 'é' * (MAX_TEXT_BYTES // 2 + 1)),
        ]:
            with self.subTest(title_length=len(title), text_length=len(text)):
                self.assertEqual(self.request('POST', ITEMS_PATH, {'title': title, 'text': text})[0], 400)
        for raw in [
            b'{"title":"First","title":"Second","text":"Body"}', b'{"title":"\xff","text":"Body"}',
            '{"title":"Review","text":"Body"}'.encode('utf-16'),
            b'{"title":"Review","text":"Body","attachment":"example.txt"}', b'[',
            b' ' * (64 * 1024 + 1),
        ]:
            self.assertEqual(self.request('POST', ITEMS_PATH, raw=raw)[0], 400)
        status, body = self.request('POST', ITEMS_PATH, {'title': 'Review', 'text': '-----BEGIN PRIVATE KEY-----'})
        self.assertEqual((status, body['code']), (400, 'skill_contains_credential'))
        self.assertNotIn('PRIVATE KEY', json.dumps(body))
        self.create(title='é' * (MAX_TITLE_BYTES // 2), text='é' * (MAX_TEXT_BYTES // 2))

    def test_host_origin_and_media_checks(self):
        first = self.create()
        path = ITEMS_PATH + '/' + first['id']
        body = {'title': 'Review', 'text': 'Injected'}
        for method, target, payload in [
            ('GET', ITEMS_PATH, None), ('GET', path, None), ('POST', ITEMS_PATH, body),
            ('PATCH', path, {**body, 'expected_revision': 1}), ('DELETE', path, {'expected_revision': 1}),
        ]:
            with self.subTest(method=method, path=target):
                self.assertEqual(self.request(method, target, payload, headers={'Host': 'other.invalid'})[0], 403)
                self.assertEqual(self.request(method, target, payload, headers={'Origin': 'https://other.invalid'})[0], 403)
        self.assertEqual(self.request('POST', ITEMS_PATH, body, headers={'Content-Type': 'text/plain'})[0], 415)
        self.assertEqual(self.request('GET', path, headers={'Origin': f'http://127.0.0.1:{self.port}'}), (200, first))
        self.assertEqual(len(self.request('GET', ITEMS_PATH)[1]['items']), 1)
