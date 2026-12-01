"""HTTP routes for the local customization library."""
import json
import re

from .api import APIResponse, fields, page_limit, query_fields
from .customizations import SkillLibrary

ITEMS_PATH = '/api/customizations/items'
_ITEM_PATH = re.compile(re.escape(ITEMS_PATH) + r'/([^/]+)')
_CONTENT_FIELDS = {'title', 'text'}


def is_items_path(path):
    return path == ITEMS_PATH or path.startswith(ITEMS_PATH + '/')


def _unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('Duplicate JSON field.')
        result[key] = value
    return result


def decode_body(raw):
    return json.loads(raw.decode('utf-8'), object_pairs_hook=_unique_fields)


class CustomizationsAPI:
    def __init__(self, store, *, index=None):
        self.skills = SkillLibrary(store, index=index)

    def dispatch(self, method, path, query, body):
        if path == ITEMS_PATH:
            if method == 'GET':
                params = query_fields(query, {'limit', 'cursor', 'kind', 'conversation_id'})
                return APIResponse(200, self.skills.list(limit=page_limit(params.get('limit', 50)),
                    cursor=params.get('cursor'), kind=params.get('kind', 'skill'),
                    conversation_id=params.get('conversation_id')))
            if method == 'POST':
                keys = _CONTENT_FIELDS | {'kind', 'scope_kind', 'scope_id', 'scope_revision', 'expires_at'}
                return APIResponse(201, self.skills.create(**fields(body, keys, _CONTENT_FIELDS)))
            return None
        match = _ITEM_PATH.fullmatch(path)
        if match is None:
            return None
        ident = match[1]
        if method == 'GET':
            params = query_fields(query, {'revision', 'conversation_id'})
            revision = params.get('revision')
            if revision is not None:
                if re.fullmatch(r'[1-9][0-9]{0,18}', revision) is None:
                    raise ValueError('Invalid revision.')
                revision = int(revision)
            return APIResponse(200, self.skills.get(ident, revision=revision,
                                                     conversation_id=params.get('conversation_id')))
        if method == 'PATCH':
            keys = _CONTENT_FIELDS | {'expected_revision'}
            return APIResponse(200, self.skills.revise(ident, **fields(body, keys | {'expires_at'}, keys)))
        if method == 'DELETE':
            keys = {'expected_revision'}
            self.skills.delete(ident, **fields(body, keys, keys))
            return APIResponse(200, {'deleted': True})
        return None
