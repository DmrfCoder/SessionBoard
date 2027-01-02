"""Pure structured-contract preservation and delivery ownership predicates."""
import json
import os
import posixpath

_STRUCTURED_KEYS = frozenset({
    'file_boundaries', 'files', 'scope', 'scope_paths', 'verify_commands', 'verify_cmd',
    'slices', 'milestones', 'remaining_waves', 'next_waves', 'pending_waves',
    'remaining_milestones', 'return_to_coordinator', 'auto_steward_handoff',
})
_TEXT_KEYS = frozenset({'essence', 'invariants', 'cross_slice_contracts',
                        'root_cause_or_exception', 'notes', 'description'})


def spec_looks_like_json(spec_text: str) -> bool:
    return isinstance(spec_text, str) and (spec_text.lstrip().startswith('{')
                                          or '```json' in spec_text.lower())


def _json_object(text):
    if not isinstance(text, str):
        return None
    candidates = [text]
    offset = 0
    while (start := text.find('```', offset)) >= 0:
        newline = text.find('\n', start + 3)
        if newline < 0:
            break
        end = text.find('```', newline + 1)
        if end < 0:
            break
        if text[start + 3:newline].strip().lower() == 'json':
            candidates.append(text[newline + 1:end])
        offset = end + 3
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict):
            return value
    return None


def compact_json_spec_text(spec_text: str, *, limit: int = 4000) -> str:
    payload = _json_object(spec_text)
    if payload is None:
        return ''
    dump = lambda value: json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    compact = dump(payload)
    if len(compact) <= limit:
        return compact
    # Never sacrifice structure to satisfy a text budget. If structure alone
    # exceeds the budget, return it intact and let the caller retain it whole.
    projection = {key: value for key, value in payload.items()
                  if key in _STRUCTURED_KEYS or (key not in _TEXT_KEYS
                                                and not isinstance(value, str))}
    for key, value in payload.items():
        if key in projection:
            continue
        low, high, best = 0, len(value) if isinstance(value, str) else 0, None
        while low <= high:
            size = (low + high) // 2
            candidate = value[:size] if isinstance(value, str) else value
            if len(dump(dict(projection, **{key: candidate}))) <= limit:
                best, low = candidate, size + 1
            else:
                high = size - 1
        if best is not None:
            projection[key] = best
    return dump(projection)


def spec_has_pending_waves(payload) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get('auto_steward_handoff') is False or payload.get('return_to_coordinator') is True:
        return True
    for key in ('remaining_waves', 'next_waves', 'pending_waves', 'remaining_milestones'):
        value = payload.get(key)
        if ((isinstance(value, (list, tuple, dict, str)) and bool(value))
                or (isinstance(value, int) and not isinstance(value, bool) and value > 0)):
            return True
    milestones = payload.get('milestones')
    if isinstance(milestones, list):
        for item in milestones:
            if isinstance(item, dict) and (
                    str(item.get('status') or '').strip().lower() in {'pending', 'planned', 'todo', 'deferred', 'next'}
                    or item.get('completed') is False or item.get('current') is False):
                return True
    return spec_has_pending_waves(payload.get('spec'))


def should_return_steward_without_delivery(*, steward_active: bool, current_role_id: str,
                                         steward_role_id: str, has_delivery_tag: bool,
                                         turn_has_code_changes: bool, worktree_expects_delivery: bool,
                                         turn_read_only: bool = False,
                                         is_internal_control_turn: bool = False) -> bool:
    return bool(steward_active and current_role_id and current_role_id == steward_role_id
                and worktree_expects_delivery and turn_has_code_changes and not has_delivery_tag
                and not turn_read_only and not is_internal_control_turn)


def canonical_boundary_path(value, *, workspace_roots=(), allow_external=False,
                            realpath_fn=os.path.realpath) -> tuple[str, str]:
    """Keep workspace-relative and explicitly external identities separate."""
    value = str(value).strip().strip('`"\'').removesuffix(' (已删除/还原)').strip().strip('`"\'')
    if not value or any(ch in value for ch in ('\0', '\\', ':')) or '..' in value.split('/'):
        return '', ''
    if value.startswith('~/'):
        value = os.path.expanduser(value)
        if value.startswith('~'):
            return '', ''
    if os.path.isabs(value):
        try:
            target = realpath_fn(value)
            for root in workspace_roots:
                if not root:
                    continue
                base = realpath_fn(root)
                if os.path.commonpath((base, target)) == base and target != base:
                    return 'rel', os.path.relpath(target, base).replace(os.sep, '/')
        except (OSError, ValueError, TypeError):
            return '', ''
        return ('ext', target.rstrip('/')) if allow_external and target not in ('', '/') else ('', '')
    normalized = posixpath.normpath(value)
    return ('', '') if normalized in ('.', '..') or normalized.startswith('../') else ('rel', normalized)


def boundary_path_matches(observed_kind, observed_path, bound_kind, bound_path) -> bool:
    return (observed_kind == bound_kind and observed_kind in ('rel', 'ext')
            and (observed_path == bound_path or observed_path.startswith(bound_path + '/')))


def path_covered_by_boundaries(path, boundaries, *, workspace_roots=(), allow_external=True,
                               realpath_fn=os.path.realpath) -> bool:
    observed = canonical_boundary_path(path, workspace_roots=workspace_roots,
                                      allow_external=allow_external, realpath_fn=realpath_fn)
    return any(boundary_path_matches(*observed, *canonical_boundary_path(
        bound, workspace_roots=workspace_roots, allow_external=allow_external,
        realpath_fn=realpath_fn)) for bound in boundaries)


def is_test_boundary(path):
    name = posixpath.basename(path)
    return (path in ('tests', 'test') or path.endswith('/tests')
            or path.startswith(('tests/', 'test/')) or '/tests/' in path or name.startswith('test_')
            or '_test.' in name or '.test.' in name or '.spec.' in name)
