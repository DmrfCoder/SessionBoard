"""Session origin and endpoint classification (decisions.md D12).

Every observed or board-created session carries:
- ``origin``: how the session was created (``app`` / ``cli`` / ``sdk`` / ``board``)
- ``endpoint``: which of the seven host endpoints it belongs to, strictly aligned
  with ``tatai.core.approvals.model.ENDPOINTS``
- optional ``sub_origin``: finer distinction within an endpoint (currently
  ``'ide'`` for Antigravity IDE conversations stored under ``antigravity-ide``)

This module is pure and depends only on the standard library and the approval
vocabulary (layer 3), so every host adapter, persistence helper and core module
can share one source of truth without circular imports.
"""
import json
from pathlib import Path

from tatai.core.approvals.model import ENDPOINTS

ORIGINS = ('app', 'cli', 'sdk', 'board')
SUB_ORIGINS = ('ide',)
PROVIDERS = ('codex', 'claude', 'antigravity', 'trae')

PROVIDER_ENDPOINTS = {
    'codex': ('codex_app', 'codex_cli'),
    'claude': ('claude_app', 'claude_cli'),
    'antigravity': ('antigravity_app', 'antigravity_cli'),
    'trae': ('trae',),
}

ENDPOINT_PROVIDER = {
    endpoint: provider
    for provider, endpoints in PROVIDER_ENDPOINTS.items()
    for endpoint in endpoints
}

# Valid (origin, endpoint) combinations per endpoint.
_VALID_ENDPOINT_ORIGINS = {
    'codex_app': frozenset({'app'}),
    'codex_cli': frozenset({'cli', 'sdk', 'board'}),
    'claude_app': frozenset({'app'}),
    'claude_cli': frozenset({'cli', 'sdk', 'board'}),
    'antigravity_app': frozenset({'app', 'board'}),
    'antigravity_cli': frozenset({'cli', 'sdk', 'board'}),
    'trae': frozenset({'app'}),
}

# Originators written by this board's own Codex App Server client.
CODEX_BOARD_ORIGINATORS = frozenset({
    'codex-session-board',
    'session-board',
    'tatai',
})

ANTIGRAVITY_APP_DIR_NAMES = ('antigravity-cli', 'antigravity-ide', 'antigravity')


def _clean_str(value):
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return None


def is_valid_origin_pair(provider, origin, endpoint):
    """True when `(origin, endpoint)` is valid and consistent for `provider`."""
    if provider not in PROVIDER_ENDPOINTS:
        return False
    if origin not in ORIGINS or endpoint not in PROVIDER_ENDPOINTS[provider]:
        return False
    return origin in _VALID_ENDPOINT_ORIGINS[endpoint]


def antigravity_dir_from_path(transcript_path):
    """Extract 'antigravity-cli', 'antigravity-ide', or 'antigravity' from a path."""
    if not transcript_path:
        return None
    parts = Path(transcript_path).parts
    for name in ANTIGRAVITY_APP_DIR_NAMES:
        if name in parts:
            return name
    return None


def read_codex_session_meta(rollout_path, max_lines=16):
    """Best-effort read of `(originator, source)` from a Codex rollout's session_meta."""
    if not rollout_path:
        return None, None
    try:
        with Path(rollout_path).open('rb') as stream:
            for _ in range(max_lines):
                raw = stream.readline(256 * 1024)
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(record, dict) or record.get('type') != 'session_meta':
                    continue
                payload = record.get('payload')
                if not isinstance(payload, dict):
                    continue
                source = payload.get('source')
                if payload.get('thread_source') == 'subagent' or (isinstance(source, dict) and 'subagent' in source):
                    continue
                originator = _clean_str(payload.get('originator'))
                source_text = _clean_str(source) if isinstance(source, str) else None
                return originator, source_text
    except OSError:
        return None, None
    return None, None


def read_claude_first_entrypoint(transcript_path, max_lines=32):
    """Best-effort read of the first non-sidechain `entrypoint` in a Claude transcript."""
    if not transcript_path:
        return None
    try:
        with Path(transcript_path).open('rb') as stream:
            for _ in range(max_lines):
                raw = stream.readline(256 * 1024)
                if not raw:
                    break
                try:
                    record = json.loads(raw)
                except (UnicodeDecodeError, ValueError):
                    continue
                if not isinstance(record, dict) or record.get('isSidechain'):
                    continue
                ep = _clean_str(record.get('entrypoint'))
                if ep:
                    return ep
    except OSError:
        return None
    return None


def classify_codex(
    *,
    originator=None,
    source=None,
    created_by_board=False,
    existing_origin=None,
    existing_endpoint=None,
):
    """Classify a Codex session into `{'origin', 'endpoint', 'sub_origin'}`."""
    orig_text = _clean_str(originator)
    src_text = _clean_str(source)
    if created_by_board:
        return {'origin': 'board', 'endpoint': 'codex_cli', 'sub_origin': None}
    if orig_text is not None:
        if orig_text == 'Codex Desktop':
            return {'origin': 'app', 'endpoint': 'codex_app', 'sub_origin': None}
        if orig_text == 'codex_exec':
            return {'origin': 'sdk', 'endpoint': 'codex_cli', 'sub_origin': None}
        if orig_text in CODEX_BOARD_ORIGINATORS:
            return {'origin': 'board', 'endpoint': 'codex_cli', 'sub_origin': None}
        return {'origin': 'cli', 'endpoint': 'codex_cli', 'sub_origin': None}
    if src_text is not None:
        if src_text == 'vscode':
            return {'origin': 'app', 'endpoint': 'codex_app', 'sub_origin': None}
        if src_text == 'exec':
            return {'origin': 'sdk', 'endpoint': 'codex_cli', 'sub_origin': None}
        if src_text == 'cli':
            return {'origin': 'cli', 'endpoint': 'codex_cli', 'sub_origin': None}
    if is_valid_origin_pair('codex', existing_origin, existing_endpoint):
        return {'origin': existing_origin, 'endpoint': existing_endpoint, 'sub_origin': None}
    return {'origin': 'app', 'endpoint': 'codex_app', 'sub_origin': None}


def classify_claude(
    *,
    desktop_local_id=None,
    entrypoint=None,
    created_by_board=False,
    existing_origin=None,
    existing_endpoint=None,
):
    """Classify a Claude session into `{'origin', 'endpoint', 'sub_origin'}`."""
    if _clean_str(desktop_local_id):
        return {'origin': 'app', 'endpoint': 'claude_app', 'sub_origin': None}
    ep = _clean_str(entrypoint)
    if ep == 'claude-desktop':
        return {'origin': 'app', 'endpoint': 'claude_app', 'sub_origin': None}
    if created_by_board:
        return {'origin': 'board', 'endpoint': 'claude_cli', 'sub_origin': None}
    if ep == 'sdk-cli':
        return {'origin': 'sdk', 'endpoint': 'claude_cli', 'sub_origin': None}
    if ep is not None:
        return {'origin': 'cli', 'endpoint': 'claude_cli', 'sub_origin': None}
    if is_valid_origin_pair('claude', existing_origin, existing_endpoint):
        return {'origin': existing_origin, 'endpoint': existing_endpoint, 'sub_origin': None}
    return {'origin': 'cli', 'endpoint': 'claude_cli', 'sub_origin': None}


def classify_antigravity(
    *,
    transcript_path=None,
    app_dir=None,
    created_by_board=False,
    launch_transport=None,
    existing_origin=None,
    existing_endpoint=None,
    existing_sub_origin=None,
):
    """Classify an Antigravity session into `{'origin', 'endpoint', 'sub_origin'}`."""
    path_dir = antigravity_dir_from_path(transcript_path)
    effective_dir = path_dir or (_clean_str(app_dir) if _clean_str(app_dir) in ANTIGRAVITY_APP_DIR_NAMES else None)

    if effective_dir == 'antigravity-cli':
        return {
            'origin': 'board' if created_by_board else 'cli',
            'endpoint': 'antigravity_cli',
            'sub_origin': None,
        }
    if launch_transport == 'app_sidecar':
        return {'origin': 'board', 'endpoint': 'antigravity_app', 'sub_origin': None}
    if launch_transport == 'cli':
        return {'origin': 'board', 'endpoint': 'antigravity_cli', 'sub_origin': None}
    if effective_dir == 'antigravity-ide':
        return {
            'origin': 'board' if created_by_board else 'app',
            'endpoint': 'antigravity_app',
            'sub_origin': 'ide',
        }
    if effective_dir == 'antigravity':
        return {
            'origin': 'board' if created_by_board else 'app',
            'endpoint': 'antigravity_app',
            'sub_origin': None,
        }
    if is_valid_origin_pair('antigravity', existing_origin, existing_endpoint):
        sub = existing_sub_origin if (existing_endpoint == 'antigravity_app' and existing_sub_origin in SUB_ORIGINS) else None
        return {'origin': existing_origin, 'endpoint': existing_endpoint, 'sub_origin': sub}
    if created_by_board:
        # Legacy persisted board-created Antigravity record without a known CLI path:
        # treat conservatively as antigravity_app so G3 handoff runs instead of a
        # broken `agy --conversation <desktop-id>` call.
        return {'origin': 'board', 'endpoint': 'antigravity_app', 'sub_origin': None}
    return {'origin': 'app', 'endpoint': 'antigravity_app', 'sub_origin': None}


def classify_trae():
    """Classify a TRAE session (IDE-only, fixed `origin='app'`, `endpoint='trae'`)."""
    return {'origin': 'app', 'endpoint': 'trae', 'sub_origin': None}


def resolve_session_origin(
    task,
    *,
    transcript_path=None,
    rollout_path=None,
    originator=None,
    source=None,
    entrypoint=None,
    app_dir=None,
    launch_transport=None,
    force_probe=False,
):
    """Derive `{'origin', 'endpoint', 'sub_origin'}` for any session dict.

    Disk reads (`read_codex_session_meta` / `read_claude_first_entrypoint`) only
    happen when `rollout_path` or `transcript_path` is explicitly supplied AND
    either `force_probe` is True or valid origin/endpoint have not been set yet.
    """
    row = task if isinstance(task, dict) else {}
    provider = row.get('provider') if row.get('provider') in PROVIDERS else 'codex'
    existing_origin = row.get('origin')
    existing_endpoint = row.get('endpoint')
    existing_sub_origin = row.get('sub_origin')
    created_by_board = bool(row.get('created_by_board'))

    if provider == 'trae':
        return classify_trae()

    if provider == 'codex':
        eff_originator = originator if originator is not None else row.get('originator')
        eff_source = source if source is not None else row.get('source')
        if not created_by_board and eff_originator is None and eff_source is None and rollout_path:
            if force_probe or not is_valid_origin_pair('codex', existing_origin, existing_endpoint):
                eff_originator, eff_source = read_codex_session_meta(rollout_path)
        return classify_codex(
            originator=eff_originator,
            source=eff_source,
            created_by_board=created_by_board,
            existing_origin=existing_origin,
            existing_endpoint=existing_endpoint,
        )

    if provider == 'claude':
        desktop_local_id = row.get('desktop_local_id')
        eff_ep = entrypoint if entrypoint is not None else row.get('entrypoint')
        if not _clean_str(desktop_local_id) and eff_ep is None and not created_by_board and transcript_path:
            if force_probe or not is_valid_origin_pair('claude', existing_origin, existing_endpoint):
                eff_ep = read_claude_first_entrypoint(transcript_path)
        return classify_claude(
            desktop_local_id=desktop_local_id,
            entrypoint=eff_ep,
            created_by_board=created_by_board,
            existing_origin=existing_origin,
            existing_endpoint=existing_endpoint,
        )

    # provider == 'antigravity'
    eff_path = transcript_path or row.get('transcript_path')
    eff_app_dir = app_dir or row.get('app_dir')
    return classify_antigravity(
        transcript_path=eff_path,
        app_dir=eff_app_dir,
        created_by_board=created_by_board,
        launch_transport=launch_transport,
        existing_origin=existing_origin,
        existing_endpoint=existing_endpoint,
        existing_sub_origin=existing_sub_origin,
    )


def apply_session_origin(task, **hints):
    """Compute origin/endpoint/sub_origin and write them onto `task` in place.

    Returns True when any of the fields changed on `task`.
    """
    info = resolve_session_origin(task, **hints)
    changed = False
    if task.get('origin') != info['origin']:
        task['origin'] = info['origin']
        changed = True
    if task.get('endpoint') != info['endpoint']:
        task['endpoint'] = info['endpoint']
        changed = True
    sub = info.get('sub_origin')
    if sub:
        if task.get('sub_origin') != sub:
            task['sub_origin'] = sub
            changed = True
    elif 'sub_origin' in task:
        task.pop('sub_origin', None)
        changed = True
    return changed


def antigravity_transport_for_origin(origin_info, global_mode='app'):
    """Resolve effective follow-up transport ('app' or 'cli') for Antigravity (G1).

    - `antigravity_cli` sessions ALWAYS route to `'cli'`, even when global mode
      is the default `'app'`.
    - Antigravity IDE sessions (`sub_origin == 'ide'`) also route to `'cli'`
      because Desktop 2.0's Sidecar `agentapi` does not own IDE conversations.
    - Regular Antigravity 2.0 App sessions follow `global_mode` (`'app'` or `'cli'`).
    """
    endpoint = origin_info.get('endpoint') if isinstance(origin_info, dict) else None
    sub_origin = origin_info.get('sub_origin') if isinstance(origin_info, dict) else None
    if endpoint == 'antigravity_cli' or sub_origin == 'ide':
        return 'cli'
    return 'cli' if global_mode == 'cli' else 'app'


def effective_session_transport(task, *, antigravity_mode='app', transcript_path=None, rollout_path=None,
                                origin_info=None):
    """Return the effective board follow-up transport label for any session."""
    row = task if isinstance(task, dict) else {}
    provider = row.get('provider') if row.get('provider') in PROVIDERS else 'codex'
    if provider == 'antigravity':
        if origin_info is None:
            origin_info = resolve_session_origin(row, transcript_path=transcript_path)
        return antigravity_transport_for_origin(origin_info, global_mode=antigravity_mode)
    if provider == 'claude':
        return 'cli'
    if provider == 'trae':
        return 'native_bridge'
    return 'app_server'
