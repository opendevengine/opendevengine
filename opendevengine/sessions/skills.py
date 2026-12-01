"""Pinned skill references, launch approval and files for the read-only context tree."""
import re

from opendevengine.ask.skills import SkillContextOverflow, SkillUnavailable, load_block, validate_selection
from opendevengine.execution.runner import RunnerError, validate_context
from .errors import SessionError
from .workspace import acquisition_limits, canonical, sha256

SKILL_DIRECTORY = '_opendevengine_skills'


def read_pinned_skills(db, pins):
    try:
        validate_selection(pins, [])
        return load_block(db, pins)
    except (ValueError, SkillUnavailable, SkillContextOverflow):
        raise SessionError('skill_unavailable') from None


def skill_path(pin):
    return f"{SKILL_DIRECTORY}/{pin['id']}/{pin['revision']}.txt"


def skill_files(skills):
    return {skill_path(skill): skill['instructions'].encode('utf-8') for skill in skills}


def check_skill_context(files, limits, *, kind='skill'):
    try:
        validate_context(files, limits)
    except RunnerError:
        raise SessionError(kind + '_context_limit') from None
    if sum(map(len, files.values())) > acquisition_limits(limits)['max_total_bytes'] // 2:
        raise SessionError(kind + '_context_limit')


def expected_skill_share(pins, snapshot):
    if not pins:
        return None
    return {'profile_version_id': snapshot['profile_version_id'],
            'destination': f"{snapshot['adapter']}:{snapshot['auth_mode']}",
            'pins_sha256': sha256(canonical(pins).encode('utf-8'))}


def validate_skill_share(value, *, kind='skill'):
    if value is None:
        return
    if (not isinstance(value, dict) or set(value) != {'profile_version_id', 'destination', 'pins_sha256'}
            or not all(isinstance(part, str) for part in value.values())
            or not re.fullmatch(r'[A-Za-z0-9_-]{1,200}', value['profile_version_id'])
            or value['destination'] not in ('claude_code:cli_login', 'claude_code:api_key')
            or not re.fullmatch(r'[0-9a-f]{64}', value['pins_sha256'])):
        raise SessionError('validation', details=[kind + '_share'])


def require_skill_share(pins, snapshot, approval, *, kind='skill'):
    if expected_skill_share(pins, snapshot) != approval:
        field = kind + '_share'
        raise SessionError(field + '_required' if pins else 'validation', details=[field])
