"""Local, revisioned skill text. This library has no execution or model access."""
import hashlib
import json
import re

from .platform.clock import new_id, now_ms
from .platform.credentials import contains_credential
from .platform.errors import InvalidTransition, NotFound, PlatformError

MAX_TITLE_BYTES = 120
MAX_TEXT_BYTES = 8192
_ITEM_ID = re.compile(r'skill_[0-9a-f]{24}')
_CONTROLS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')
_CURRENT_REVISION = """
    SELECT i.id, i.kind, r.revision, r.title, r.created_at AS updated_at
    FROM customization_items AS i
    JOIN customization_revisions AS r ON r.item_id = i.id
    WHERE r.revision = (
        SELECT max(revision) FROM customization_revisions WHERE item_id = i.id
    )
"""


class SkillCredentialError(PlatformError):
    code = 'skill_contains_credential'
    http_status = 400


def _skill_text(title, text):
    for value, maximum in ((title, MAX_TITLE_BYTES), (text, MAX_TEXT_BYTES)):
        if (not isinstance(value, str) or len(value.encode('utf-8')) > maximum
                or not value.strip() or _CONTROLS.search(value)):
            raise ValueError('Invalid skill text.')
    if any(char in title for char in '\r\n\t'):
        raise ValueError('Use a single-line title.')
    if contains_credential(title) or contains_credential(text):
        raise SkillCredentialError()
    return title.strip(), text


def _validate_revision(revision):
    if type(revision) is not int or not 1 <= revision < 2**63:
        raise ValueError('Invalid revision.')


class SkillLibrary:
    def __init__(self, store, *, clock=now_ms):
        self.store = store
        self.clock = clock

    def list(self, *, limit=50, cursor=None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid page limit.')
        if cursor is not None and not _ITEM_ID.fullmatch(cursor):
            raise ValueError('Invalid cursor.')
        with self.store.read() as db:
            rows = db.execute(_CURRENT_REVISION + ' AND i.id > ? ORDER BY i.id LIMIT ?',
                              (cursor or '', limit + 1)).fetchall()
        items = [dict(row) for row in rows[:limit]]
        return {'items': items, 'next_cursor': items[-1]['id'] if len(rows) > limit else None}

    @staticmethod
    def _with_digest(item):
        content = json.dumps([item['title'], item['text']], ensure_ascii=False)
        return {**item, 'digest': hashlib.sha256(content.encode('utf-8')).hexdigest()}

    @staticmethod
    def _get(db, ident, revision):
        if not _ITEM_ID.fullmatch(ident):
            raise NotFound('Skill unavailable.')
        if revision is not None:
            _validate_revision(revision)
        row = db.execute('''
            SELECT i.id, i.kind, r.revision, r.title, r.text, r.created_at AS updated_at
            FROM customization_items AS i JOIN customization_revisions AS r ON r.item_id = i.id
            WHERE i.id = ? AND (? IS NULL OR r.revision = ?)
            ORDER BY r.revision DESC LIMIT 1
        ''', (ident, revision, revision)).fetchone()
        if row is None:
            raise NotFound('Skill revision unavailable.')
        return dict(row)

    def get(self, ident, *, revision=None):
        with self.store.read() as db:
            return self.read_revision(db, ident, revision)

    @classmethod
    def read_revision(cls, db, ident, revision):
        return cls._with_digest(cls._get(db, ident, revision))

    def create(self, *, title, text):
        title, text = _skill_text(title, text)
        ident, now = new_id('skill'), self.clock()
        with self.store.transaction() as db:
            db.execute("INSERT INTO customization_items (id, kind, created_at) VALUES (?, 'skill', ?)",
                       (ident, now))
            return self._append(db, ident, 1, title, text, now)

    @staticmethod
    def _append(db, ident, revision, title, text, now):
        db.execute('''
            INSERT INTO customization_revisions (item_id, revision, title, text, created_at)
            VALUES (?, ?, ?, ?, ?)
        ''', (ident, revision, title, text, now))
        return SkillLibrary._with_digest({'id': ident, 'kind': 'skill', 'revision': revision,
                                         'title': title, 'text': text, 'updated_at': now})

    def _require_current(self, db, ident, expected_revision):
        _validate_revision(expected_revision)
        if self._get(db, ident, None)['revision'] != expected_revision:
            raise InvalidTransition('The skill revision changed.')

    def revise(self, ident, *, expected_revision, title, text):
        title, text = _skill_text(title, text)
        with self.store.transaction() as db:
            self._require_current(db, ident, expected_revision)
            return self._append(db, ident, expected_revision + 1, title, text, self.clock())

    def delete(self, ident, *, expected_revision):
        with self.store.transaction() as db:
            self._require_current(db, ident, expected_revision)
            db.execute('DELETE FROM customization_items WHERE id = ?', (ident,))
