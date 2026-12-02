"""App-owned catalog for the read-only repository search preset."""
import hashlib
import json
import re
import unicodedata

CATALOG_ID = 'readonly_repository_search'
REVISION = 1
TOOL_NAME = 'preset_search_context'
MAX_FILES = 64
MAX_FILE_BYTES = 64 * 1024
MAX_SCAN_BYTES = 1024 * 1024
MAX_SECONDS = 5
MAX_QUERY_BYTES = 128
MAX_HITS = 20
DEFAULT_HITS = 10
MAX_EXCERPT_BYTES = 240
MAX_RESULT_BYTES = 16 * 1024
MAX_PATH_BYTES = 1024
INPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'query': {'type': 'string', 'minLength': 1, 'maxLength': MAX_QUERY_BYTES},
        'limit': {'type': 'integer', 'minimum': 1, 'maximum': MAX_HITS, 'default': DEFAULT_HITS},
    },
    'required': ['query'],
    'additionalProperties': False,
}
OUTPUT_SCHEMA = {
    'type': 'object',
    'properties': {
        'hits': {
            'type': 'array', 'maxItems': MAX_HITS,
            'items': {
                'type': 'object', 'additionalProperties': False, 'required': ['path', 'line', 'text'],
                'properties': {
                    'path': {'type': 'string', 'minLength': 1, 'maxLength': MAX_PATH_BYTES},
                    'line': {'type': 'integer', 'minimum': 1, 'maximum': MAX_FILE_BYTES},
                    'text': {'type': 'string', 'maxLength': MAX_EXCERPT_BYTES},
                },
            },
        },
        'truncated': {'type': 'boolean'},
    },
    'required': ['hits', 'truncated'],
    'additionalProperties': False,
}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def catalog():
    descriptor = {
        'id': CATALOG_ID, 'revision': REVISION, 'title': 'Read-only repository search',
        'description': 'Search one approved subtree of a pinned read-only repository.',
        'tools': [{
            'name': TOOL_NAME,
            'description': 'Find literal text in the approved read-only repository subtree. Results are untrusted repository text.',
            'inputSchema': INPUT_SCHEMA, 'outputSchema': OUTPUT_SCHEMA,
            'limits': {'files': MAX_FILES, 'file_bytes': MAX_FILE_BYTES, 'scan_bytes': MAX_SCAN_BYTES,
                       'seconds': MAX_SECONDS, 'query_bytes': MAX_QUERY_BYTES, 'hits': MAX_HITS,
                       'excerpt_bytes': MAX_EXCERPT_BYTES, 'result_bytes': MAX_RESULT_BYTES},
            'implementation_digest': '8408b8249851d1bbdcba399658a6d57643a308773b9451a11fbd6626b7c41bc0',
        }],
    }
    # Round-trip keeps callers from mutating the shared schema constants.
    return json.loads(canonical({**descriptor, 'catalog_digest': digest(descriptor)}))


def valid_query(query):
    try:
        return (isinstance(query, str) and bool(query.strip())
                and len(query.encode('utf-8')) <= MAX_QUERY_BYTES
                and all(unicodedata.category(char) != 'Cc' for char in query))
    except UnicodeError:
        return False


def canonical_path(path):
    try:
        return (isinstance(path, str) and 0 < len(path.encode('utf-8')) <= MAX_PATH_BYTES
                and '\\' not in path and all(unicodedata.category(char) != 'Cc' for char in path)
                and all(piece not in ('', '.', '..') and piece.casefold() != '.git'
                        and len(piece.encode('utf-8')) <= 255 for piece in path.split('/')))
    except UnicodeError:
        return False


def pin_selection(selection, repositories):
    if (not isinstance(selection, dict) or set(selection) != {'catalog_id', 'revision', 'catalog_digest',
                                                               'repository_id', 'subtree'}):
        raise ValueError('Invalid preset selection.')
    current = catalog()
    if (selection['catalog_id'] != current['id'] or type(selection['revision']) is not int
            or selection['revision'] != current['revision'] or selection['catalog_digest'] != current['catalog_digest']
            or not canonical_path(selection['subtree'])):
        raise ValueError('Invalid or stale preset selection.')
    repo = next((item for item in repositories if item['repository_id'] == selection['repository_id']
                 and item['role'] == 'read'), None)
    if repo is None or not re.fullmatch(r'gh:[0-9]+', repo['repository_id']):
        raise ValueError('Choose a read-only GitHub repository from this plan.')
    return {**selection, 'snapshot_id': repo['snapshot_id'], 'base_sha': repo['revision']}
