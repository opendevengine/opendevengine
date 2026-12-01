"""Plan-granted presets and result filtering for an isolated attempt."""
import hashlib
import json
import re
import time
import unicodedata

from opendevengine.execution import presets as spec
from opendevengine.execution.runner import RunnerError
from opendevengine.indexing.safety import excluded
from opendevengine.platform.credentials import contains_credential
from .errors import SessionError


def grant_for(content):
    grants = content.get('execution_context', {}).get('plugins', [])
    if grants == []:
        return None
    if not isinstance(grants, list) or len(grants) != 1 or not isinstance(grants[0], dict):
        raise SessionError('preset_unavailable')
    grant = grants[0]
    selection = {k: v for k, v in grant.items() if k not in ('snapshot_id', 'base_sha')}
    try:
        if spec.pin_selection(selection, content.get('repositories', [])) != grant:
            raise ValueError('Preset binding changed.')
    except (ValueError, TypeError, KeyError):
        raise SessionError('preset_unavailable') from None
    if excluded(grant['subtree']):
        raise SessionError('preset_unavailable')
    return grant


def check_grant(db, plan_version_id, content_hash, grant):
    row = db.execute(
        'SELECT v.content_json,v.content_hash,v.deleted_at,p.deleted_at AS plan_deleted '
        'FROM plan_versions v JOIN plans p ON p.id=v.plan_id WHERE v.id=?', (plan_version_id,)).fetchone()
    if (row is None or row['deleted_at'] is not None or row['plan_deleted'] is not None
            or row['content_hash'] != content_hash or not row['content_json']
            or hashlib.sha256(row['content_json'].encode('utf-8')).hexdigest() != content_hash):
        raise SessionError('preset_unavailable')
    if grant_for(json.loads(row['content_json'])) != grant:
        raise SessionError('preset_unavailable')
    if db.execute('SELECT 1 FROM preset_revocations WHERE plan_version_id=? AND grant_digest=?',
                  (plan_version_id, spec.digest(grant))).fetchone():
        raise SessionError('preset_revoked')


def expected_share(plan_version_id, content_hash, grant, snapshot):
    if grant is None:
        return None
    return {'profile_version_id': snapshot['profile_version_id'],
            'destination': f"{snapshot['adapter']}:{snapshot['auth_mode']}",
            'pins_sha256': spec.digest({'plan_version_id': plan_version_id,
                                         'content_hash': content_hash, 'grant': grant})}


def require_share(plan_version_id, content_hash, grant, snapshot, approval):
    if expected_share(plan_version_id, content_hash, grant, snapshot) != approval:
        raise SessionError('preset_share_required' if grant else 'validation', details=['preset_share'])


def candidates(grant, alias, acquired):
    if alias != grant['repository_id'].replace(':', '-') or not re.fullmatch(r'gh-[0-9]+', alias):
        raise SessionError('preset_unavailable')
    manifest = acquired.manifest
    if manifest['base_sha'] != grant['base_sha']:
        raise SessionError('preset_unavailable')
    prefix = grant['subtree'] + '/'
    files, total, truncated = {}, 0, False
    for path, item in sorted(manifest['files'].items()):
        if not path.startswith(prefix) or not spec.canonical_path(path) or excluded(path, manifest['exclusions']):
            continue
        if path in manifest['omitted'] or any(path.startswith(part + '/') for part in manifest['omitted_dirs']):
            continue
        if item['mode'] not in ('100644', '100755') or path not in acquired.files:
            continue
        data = acquired.files[path]
        if b'\0' in data:
            continue
        try:
            text = data.decode('utf-8')
        except UnicodeError:
            continue
        if contains_credential(text):
            continue
        if (len(files) >= spec.MAX_FILES or len(data) > spec.MAX_FILE_BYTES
                or total + len(data) > spec.MAX_SCAN_BYTES):
            truncated = True
            continue
        files[f'/context/{alias}/{path}'] = path
        total += len(data)
    return files, truncated


def execute(runner, handle, files, truncated, args, remaining, grant_digest):
    query = args['query']
    if not spec.valid_query(query):
        raise RunnerError('invalid_arguments', 'Invalid literal query.')
    limit = args.get('limit', spec.DEFAULT_HITS)
    start = time.monotonic()
    if remaining <= 0:
        raise RunnerError('timeout', 'Preset deadline reached.')
    if files:
        records, incomplete = runner.search_readonly_context(
            handle, tuple(files), query, min(spec.MAX_SECONDS, remaining))
        truncated |= incomplete
    else:
        records = []
    hits, last = [], None
    for path, line, text in records:
        if (path not in files or type(line) is not int or not 1 <= line <= spec.MAX_FILE_BYTES
                or not isinstance(text, str) or '\0' in text or '\n' in text or query not in text):
            raise RunnerError('search_failed', 'Invalid search output.')
        key = (files[path], line)
        if last is not None and key <= last:
            raise RunnerError('search_failed', 'Invalid search order.')
        last = key
        clean = ''.join(c for c in text if unicodedata.category(c) != 'Cc')
        if contains_credential(text) or contains_credential(clean):
            continue
        encoded = clean.encode('utf-8')
        truncated |= len(encoded) > spec.MAX_EXCERPT_BYTES
        if len(hits) >= limit:
            truncated = True
            break
        hit = {'path': key[0], 'line': line, 'text': encoded[:spec.MAX_EXCERPT_BYTES].decode('utf-8', 'ignore')}
        if len(spec.canonical({'hits': [*hits, hit], 'truncated': False}).encode('utf-8')) > spec.MAX_RESULT_BYTES:
            truncated = True
            break
        hits.append(hit)
    result = spec.canonical({'hits': hits, 'truncated': truncated})
    return result, {'grant_digest': grant_digest, 'matches': len(hits), 'truncated': truncated,
                    'elapsed_ms': int((time.monotonic() - start) * 1000)}
