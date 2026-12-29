"""Bounded, integrity-protected handoff snapshots; no transport or session IO."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time
import unicodedata

from .config import validate_http_url
from .filters import detect_l4_in_text, has_hardcoded_secret_marker, _safe_completion_evidence
from .schema import _ANCHOR

CHECKPOINT_SCHEMA_VERSION = 1
MAX_CHECKPOINT_BATCH = 50
MAX_CHECKPOINT_REQUEST_BYTES = 256 * 1024
MAX_DIRTY_FILES = 100
MAX_RECENT_TURNS = 10
MAX_TURN_TEXT_LEN = 800
MAX_DIFF_STAT_LEN = 2000
MAX_ROLLING_SUMMARY_LEN = 1200
MAX_EXTERNAL_RECEIPTS = 20
MAX_SINGLE_CHECKPOINT_BYTES = 32 * 1024
_TEXT_LIMITS = {
    'title': 240, 'project_name': 240, 'topic_id': 200, 'repo_name': 240,
    'git_branch': 240, 'git_head': 128, 'diff_stat': MAX_DIFF_STAT_LEN,
    'rolling_summary': MAX_ROLLING_SUMMARY_LEN, 'source_url': 2048,
}
_LIST_FIELDS = ('dirty_files', 'recent_turns', 'entity_anchors', 'external_receipts')
_BOOL_FIELDS = ('quiescent', 'has_pending_local_ops', 'is_l4', 'privacy_blocked', 'integrity_ok')
_REQUIRED = set(_TEXT_LIMITS) | set(_LIST_FIELDS) | set(_BOOL_FIELDS) | {
    'node', 'session_id', 'checkpoint_version', 'updated_at', 'turn_settled_at',
    'raw_meta', 'integrity_sha256',
}
_SESSION_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.:@-]{0,199}', re.ASCII)
_HEX = re.compile(r'[0-9a-f]{64}', re.ASCII)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'),
                      allow_nan=False).encode('utf-8')


def compute_checkpoint_integrity_sha256(item: dict) -> str:
    return hashlib.sha256(_encode({k: v for k, v in item.items()
                                  if k not in ('integrity_sha256', 'integrity_ok')})).hexdigest()


def verify_checkpoint_integrity(item: dict) -> bool:
    try:
        digest = item.get('integrity_sha256')
        return (isinstance(digest, str) and bool(_HEX.fullmatch(digest))
                and digest == compute_checkpoint_integrity_sha256(item))
    except (AttributeError, TypeError, ValueError, RecursionError, UnicodeError):
        return False


def compute_checkpoint_fingerprint(item: dict) -> str:
    return hashlib.sha256(_encode({k: v for k, v in item.items() if k not in (
        'checkpoint_version', 'updated_at', 'integrity_sha256', 'integrity_ok',
    )})).hexdigest()


def is_restricted_checkpoint_header(item: dict) -> bool:
    return (isinstance(item, dict)
            and (item.get('is_l4') is True or item.get('privacy_blocked') is True)
            and item.get('quiescent') is False and item.get('has_pending_local_ops') is False
            and type(item.get('turn_settled_at')) is int and item['turn_settled_at'] == 0
            and all(item.get(k) == '' for k in _TEXT_LIMITS)
            and all(item.get(k) == [] for k in _LIST_FIELDS)
            and item.get('raw_meta') == {} and verify_checkpoint_integrity(item))


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, child in value.items():
            yield from _strings(key)
            yield from _strings(child)
    elif isinstance(value, (list, tuple)):
        for child in value:
            yield from _strings(child)


def checkpoint_has_sensitive_content(item: dict) -> tuple[bool, bool, bool]:
    try:
        texts = tuple(_strings(item))
        return (bool(item.get('is_l4') or detect_l4_in_text(*texts)),
                has_hardcoded_secret_marker(*texts), verify_checkpoint_integrity(item))
    except (AttributeError, RecursionError):
        # Malformed/cyclic content must fail closed at the retry gate.
        return False, True, False


def _empty_git_context():
    return {'repo_name': '', 'git_branch': '', 'git_head': '', 'dirty_files': [], 'diff_stat': ''}


def sample_git_context(cwd, *, total_timeout=1.5) -> dict:
    """Read-only git sampling with one total wall-clock subprocess budget."""
    empty = _empty_git_context()
    try:
        budget = float(total_timeout)
        if not math.isfinite(budget):
            return empty
        deadline = time.monotonic() + min(max(budget, 0.1), 1.5)
        if not cwd or not Path(cwd).is_dir():
            return empty
        env = dict(os.environ, GIT_OPTIONAL_LOCKS='0', GIT_TERMINAL_PROMPT='0',
                   GIT_PAGER='cat', LC_ALL='C')

        def run(*args):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired('git', budget)
            return subprocess.run(
                ['git', '--no-optional-locks', '-C', os.fspath(cwd), *args], env=env,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                errors='replace', timeout=remaining,
            )

        root = run('rev-parse', '--show-toplevel')
        if root.returncode:
            return empty
        branch = run('symbolic-ref', '--quiet', '--short', 'HEAD')
        head = run('rev-parse', '--verify', 'HEAD')
        status = run('status', '--porcelain=v1', '-z', '--untracked-files=normal')
        if status.returncode:
            return empty
        files, entries = [], iter(status.stdout.split('\0'))
        for entry in entries:
            if len(entry) < 4:
                continue
            path = entry[3:]
            if 'R' in entry[:2] or 'C' in entry[:2]:
                next(entries, None)  # -z emits destination then original path.
            if not os.path.isabs(path) and '..' not in Path(path).parts:
                files.append(path[:512])
            if len(files) >= MAX_DIRTY_FILES:
                break
        diff = ''
        if status.stdout:
            result = run('diff', '--stat', '--no-color', 'HEAD')
            if result.returncode:
                result = run('diff', '--stat', '--no-color')
            if not result.returncode:
                diff = result.stdout[:MAX_DIFF_STAT_LEN]
        return {'repo_name': Path(root.stdout.strip()).name[:240],
                'git_branch': branch.stdout.strip()[:240] if not branch.returncode else '',
                'git_head': head.stdout.strip()[:128] if not head.returncode else '',
                'dirty_files': files, 'diff_stat': diff}
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        return empty


def _text(value, limit):
    if not isinstance(value, str):
        raise ValueError('invalid checkpoint text')
    value = ''.join(' ' if unicodedata.category(c).startswith('C') else c for c in value)
    return value[:limit]


def _bounded_meta(value, depth=0):
    if depth > 4:
        return None
    if isinstance(value, str):
        return _text(_safe_completion_evidence(value), 800)
    if value is None or type(value) in (bool, int):
        return value
    if type(value) is float and math.isfinite(value):
        return value
    if isinstance(value, (list, tuple)):
        return [_bounded_meta(v, depth + 1) for v in value[:20]]
    if isinstance(value, dict):
        return {_text(_safe_completion_evidence(k), 128): _bounded_meta(v, depth + 1)
                for k, v in list(value.items())[:20] if isinstance(k, str)}
    raise ValueError('invalid checkpoint metadata')


def _seal(item):
    item['integrity_ok'] = True
    item['integrity_sha256'] = compute_checkpoint_integrity_sha256(item)
    return validate_checkpoint(item)


def build_restricted_checkpoint(*, node, session_id, checkpoint_version, updated_at=None,
                                is_l4=False, privacy_blocked=False) -> dict:
    item = dict(node=node, session_id=session_id, checkpoint_version=checkpoint_version,
                updated_at=int(time.time()) if updated_at is None else updated_at,
                turn_settled_at=0, quiescent=False, has_pending_local_ops=False,
                is_l4=is_l4, privacy_blocked=privacy_blocked, raw_meta={})
    item.update({k: '' for k in _TEXT_LIMITS})
    item.update({k: [] for k in _LIST_FIELDS})
    return _seal(item)


def build_checkpoint(*, node, session_id, checkpoint_version, updated_at=None,
                     turn_settled_at=0, quiescent=False, has_pending_local_ops=False,
                     is_l4=False, privacy_blocked=False, title='', project_name='',
                     topic_id='', repo_name='', git_branch='', git_head='', diff_stat='',
                     rolling_summary='', source_url='', dirty_files=None, recent_turns=None,
                     entity_anchors=None, external_receipts=None, raw_meta=None) -> dict:
    content = dict(title=title, project_name=project_name, topic_id=topic_id,
                   repo_name=repo_name, git_branch=git_branch, git_head=git_head,
                   diff_stat=diff_stat, rolling_summary=rolling_summary, source_url=source_url,
                   dirty_files=[] if dirty_files is None else dirty_files,
                   recent_turns=[] if recent_turns is None else recent_turns,
                   entity_anchors=[] if entity_anchors is None else entity_anchors,
                   external_receipts=[] if external_receipts is None else external_receipts,
                   raw_meta={} if raw_meta is None else raw_meta)
    identity = dict(node=node, session_id=session_id, checkpoint_version=checkpoint_version,
                    updated_at=int(time.time()) if updated_at is None else updated_at)
    # Check original untruncated input too: clipping/scrubbing cannot hide a restriction.
    texts = tuple(_strings(content))
    l4 = bool(is_l4 or detect_l4_in_text(*texts))
    private = bool(privacy_blocked or has_hardcoded_secret_marker(*texts))
    if l4 or private:
        return build_restricted_checkpoint(**identity, is_l4=l4, privacy_blocked=private)
    item = dict(identity, turn_settled_at=turn_settled_at, quiescent=quiescent,
                has_pending_local_ops=has_pending_local_ops, is_l4=is_l4,
                privacy_blocked=privacy_blocked)
    for key, limit in _TEXT_LIMITS.items():
        # Keep valid source links and git newlines; only conversation fields need scrubbing.
        value = content[key]
        if key in ('title', 'rolling_summary'):
            value = _safe_completion_evidence(value)
        item[key] = _text(value, limit)
    for key in _LIST_FIELDS:
        if not isinstance(content[key], (list, tuple)):
            raise ValueError('invalid checkpoint list')
    item['dirty_files'] = [_text(v, 512) for v in content['dirty_files'][:MAX_DIRTY_FILES]]
    turns = []
    for turn in content['recent_turns'][-MAX_RECENT_TURNS:]:
        if not isinstance(turn, dict) or turn.get('role') not in ('user', 'assistant'):
            raise ValueError('invalid recent turn')
        turns.append({'role': turn['role'],
                      'text': _text(_safe_completion_evidence(turn.get('text')), MAX_TURN_TEXT_LEN)})
    item['recent_turns'] = turns
    item['entity_anchors'] = list(dict.fromkeys(
        v for v in content['entity_anchors'] if isinstance(v, str) and _ANCHOR.fullmatch(v)
    ))[:100]
    item['external_receipts'] = [_bounded_meta(v) for v in content['external_receipts'][:MAX_EXTERNAL_RECEIPTS]]
    if not isinstance(content['raw_meta'], dict):
        raise ValueError('invalid checkpoint metadata')
    item['raw_meta'] = _bounded_meta(content['raw_meta'])
    texts = tuple(_strings(item))
    l4 = bool(detect_l4_in_text(*texts))
    private = has_hardcoded_secret_marker(*texts)
    if l4 or private:
        return build_restricted_checkpoint(**identity, is_l4=l4, privacy_blocked=private)
    item['integrity_ok'] = True
    item['integrity_sha256'] = compute_checkpoint_integrity_sha256(item)
    for field in ('raw_meta', 'external_receipts', 'dirty_files', 'entity_anchors',
                  'diff_stat', 'recent_turns', 'rolling_summary'):
        if len(_encode(item)) <= MAX_SINGLE_CHECKPOINT_BYTES:
            break
        item[field] = {} if field == 'raw_meta' else [] if field in _LIST_FIELDS else ''
        item['integrity_sha256'] = compute_checkpoint_integrity_sha256(item)
    return validate_checkpoint(item)


def validate_checkpoint(item: dict) -> dict:
    if not isinstance(item, dict) or item.keys() != _REQUIRED:
        raise ValueError('invalid checkpoint fields')
    if (item['node'] not in ('mac', 'devbox') or not isinstance(item['session_id'], str)
            or not _SESSION_ID.fullmatch(item['session_id'])):
        raise ValueError('invalid checkpoint identity')
    for key, minimum in (('checkpoint_version', 1), ('updated_at', 1), ('turn_settled_at', 0)):
        if type(item[key]) is not int or item[key] < minimum:
            raise ValueError('invalid checkpoint time or version')
    if any(type(item[k]) is not bool for k in _BOOL_FIELDS):
        raise ValueError('invalid checkpoint flag')
    for key, limit in _TEXT_LIMITS.items():
        if not isinstance(item[key], str) or _text(item[key], limit) != item[key]:
            raise ValueError('invalid checkpoint text')
    if item['source_url'] and not validate_http_url(item['source_url']):
        raise ValueError('invalid checkpoint source URL')
    for key, limit in (('dirty_files', MAX_DIRTY_FILES), ('recent_turns', MAX_RECENT_TURNS),
                       ('entity_anchors', 100), ('external_receipts', MAX_EXTERNAL_RECEIPTS)):
        if not isinstance(item[key], list) or len(item[key]) > limit:
            raise ValueError('invalid checkpoint list')
    if any(not isinstance(v, str) or _text(v, 512) != v for v in item['dirty_files']):
        raise ValueError('invalid dirty file')
    if any(not isinstance(v, str) or not _ANCHOR.fullmatch(v) for v in item['entity_anchors']):
        raise ValueError('invalid entity anchor')
    for turn in item['recent_turns']:
        if (not isinstance(turn, dict) or turn.keys() != {'role', 'text'}
                or turn['role'] not in ('user', 'assistant')
                or not isinstance(turn['text'], str)
                or _text(turn['text'], MAX_TURN_TEXT_LEN) != turn['text']):
            raise ValueError('invalid recent turn')
    if not isinstance(item['raw_meta'], dict) or not verify_checkpoint_integrity(item) or not item['integrity_ok']:
        raise ValueError('invalid checkpoint integrity or metadata')
    if len(_encode(item)) > MAX_SINGLE_CHECKPOINT_BYTES:
        raise ValueError('checkpoint exceeds byte limit')
    l4, secret, _ = checkpoint_has_sensitive_content(item)
    if (l4 or secret or item['privacy_blocked']) and not is_restricted_checkpoint_header(item):
        raise ValueError('restricted checkpoint contains content')
    return item


def build_checkpoints_payload(source_node: str, checkpoints) -> dict:
    if source_node not in ('mac', 'devbox'):
        raise ValueError('invalid checkpoint source node')
    items = list(checkpoints)
    if not 1 <= len(items) <= MAX_CHECKPOINT_BATCH:
        raise ValueError('invalid checkpoint count')
    seen = set()
    for item in items:
        validate_checkpoint(item)
        if item['node'] != source_node or item['session_id'] in seen:
            raise ValueError('checkpoint node mismatch or duplicate session')
        seen.add(item['session_id'])
    payload = {'schema_version': CHECKPOINT_SCHEMA_VERSION, 'source_node': source_node,
               'checkpoints': items}
    if len(_encode(payload)) > MAX_CHECKPOINT_REQUEST_BYTES:
        raise ValueError('checkpoint request exceeds byte limit')
    return payload
