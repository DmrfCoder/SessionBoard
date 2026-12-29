"""Antigravity state the board keeps: hook waits, stop requests, preferences, launches, the
transport mode (desktop app or CLI), the sidecar queue, restored follow-ups and the /health status."""
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import time

import antigravity_followups as antigravity_queue
import antigravity_launch
import antigravity_sessions
import app_server_bridge
import cli_continuations
from confirmation_gate import pending_board_request

from tatai import identity, paths, storage
from tatai.core.prompts import editable_prompt
from tatai.hosts.antigravity.sidecar import AntigravitySidecarQueue
from tatai.hosts.origins import antigravity_transport_for_origin, resolve_session_origin
from tatai.storage.stores import _read_kv
from tatai.storage.wal_keeper import db_and_wal_signature, file_signature

_DESKTOP_DISPATCH_LOCKS = tuple(threading.Lock() for _ in range(64))


def antigravity_desktop_dispatch_lock(session_id):
    """Serialize dispatch and explicit stop without holding the board lock across dispatch."""
    return _DESKTOP_DISPATCH_LOCKS[hash(session_id) % len(_DESKTOP_DISPATCH_LOCKS)]


def antigravity_waits(board):
    waits = getattr(board, 'antigravity_waits', None)
    if waits is None:
        waits = board.antigravity_waits = antigravity_queue.Waits()
    return waits


def antigravity_stops(board):
    stops = getattr(board, 'antigravity_stop_requests', None)
    if stops is None:
        stops = board.antigravity_stop_requests = {}
    return stops


def antigravity_desktop_takeovers(board):
    """Track desktop question handoffs under board.lock independently of persisted sessions."""
    takeovers = getattr(board, '_antigravity_desktop_takeovers', None)
    if takeovers is None:
        takeovers = board._antigravity_desktop_takeovers = {}
    return takeovers


def active_antigravity_desktop_takeover(board, session_id):
    """Return an unexpired handoff under board.lock, pruning expired entries."""
    takeovers = antigravity_desktop_takeovers(board)
    takeover = takeovers.get(session_id)
    if takeover is not None and takeover['expires_at'] <= time.time():
        takeovers.pop(session_id)
        return None
    return takeover


def antigravity_prefs(board):
    prefs = getattr(board, 'antigravity_prefs', None)
    if prefs is None:
        prefs = board.antigravity_prefs = antigravity_queue.Preferences(paths.DATA_DIR / 'antigravity-prefs.json')
    return prefs


def antigravity_launches(board):
    launches = getattr(board, 'antigravity_launches', None)
    if launches is None:
        launches = board.antigravity_launches = {}
    return launches


ANTIGRAVITY_TRANSPORT_MODES = frozenset({'app', 'cli'})
_TRANSPORT_CACHE_LOCK = threading.Lock()
_TRANSPORT_WRITE_GEN = 0
_TRANSPORT_CACHE = {'fp': None, 'mode': 'app'}
TEAM_AIDEN_GEMINI_KV_KEY = 'team_aiden_gemini'
_TEAM_AIDEN_GEMINI_CACHE_LOCK = threading.Lock()
_TEAM_AIDEN_GEMINI_CACHE = {'fp': None, 'enabled': False}


def _transport_fingerprint(base):
    return (
        str(base),
        db_and_wal_signature(storage.db_path(base)),
        file_signature(base / 'antigravity-transport.json'),
        _TRANSPORT_WRITE_GEN,
    )


def get_antigravity_transport_mode(data_dir=None):
    """Read Antigravity transport mode ('app' default, or 'cli'); never writes on read."""
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    with _TRANSPORT_CACHE_LOCK:
        fp = _transport_fingerprint(base)
        if _TRANSPORT_CACHE['fp'] == fp:
            return _TRANSPORT_CACHE['mode']
    mode = 'app'
    try:
        raw = storage.get_kv(base, 'antigravity_transport')
        candidate = raw.get('mode') if isinstance(raw, dict) else None
        if candidate in ANTIGRAVITY_TRANSPORT_MODES:
            mode = candidate
    except (OSError, ValueError):
        mode = 'app'
    with _TRANSPORT_CACHE_LOCK:
        if _TRANSPORT_WRITE_GEN == fp[3]:
            _TRANSPORT_CACHE['fp'] = _transport_fingerprint(base)
            _TRANSPORT_CACHE['mode'] = mode
    return mode


def effective_antigravity_transport(task, *, transcript_hint=None, lookup_transcript=True, data_dir=None, global_mode=None):
    """Resolve effective follow-up transport ('app' or 'cli') for one Antigravity session (G1).

    `antigravity_cli` sessions and IDE (`sub_origin='ide'`) sessions always route
    to `'cli'` regardless of the global transport switch; regular Desktop 2.0
    App sessions follow `global_mode` (or `get_antigravity_transport_mode`).
    """
    row = task if isinstance(task, dict) else {}
    tpath = transcript_hint or row.get('transcript_path')
    if tpath is None and lookup_transcript and row.get('endpoint') != 'antigravity_cli':
        native = row.get('native_session_id')
        if native:
            tpath = antigravity_sessions.find_transcript(native)
    info = resolve_session_origin(row, transcript_path=tpath)
    mode = global_mode if global_mode in ANTIGRAVITY_TRANSPORT_MODES else get_antigravity_transport_mode(data_dir=data_dir)
    return antigravity_transport_for_origin(info, global_mode=mode)


def set_antigravity_transport_mode(mode, data_dir=None):
    """Validate and atomically persist Antigravity transport mode ('app' or 'cli')."""
    global _TRANSPORT_WRITE_GEN
    if mode not in ANTIGRAVITY_TRANSPORT_MODES:
        raise ValueError('Antigravity 通道只能是 app 或 cli')
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    storage.set_kv(base, 'antigravity_transport', {'mode': mode, 'updated_at': time.time()})
    with _TRANSPORT_CACHE_LOCK:
        _TRANSPORT_WRITE_GEN += 1
        _TRANSPORT_CACHE['fp'] = None
    return mode


def get_team_aiden_gemini_enabled(data_dir=None):
    """Retired switch: historical KV values must never reroute private Gemini roles."""
    return False


def set_team_aiden_gemini_enabled(enabled, data_dir=None):
    if not isinstance(enabled, bool):
        raise ValueError('enabled 必须是布尔值')
    base = Path(data_dir) if data_dir is not None else paths.DATA_DIR
    storage.set_kv(base, TEAM_AIDEN_GEMINI_KV_KEY, {'enabled': enabled, 'updated_at': time.time()})
    with _TEAM_AIDEN_GEMINI_CACHE_LOCK:
        _TEAM_AIDEN_GEMINI_CACHE['fp'] = None
    return enabled


def get_team_aiden_gemini_status(data_dir=None):
    """Report local prerequisites without starting a process or probing the gateway."""
    enabled = get_team_aiden_gemini_enabled(data_dir)
    gateway_configured = bool(app_server_bridge._read_aiden_gw_config())
    try:
        codex_cli_available = bool(app_server_bridge.resolve_codex_cli())
    except (app_server_bridge.BridgeError, OSError):
        codex_cli_available = False
    available = gateway_configured and codex_cli_available
    reason = ''
    if not gateway_configured:
        reason = '本机未配置 Aiden 网关。'
    elif not codex_cli_available:
        reason = '本机找不到 Codex CLI。'
    return {
        'enabled': enabled,
        'available': available,
        'active': enabled and available,
        'gateway_configured': gateway_configured,
        'codex_cli_available': codex_cli_available,
        'model': app_server_bridge.AIDEN_GEMINI_MODEL,
        'wire_model': app_server_bridge.AIDEN_NEON_MODEL,
        'reason': reason,
    }


def _antigravity_sidecar_configured(gemini_home=None):
    """Read-only check of ~/.gemini/config/config.json for session-board-antigravity/app_bridge."""
    try:
        base = Path(gemini_home) if gemini_home is not None else (Path.home() / '.gemini')
        cfg = json.loads((base / 'config' / 'config.json').read_text(encoding='utf-8'))
        sidecars = cfg.get('sidecars') if isinstance(cfg, dict) else None
        if not isinstance(sidecars, dict):
            return False
        entry = sidecars.get(identity.ANTIGRAVITY_SIDECAR_ID)
        if isinstance(entry, dict):
            return entry.get('enabled') is not False
        return bool(entry)
    except (OSError, ValueError):
        return False


def desktop_orchestration_mcp_ready(gemini_home=None):
    """Read-only check whether the installed Antigravity plugin exposes `tower_orchestration` MCP."""
    try:
        base = Path(gemini_home) if gemini_home is not None else (Path.home() / '.gemini')
        mcp_path = base / 'config' / 'plugins' / identity.ANTIGRAVITY_PLUGIN / 'mcp_config.json'
        if mcp_path.is_symlink() or not mcp_path.is_file():
            return False
        cfg = json.loads(mcp_path.read_text(encoding='utf-8'))
        servers = cfg.get('mcpServers') if isinstance(cfg, dict) else None
        entry = servers.get('tower_orchestration') if isinstance(servers, dict) else None
        return isinstance(entry, dict) and isinstance(entry.get('command'), str) and bool(entry['command'].strip())
    except (OSError, ValueError):
        return False


def antigravity_sidecar(board):
    queue = getattr(board, 'antigravity_sidecar', None)
    if queue is None:
        queue = board.antigravity_sidecar = AntigravitySidecarQueue()
    return queue


def _latest_antigravity_assistant_text(board, session_id, native_id=None, transcript_hint=None):
    path = transcript_hint
    if not path:
        with board.lock:
            path = getattr(board, 'antigravity_transcripts', {}).get(session_id)
            if not native_id:
                native_id = (board.sessions.get(session_id) or {}).get('native_session_id')
    chosen = antigravity_sessions.find_transcript(native_id, path) if native_id else antigravity_sessions.preferred_transcript(path)
    if chosen is None:
        return ''
    items, _ = antigravity_sessions.read_messages(chosen, 0)
    for item in reversed(items):
        if item.get('role') == 'assistant' and not item.get('tool_only') and isinstance(item.get('text'), str) and item['text'].strip():
            return item['text'].strip()
    return ''


def antigravity_is_headless(board, session_id, launch_id=None):
    """Whether this Antigravity session was launched in background CLI (`agy`) by this board.

    Caller must hold `board.lock`.
    """
    task = board.sessions.get(session_id) or {}
    effective_launch = launch_id or task.get('launch_id')
    return antigravity_launch.board_launched(effective_launch, paths.DATA_DIR / 'antigravity-launch')


def restore_antigravity_followup(board, session_id):
    """Rebuild Antigravity request tracking from our durable queue while holding board.lock."""
    state = board.followups.get(session_id)
    if state is not None:
        return state
    item = antigravity_queue.latest_request(session_id)
    if item is None:
        return None
    pending = pending_board_request(session_id) or {}
    phase = pending.get('phase')
    status = {'queued': 'waiting_session', 'delivered': 'running', 'completed': 'completed',
              'canceled': 'canceled', 'uncertain': 'failed'}[item['state']]
    state = {'provider': 'antigravity', 'status': status, 'client_request_id': item['request_id'],
             'submitted_at': item['created_at'], 'updated_at': item['updated_at'],
             'original_prompt': editable_prompt(pending.get('prompt', item['prompt'])), 'approval': None,
             'confirmation_stage': 'restating' if phase in {'restating', 'awaiting'} else
                                   'executing' if phase == 'approved' else None,
             'confirmation_pending': phase == 'awaiting',
             'error': ('投递结果不确定：请在 Antigravity 中核对，系统已停止重发'
                       if item['state'] == 'uncertain' else item.get('error'))}
    board.followups[session_id] = state
    return state


_integration_config_lock = threading.Lock()
_integration_config_cache = None


def _antigravity_plugin_enabled():
    global _integration_config_cache
    path = paths.DATA_DIR / 'antigravity-integration.json'
    with _integration_config_lock:
        signature = file_signature(path)
        key = (path, signature)
        if _integration_config_cache is not None and _integration_config_cache[0] == key:
            return _integration_config_cache[1]
        if signature is None:
            enabled = False
        else:
            try:
                state = json.loads(path.read_text(encoding='utf-8'))
            except OSError:
                return False
            except ValueError:
                state = None
            enabled = bool(isinstance(state, dict) and (state.get('enabled') or state.get('desired_enabled')))
        if signature == file_signature(path):
            _integration_config_cache = (key, enabled)
        return enabled


def antigravity_status(board):
    from tatai.hosts.antigravity import app as _agy_app
    plugin_enabled = _antigravity_plugin_enabled()
    mode = get_antigravity_transport_mode()
    direct_ready = _agy_app.direct_bridge_available()
    sidecar_connected = bool(direct_ready or antigravity_sidecar(board).is_connected())
    sidecar_configured = bool(direct_ready or _antigravity_sidecar_configured())
    child_ids = cli_continuations.all_child_ids()
    with board.lock:
        tasks = [task for task in board.sessions.values()
                 if task.get('provider') == 'antigravity' and task.get('session_id') not in child_ids]
        count = len(tasks)
        running = sum(1 for task in tasks if task.get('status') == 'running')
    return {'provider': 'antigravity',
            'transport_mode': mode,
            'transport': 'app+hooks' if mode == 'app' else 'cli+hooks',
            'sidecar_connected': sidecar_connected,
            'sidecar_send_model': antigravity_sidecar(board).supports_send_model(),
            'sidecar_configured': sidecar_configured,
            'sidecar_title': identity.ANTIGRAVITY_SIDECAR_TITLE,
            'plugin_enabled': plugin_enabled,
            'status': 'hooks_observed' if count else ('plugin_enabled' if plugin_enabled else 'not_connected'),
            'sessions': count, 'running': running, 'standby': 0, 'followup': True}
