"""The Antigravity desktop app as a follow-up channel: waking it in the background, sending a follow-up
through the sidecar, failing sends nobody claimed, and binding a new-conversation launch to its id."""
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

import followup_outbox
import session_hosts

from tatai.core.followup_state import _set_followup_state
from tatai.core.ids import UUID_TEXT
from tatai.core.observed import persist_observed
from tatai.core.prompts import editable_prompt
from tatai.hosts.antigravity.state import antigravity_launches, antigravity_sidecar, antigravity_stops


ANTIGRAVITY_APP_PATH = '/Applications/Antigravity.app'
ANTIGRAVITY_WAKE_ENABLED = True
SIDE_CAR_CLAIM_TIMEOUT = 15.0
_antigravity_wake_lock = threading.Lock()
_antigravity_last_wake = 0.0


def wake_antigravity_app(now=None):
    """Best-effort macOS background wake of Antigravity.app, throttled to once per 30s."""
    global _antigravity_last_wake
    if not ANTIGRAVITY_WAKE_ENABLED or sys.platform != 'darwin':
        return False
    if not os.path.isdir(ANTIGRAVITY_APP_PATH):
        return False
    ts = time.time() if now is None else float(now)
    with _antigravity_wake_lock:
        if ts - _antigravity_last_wake < 30.0:
            return False
        _antigravity_last_wake = ts
    try:
        subprocess.Popen(
            ['/usr/bin/open', '-g', '-a', ANTIGRAVITY_APP_PATH],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        return False


def _bind_antigravity_app_launch(board, launch_id, conv_id):
    """Bind a Sidecar new-conversation launch to its native Antigravity UUID."""
    if not launch_id or not isinstance(conv_id, str) or not UUID_TEXT.fullmatch(conv_id.lower()):
        return None
    conv_id = conv_id.lower()
    with board.lock:
        info = antigravity_launches(board).get(launch_id)
        if not isinstance(info, dict):
            return None
        root = info.get('cwd')
        title = info.get('title') or 'Antigravity 任务'
        prompt = info.get('prompt') or ''
        launch_req_id = info.get('launch_req_id')
        launch_model = info.get('model')
    sid = session_hosts.register('antigravity', conv_id, root)
    now = time.time()
    with board.lock:
        info = antigravity_launches(board).get(launch_id)
        if isinstance(info, dict):
            info['session_id'] = sid
        existing = board.sessions.get(sid) or {}
        effective_cwd = root or existing.get('cwd')
        existing_title = existing.get('title')
        session_row = {
            **existing,
            'session_id': sid,
            'provider': 'antigravity',
            'native_session_id': conv_id,
            'title': existing_title if existing_title and existing_title != 'Antigravity 任务' else title,
            'cwd': effective_cwd,
            'project_name': Path(effective_cwd).name if effective_cwd else '本地任务',
            'created_at': existing.get('created_at') or now,
            'updated_at': now,
            'last_activity_at': now,
            'prompt_at': existing.get('prompt_at') or now,
            'turn_started_at': existing.get('turn_started_at') or now,
            'launch_id': launch_id,
            'status': existing.get('status') if existing.get('status') in {'running', 'completed'} and existing.get('last_event') == 'Stop' else 'running',
            'status_pending': False,
            'created_by_board': True,
            'observed_by_board': True,
            'origin': 'board',
            'endpoint': 'antigravity_app',
        }
        if launch_model and not session_row.get('model'):
            session_row['model'] = launch_model
        board.sessions[sid] = session_row
        antigravity_stops(board).pop(sid, None)
        if sid not in board.followups:
            board.followups[sid] = {
                'provider': 'antigravity',
                'transport': 'app_sidecar',
                'status': 'running',
                'error': None,
                'approval': None,
                'updated_at': now,
                'submitted_at': now,
                'client_request_id': launch_req_id,
                'original_prompt': prompt,
            }
    persist_observed(board)
    return sid


def dispatch_antigravity_sidecar_followup(board, session_id, spec):
    """Dispatch a prepared Antigravity follow-up spec to the Desktop App via Sidecar agentapi."""
    sidecar = antigravity_sidecar(board)
    connected = sidecar.is_connected()
    job_id = 'sc_' + secrets.token_hex(8)
    now = time.time()
    request_id = spec['request_id']
    stage = spec.get('stage')
    clean_prompt = spec.get('clean_prompt') or editable_prompt(spec.get('raw_prompt') or spec['prompt']) or ''
    saved_images = [str(p) for p in (spec.get('image_paths') or [])]
    status = 'starting' if connected else 'waiting_relay'
    notice = None if connected else '正在连接 Antigravity 桌面端桥接…'
    with board.lock:
        task = board.sessions.get(session_id)
        if not task:
            raise RuntimeError('任务未被看板收录')
        antigravity_stops(board).pop(session_id, None)
        if task.get('last_event') == 'board_stopped':
            task.pop('last_event', None)
        native_id = task.get('native_session_id') or session_id
        _set_followup_state(board, session_id, {
            'provider': 'antigravity',
            'transport': 'app_sidecar',
            'sidecar_job_id': job_id,
            'status': status,
            'notice': notice,
            'error': None,
            'approval': None,
            'updated_at': now,
            'submitted_at': now,
            'client_request_id': request_id,
            'confirmation_stage': stage,
            'confirmation_pending': False,
            'original_prompt': clean_prompt,
            'model': None,
            'effort': None,
            'image_paths': saved_images,
        })
    followup_outbox.sync_from_followup(session_id, request_id, status=status)
    job = sidecar.enqueue(
        'send_message',
        job_id=job_id,
        session_id=session_id,
        native_session_id=native_id,
        prompt=spec['prompt'],
        request_id=request_id,
        now=now,
    )
    if not connected:
        wake_antigravity_app()
    return job


def expire_stale_sidecar_jobs(board, now=None):
    """Fail unclaimed send_message Sidecar jobs older than SIDE_CAR_CLAIM_TIMEOUT."""
    sidecar = antigravity_sidecar(board)
    expired = sidecar.expire_unclaimed_send_jobs(SIDE_CAR_CLAIM_TIMEOUT, now=now)
    failed = 0
    for job in expired:
        sid = job.get('session_id')
        job_id = job.get('job_id')
        if not sid:
            continue
        with board.lock:
            state = board.followups.get(sid)
            if not state or state.get('sidecar_job_id') != job_id or state.get('status') not in {'starting', 'waiting_relay'}:
                continue
        board.update_followup(
            sid,
            status='failed',
            error='Antigravity 桌面桥接未连接：请打开 Antigravity 桌面端，在左侧 Automations 面板启用「SessionBoard App Bridge」后点击重试。',
        )
        failed += 1
    return failed
