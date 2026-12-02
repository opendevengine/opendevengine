"""Local, revisioned skills and scoped notes."""
import hashlib
import json
import re

from .platform.clock import new_id, now_ms
from .platform.credentials import contains_credential
from .platform.errors import InvalidTransition, NotFound, PlatformError

MAX_TITLE_BYTES = 120
MAX_TEXT_BYTES = 8192
_ITEM_ID = re.compile(r'(?:skill|note)_[0-9a-f]{24}')
_UNSET = object()
_CONTROLS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]')
_ITEM_COLUMNS = """
    SELECT i.id, CASE WHEN n.item_id IS NULL THEN 'skill' ELSE 'note' END AS kind,
           r.revision, r.title, r.created_at AS updated_at, r.expires_at,
           n.scope_kind, n.scope_id, n.scope_revision
"""
_JOIN = """
    FROM customization_items AS i
    JOIN customization_revisions AS r ON r.item_id = i.id
    LEFT JOIN customization_note_scopes AS n ON n.item_id = i.id
"""
_CURRENT_REVISION = _JOIN + """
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


def _expiry(value, now):
    if value is not None and (type(value) is not int or not now < value <= 253402300799999):
        raise ValueError('Choose a future expiry.')
    return value


def repository_available(index, ident):
    if index is None:
        return False
    try:
        state = index.get_state(ident)
        if state.get('eligible') is not True or state.get('purged') or state.get('purging'):
            return False
        if state.get('kind') == 'github':
            index.github.require_access(ident, 'contents_read')
        return True
    except Exception:
        return False


def note_matches_scope(item, conversation_id, scope_revision, repositories, index):
    if item['scope_kind'] == 'conversation':
        return item['scope_id'] == conversation_id and item['scope_revision'] == scope_revision
    return item['scope_id'] in repositories and repository_available(index, item['scope_id'])


def purge_notes(db, scope_kind, scope_id):
    db.execute('DELETE FROM customization_items WHERE id IN '
               '(SELECT item_id FROM customization_note_scopes WHERE scope_kind=? AND scope_id=?)',
               (scope_kind, scope_id))


class SkillLibrary:
    def __init__(self, store, *, clock=now_ms, index=None):
        self.store = store
        self.clock = clock
        self.index = index

    def list(self, *, limit=50, cursor=None, kind='skill', conversation_id=None):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Invalid page limit.')
        if cursor is not None and not _ITEM_ID.fullmatch(cursor):
            raise ValueError('Invalid cursor.')
        if kind not in ('skill', 'note') or (conversation_id is not None and kind != 'note'):
            raise ValueError('Invalid customization filter.')
        condition = 'n.item_id IS NULL' if kind == 'skill' else 'n.item_id IS NOT NULL'
        params = []
        with self.store.read() as db:
            if conversation_id is not None:
                conv = db.execute('SELECT scope_revision,scope_json FROM conversations WHERE id=? AND deleted_at IS NULL',
                                  (conversation_id,)).fetchone()
                if conv is None:
                    raise NotFound('Conversation unavailable.')
                repos = [repo for repo in json.loads(conv['scope_json']) if repository_available(self.index, repo)]
                placeholders = ','.join('?' for _ in repos) or 'NULL'
                condition += (" AND (r.expires_at IS NULL OR r.expires_at>?) AND "
                              "((n.scope_kind='conversation' AND n.scope_id=? AND n.scope_revision=?) OR "
                              f"(n.scope_kind='repository' AND n.scope_id IN ({placeholders})))")
                params = [self.clock(), conversation_id, conv['scope_revision'], *repos]
            rows = db.execute(_ITEM_COLUMNS + _CURRENT_REVISION + f' AND {condition}'
                              ' AND i.id > ? ORDER BY i.id LIMIT ?', (*params, cursor or '', limit + 1)).fetchall()
        items = [self._public(row) for row in rows[:limit]]
        return {'items': items, 'next_cursor': items[-1]['id'] if len(rows) > limit else None}

    @staticmethod
    def _public(row):
        item = dict(row)
        if item['kind'] == 'skill':
            for key in ('scope_kind', 'scope_id', 'scope_revision', 'expires_at'):
                item.pop(key)
        return item

    @staticmethod
    def _with_digest(item):
        content = [item['title'], item['text']]
        if item['kind'] == 'note':
            content.extend(item[key] for key in ('scope_kind', 'scope_id', 'scope_revision', 'expires_at'))
        content = json.dumps(content, ensure_ascii=False)
        return {**item, 'digest': hashlib.sha256(content.encode('utf-8')).hexdigest()}

    @staticmethod
    def _get(db, ident, revision):
        if not _ITEM_ID.fullmatch(ident):
            raise NotFound('Skill unavailable.')
        if revision is not None:
            _validate_revision(revision)
        row = db.execute(_ITEM_COLUMNS + ', r.text ' + _JOIN + '''
            WHERE i.id = ? AND (? IS NULL OR r.revision = ?)
            ORDER BY r.revision DESC LIMIT 1
        ''', (ident, revision, revision)).fetchone()
        if row is None:
            raise NotFound('Skill revision unavailable.')
        return SkillLibrary._public(row)

    def get(self, ident, *, revision=None, conversation_id=None):
        with self.store.read() as db:
            item = self.read_revision(db, ident, revision)
            if conversation_id is not None:
                conv = db.execute('SELECT scope_revision,scope_json FROM conversations WHERE id=? AND deleted_at IS NULL',
                                  (conversation_id,)).fetchone()
                if (item['kind'] != 'note' or conv is None
                        or (item['expires_at'] is not None and item['expires_at'] <= self.clock())
                        or not note_matches_scope(item, conversation_id, conv['scope_revision'],
                                                  json.loads(conv['scope_json']), self.index)):
                    raise NotFound('Note unavailable in this conversation.')
            return item

    @classmethod
    def read_revision(cls, db, ident, revision):
        return cls._with_digest(cls._get(db, ident, revision))

    def create(self, *, title, text, kind='skill', scope_kind=None, scope_id=None,
               scope_revision=None, expires_at=None):
        title, text = _skill_text(title, text)
        if kind not in ('skill', 'note'):
            raise ValueError('Invalid customization kind.')
        if kind == 'note' and scope_kind == 'repository':
            # Resolve a GitHub source before opening the note write transaction.
            if not repository_available(self.index, scope_id):
                raise ValueError('Choose an eligible repository.')
        ident, now = new_id(kind), self.clock()
        with self.store.transaction() as db:
            if kind == 'note':
                self._validate_scope(db, scope_kind, scope_id, scope_revision)
                _expiry(expires_at, now)
            elif any(value is not None for value in (scope_kind, scope_id, scope_revision, expires_at)):
                raise ValueError('Skills do not have scopes or expiry.')
            # The original table's discriminator is constrained by migration 17.
            # Scoped metadata distinguishes notes without rebuilding saved skills.
            db.execute("INSERT INTO customization_items (id, kind, created_at) VALUES (?, 'skill', ?)",
                       (ident, now))
            if kind == 'note':
                db.execute('INSERT INTO customization_note_scopes VALUES (?,?,?,?)',
                           (ident, scope_kind, scope_id, scope_revision))
            return self._append(db, ident, 1, title, text, now, expires_at)

    @staticmethod
    def _append(db, ident, revision, title, text, now, expires_at):
        db.execute('''
            INSERT INTO customization_revisions (item_id, revision, title, text, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
        ''', (ident, revision, title, text, now, expires_at))
        return SkillLibrary.read_revision(db, ident, revision)

    def _validate_scope(self, db, kind, ident, revision):
        if not isinstance(ident, str) or not 1 <= len(ident) <= 200:
            raise ValueError('Choose a note scope.')
        if kind == 'conversation':
            _validate_revision(revision)
            row = db.execute('SELECT scope_revision FROM conversations WHERE id=? AND deleted_at IS NULL',
                             (ident,)).fetchone()
            if row is None or row['scope_revision'] != revision:
                raise InvalidTransition('Conversation scope changed.')
        elif kind != 'repository' or revision is not None or not repository_available(self.index, ident):
            raise ValueError('Choose an eligible repository or conversation.')

    def _require_current(self, db, ident, expected_revision):
        _validate_revision(expected_revision)
        item = self._get(db, ident, None)
        if item['revision'] != expected_revision:
            raise InvalidTransition('The customization revision changed.')
        return item

    def revise(self, ident, *, expected_revision, title, text, expires_at=_UNSET):
        title, text = _skill_text(title, text)
        with self.store.transaction() as db:
            item = self._require_current(db, ident, expected_revision)
            now = self.clock()
            if expires_at is _UNSET:
                expires_at = item.get('expires_at')
            elif item['kind'] != 'note':
                raise ValueError('Skills do not have expiry.')
            else:
                _expiry(expires_at, now)
            return self._append(db, ident, expected_revision + 1, title, text, now, expires_at)

    def delete(self, ident, *, expected_revision):
        with self.store.transaction() as db:
            self._require_current(db, ident, expected_revision)
            db.execute('DELETE FROM customization_items WHERE id = ?', (ident,))
