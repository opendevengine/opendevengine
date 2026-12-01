"""Read exact plan notes under current session and conversation scope."""
import json

from opendevengine.ask.skills import NoteExpired, NoteScopeChanged, NoteUnavailable, load_notes, validate_selection
from .errors import SessionError

NOTE_DIRECTORY = '_opendevengine_notes'
NOTE_REVOCATIONS = ('note_unavailable', 'note_expired', 'note_scope_changed')


def read_pinned_notes(db, pins, plan_version_id, repository_ids, index, now):
    if not pins:
        return []
    try:
        validate_selection(pins, [], kind='note')
    except ValueError:
        raise SessionError('note_unavailable') from None
    row = db.execute('''SELECT p.conversation_id, v.scope_revision, v.generation_json,
                               c.scope_revision AS current_revision, c.scope_json
                        FROM plan_versions v JOIN plans p ON p.id=v.plan_id
                        JOIN conversations c ON c.id=p.conversation_id
                        WHERE v.id=? AND v.deleted_at IS NULL AND p.deleted_at IS NULL
                          AND c.deleted_at IS NULL''', (plan_version_id,)).fetchone()
    if row is None:
        raise SessionError('note_scope_changed')
    if json.loads(row['generation_json']).get('note_pins', []) != pins:
        raise SessionError('note_unavailable')
    repositories = set(repository_ids).intersection(json.loads(row['scope_json']))
    revision = row['scope_revision'] if row['scope_revision'] == row['current_revision'] else None
    scope = {'conversation_id': row['conversation_id'], 'scope_revision': revision,
             'scope_json': json.dumps(sorted(repositories))}
    try:
        return load_notes(db, pins, scope, index, now)
    except (NoteUnavailable, NoteExpired, NoteScopeChanged) as exc:
        raise SessionError(exc.code) from None


def note_path(pin):
    return f"{NOTE_DIRECTORY}/{pin['id']}/{pin['revision']}.txt"


def note_files(notes):
    return {note_path(note): note['note'].encode('utf-8') for note in notes}
