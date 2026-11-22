"""The board's request handler: the base class (transport, event stream, reading request bodies) and
Handler, which combines it with the per-domain handlers of tatai.web.handlers.

do_GET, do_POST and do_PUT dispatch by path; step 3d of the backend split turns them into a route
table (docs/design/backend-split-plan.md, 4.3)."""
from http.server import BaseHTTPRequestHandler
import json
import os
import re
import time
from urllib.parse import parse_qs, urlsplit

import antigravity_followups as antigravity_queue
import antigravity_launch
import antigravity_sessions
import antigravity_statusline
from app_native_bridge import relay_health
import claude_followups as claude_queue
import claude_launch
import claude_statusline
import cli_continuations
from confirmation_gate import pending_board_request, read_enabled
import folder_picker
import project_groups
import session_hosts

from tatai import identity, paths
from tatai.core.board import Board, board_archived
from tatai.core.dispatch import terminal_resume_command
from tatai.core.events import content_stamp
from tatai.core.outbox import build_session_outbox
from tatai.core.prompts import editable_prompt
from tatai.core.transcripts import read_transcript, read_transcript_image, transcript_since
from tatai.core.uploads import UPLOADED_IMAGE_PATH_RE, uploaded_image_path
from tatai.core.workspace import chat_folder
from tatai.hosts.antigravity.state import antigravity_is_headless, antigravity_launches, antigravity_prefs, antigravity_status, antigravity_stops, antigravity_waits, get_antigravity_transport_mode, restore_antigravity_followup
from tatai.hosts.claude.state import backfill_claude_effort, claude_prefs, claude_status, claude_stops, claude_waits, restore_claude_followup
from tatai.hosts.codex.app import codex_project_roots, relay_connected
from tatai.web.handlers.antigravity import AntigravityHandlers
from tatai.web.handlers.claude import ClaudeHandlers
from tatai.web.handlers.codex import CodexHandlers, _is_app_bridge
from tatai.web.handlers.followups import FollowupHandlers
from tatai.web.handlers.sessions import SessionHandlers
from tatai.web.handlers.trae import TraeHandlers
from tatai.web.icons import HOST_ICON_APPS, host_app_icon
from tatai.web.routes import ANTIGRAVITY_LAUNCH_PATH_RE, APPROVAL_PATH_RE, ARCHIVE_PATH_RE, CLAUDE_LAUNCH_PATH_RE, CONFIRMATION_PATH_RE, CONFIRMATION_RESOLVE_PATH_RE, DRAFT_UPLOAD_PATH_RE, FOLLOWUP_PATH_RE, IMAGE_PATH_RE, INTERRUPT_PATH_RE, MESSAGE_PATH_RE, QUESTIONS_PATH_RE, READ_PATH_RE, UPLOAD_PATH_RE
from tatai.web.static import PAGE, VENDOR_SCRIPTS

# The code snapshot this process loaded (service_runtime.capture_runtime), reported by /health.
# scripts/server.py computes it before it imports tatai and sets it here.
RUNTIME = None


EVENT_PING = 15


EVENT_STREAM_SECONDS = 300


class BaseHandler(BaseHTTPRequestHandler):
    """Writing responses, the event stream, host checks and reading request bodies."""

    def log_message(self, format_string, *args):
        return

    def send_bytes(self, status, data, content_type, cache='no-store'):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', cache)
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.end_headers()
        self.wfile.write(data)

    def stream_events(self):
        """Server-sent events: one tiny message whenever the board changes; the browser then fetches.

        Each stream ends after a few minutes and EventSource reconnects, so a
        stream never outlives a board restart or a stale tunnel for long.
        """
        board = self.server
        (seconds, ping) = (EVENT_STREAM_SECONDS, EVENT_PING)
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Accel-Buffering', 'no')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True
        ends = time.time() + seconds
        with board.events:
            seen = board.event_seq
        try:
            self.wfile.write(('retry: 3000\ndata: %s.%s\n\n' % (board.booted_at, seen)).encode())
            self.wfile.flush()
            while time.time() < ends:
                with board.events:
                    board.events.wait_for(lambda: board.event_seq != seen, timeout=min(ping, max(0.0, ends - time.time())))
                    current = board.event_seq
                if current != seen:
                    seen = current
                    self.wfile.write(('data: %s.%s\n\n' % (board.booted_at, seen)).encode())
                else:
                    self.wfile.write(b': ping\n\n')
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def send_json(self, status, value):
        self.send_bytes(status, json.dumps(value, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')

    def valid_host(self):
        return self.headers.get('Host') in {f'{paths.HOST}:{paths.PORT}', paths.HOST}

    def read_browser_json(self, limit):
        if self.headers.get('Origin') != f'http://{paths.HOST}:{paths.PORT}':
            raise PermissionError('origin')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('content type')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= limit:
            raise ValueError('length')
        return json.loads(self.rfile.read(length))

    def from_local_browser(self):
        """True for a browser on this Mac; False for requests relayed by the remote gateway.

        The gateway (scripts/remote_gateway.py) forwards only Host, Accept, Origin
        and Content-Type, so a relayed request never carries a User-Agent, while
        every browser sends one. tests/test_claude_followups.py pins this contract.
        """
        return bool(self.headers.get('User-Agent'))

    def read_plugin_json(self):
        if self.headers.get('Origin') is not None or self.headers.get('X-Board-Token') != self.server.token:
            raise PermissionError('local plugin authentication required')
        if self.headers.get('Content-Type', '').split(';')[0] != 'application/json':
            raise ValueError('application/json required')
        length = int(self.headers.get('Content-Length', '0'))
        if not 0 < length <= 2 * 1024 * 1024:
            raise ValueError('invalid plugin payload length')
        payload = json.loads(self.rfile.read(length))
        if not isinstance(payload, dict):
            raise ValueError('plugin payload must be an object')
        return payload


class Handler(SessionHandlers, FollowupHandlers, CodexHandlers, ClaudeHandlers, AntigravityHandlers, TraeHandlers, BaseHandler):
    server: Board

    def do_GET(self):
        if not self.valid_host():
            self.send_error(403)
            return
        path = urlsplit(self.path).path
        if path == '/' or re.fullmatch('/tasks/[0-9a-f-]{36}', path):
            self.send_bytes(200, PAGE.encode('utf-8'), 'text/html; charset=utf-8')
        elif path in VENDOR_SCRIPTS:
            self.send_bytes(200, VENDOR_SCRIPTS[path], 'text/javascript; charset=utf-8')
        elif path == '/health':
            status = {'service': identity.SERVICE, 'pid': RUNTIME['pid'],
                'runtime': dict(RUNTIME), 'booted_at': self.server.booted_at,
                'observed_since': self.server.observed_since}
            if parse_qs(urlsplit(self.path).query).get('scope') != ['runtime']:
                status.update(native_relay=relay_health(),
                    session_hosts={'codex': {'transport': 'native_relay'}, 'trae': session_hosts.status(),
                                   'claude': claude_status(self.server),
                                   'antigravity': antigravity_status(self.server)})
            self.send_json(200, status)
        elif path == '/api/sessions':
            child_ids = cli_continuations.all_child_ids()
            is_local = self.from_local_browser()
            backfill_claude_effort(self.server)
            with self.server.lock:
                for cid in child_ids:
                    self.server.sessions.pop(cid, None)
                sessions = sorted(
                    (
                        item.copy()
                        for item in self.server.sessions.values()
                        if item['session_id'] not in child_ids
                        and (
                            item.get('observed_by_board')
                            or item.get('created_by_board')
                            or item.get('provider') == 'trae'
                            or item['session_id'] in self.server.rollout_paths
                        )
                    ),
                    key=lambda x: (x.get('last_activity_at', x['updated_at']), x['session_id']),
                    reverse=True,
                )
                project_groups.apply(sessions, codex_project_roots())
                for task in sessions:
                    task.setdefault('provider', 'codex')
                    task.setdefault('native_session_id', task['session_id'])
                    sid = task['session_id']
                    seen_at = self.server.read_markers.get(sid, 0)
                    task['unread'] = task.get('status') == 'completed' and task.get('app_unread', False) and (task.get('last_activity_at', task.get('updated_at', 0)) > seen_at)
                    task['board_archived'] = board_archived(task, getattr(self.server, 'archived_sessions', {}).get(sid))
                    task.pop('app_unread', None)
                    task['content_stamp'] = content_stamp(self.server, task)
                    cont = cli_continuations.get(sid)
                    task['has_cli_continuation'] = bool(cont and cont.get('active_cli_id'))
                    if is_local:
                        cmd = terminal_resume_command(task)
                        if cmd:
                            task['resume_command'] = cmd
                    if task['provider'] == 'claude':
                        waits = claude_waits(self.server)
                        task['stop_requested'] = sid in claude_stops(self.server)
                        questions = waits.pending(sid, 'question')
                        task['needs_approval'] = False
                        if questions:
                            task.update(awaiting='question', awaiting_ticket=questions[0]['id'],
                                        awaiting_deadline=questions[0]['deadline'], needs_input=True)
                    elif task['provider'] == 'antigravity':
                        waits = antigravity_waits(self.server)
                        task['stop_requested'] = sid in antigravity_stops(self.server)
                        questions = waits.pending(sid, 'question')
                        task['needs_approval'] = False
                        if questions:
                            task.update(awaiting='question',
                                        awaiting_ticket=questions[0]['id'],
                                        awaiting_deadline=questions[0]['deadline'],
                                        needs_input=True)
                        else:
                            task['needs_input'] = bool(task.get('status') == 'running' and task.get('desktop_awaiting_question'))
                        task.pop('desktop_awaiting_question', None)
                    elif task['provider'] == 'codex':
                        state = self.server.followups.get(sid)
                        bridge = state.get('bridge') if state else None
                        bridge_qs = bridge.pending_questions() if _is_app_bridge(bridge) else []
                        task['needs_approval'] = bool(state and state.get('status') == 'needs_approval')
                        if bridge_qs:
                            task.update(awaiting='question', awaiting_ticket=bridge_qs[0]['id'], needs_input=True)
            self.send_json(200, {'booted_at': self.server.booted_at, 'sessions': sessions, 'relay_connected': relay_connected(), 'trae': session_hosts.status(), 'claude': claude_status(self.server), 'antigravity': antigravity_status(self.server)})
        elif path == '/api/events':
            self.stream_events()
        elif path == '/api/models':
            try:
                self.send_json(200, {'models': self.server.available_models()})
            except Exception as exc:
                self.send_json(503, {'error': str(exc)[:400]})
        elif (match := CLAUDE_LAUNCH_PATH_RE.fullmatch(path)):
            native = match.group(1)
            self.send_json(200, {'screen': claude_launch.screen_name(native),
                                 'terminal': claude_launch.startup_screen(native, paths.DATA_DIR / 'claude-launch')})
        elif (match := ANTIGRAVITY_LAUNCH_PATH_RE.fullmatch(path)):
            launch_id = match.group(1)
            with self.server.lock:
                info = dict(antigravity_launches(self.server).get(launch_id) or {})
            self.send_json(200, {'launchId': launch_id,
                                 'screen': antigravity_launch.screen_name(launch_id),
                                 'threadId': info.get('session_id'),
                                 'terminal': antigravity_launch.launch_terminal(launch_id, paths.DATA_DIR / 'antigravity-launch')})
        elif path == '/api/folders':
            query = parse_qs(urlsplit(self.path).query)
            try:
                listing = folder_picker.list_folders((query.get('path') or [None])[0])
            except ValueError as exc:
                self.send_json(400, {'error': str(exc)})
            else:
                listing['claudeTrusted'] = claude_launch.is_trusted(listing['path'])
                listing['local'] = self.from_local_browser()
                self.send_json(200, listing)
        elif path == '/api/projects':
            host_param = parse_qs(urlsplit(self.path).query).get('host')
            if host_param == ['claude']:
                chat = chat_folder()  # offered separately as 不选择项目（纯聊天）
                self.send_json(200, {'projects': [p for p in claude_launch.trusted_projects() if p['rootPath'] != chat],
                                     'needsTrust': claude_launch.needs_trust()})
            elif host_param == ['antigravity']:
                chat = chat_folder()
                projects = [p for p in antigravity_sessions.known_projects() if p['rootPath'] != chat]
                seen = {os.path.realpath(p['rootPath']) for p in projects}
                for root_path, name in sorted(codex_project_roots().items(), key=lambda pair: pair[1].lower()):
                    if os.path.isdir(root_path):
                        real = os.path.realpath(root_path)
                        if real != chat and real not in seen:
                            seen.add(real)
                            projects.append({'projectId': real, 'name': name, 'rootPath': real,
                                             'isGitRepository': os.path.exists(os.path.join(real, '.git'))})
                for p in claude_launch.trusted_projects():
                    real = os.path.realpath(p['rootPath'])
                    if real != chat and real not in seen:
                        seen.add(real)
                        projects.append({'projectId': real, 'name': p['name'], 'rootPath': real,
                                         'isGitRepository': p['isGitRepository']})
                self.send_json(200, {'projects': projects})
            else:
                self.handle_projects()
        elif (match := CONFIRMATION_PATH_RE.fullmatch(path)):
            sid = match.group(1)
            value = {'enabled': read_enabled(sid)}
            provider = session_hosts.owner(sid)['provider']
            if provider == 'claude':
                value.update(claude_prefs(self.server).get(sid), claude=True,
                             local=self.from_local_browser())
            elif provider == 'antigravity':
                with self.server.lock:
                    headless = antigravity_is_headless(self.server, sid)
                value.update(antigravity_prefs(self.server).get(sid, headless=headless), antigravity=True,
                             headless=headless, local=self.from_local_browser())
            self.send_json(200, value)
        elif path in HOST_ICON_APPS:
            icon = host_app_icon(*HOST_ICON_APPS[path])
            if icon is None:
                self.send_error(404)
            else:
                self.send_bytes(200, icon, 'image/png', cache='private, max-age=86400')
        elif path == '/api/claude-usage-limits':
            force = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
            if force:
                snapshot = claude_statusline.sample_now(paths.DATA_DIR, force=True)
            else:
                snapshot = claude_statusline.probe_snapshot(paths.CLAUDE_USAGE_PATH)
                sampled_at = snapshot.get('sampledAt')
                windows = snapshot.get('windows') or []
                has_resets = any(isinstance(w, dict) and isinstance(w.get('resetsAt'), (int, float)) for w in windows)
                if (not windows or not isinstance(sampled_at, (int, float))
                        or time.time() - sampled_at > claude_statusline.AUTO_PROBE_INTERVAL
                        or not has_resets):
                    if claude_statusline.trigger_background_sample(paths.DATA_DIR):
                        snapshot = dict(snapshot, sampling=True)
            self.send_json(200, snapshot)
        elif path == '/api/antigravity-transport':
            self.send_json(200, {'mode': get_antigravity_transport_mode(),
                                 'antigravity': antigravity_status(self.server)})
        elif path == '/api/antigravity-usage-limits':
            force = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
            if force:
                snapshot = antigravity_statusline.sample_now(paths.DATA_DIR, force=True)
            else:
                snapshot = antigravity_statusline.probe_Snapshot(paths.ANTIGRAVITY_USAGE_PATH)
                sampled_at = snapshot.get('sampledAt')
                if not snapshot.get('windows') or not isinstance(sampled_at, (int, float)) or time.time() - sampled_at > 600:
                    if antigravity_statusline.trigger_background_sample(paths.DATA_DIR):
                        snapshot = dict(snapshot, sampling=True)
            self.send_json(200, snapshot)
        elif path == '/api/usage-limits':
            try:
                self.send_json(200, self.server.available_usage_limits())
            except Exception as exc:
                self.send_json(503, {'error': str(exc)[:400]})
        elif (match := MESSAGE_PATH_RE.fullmatch(path)):
            session_id = match.group(1)
            with self.server.lock:
                known = session_id in self.server.sessions
            if not known:
                self.send_json(404, {'error': 'task not observed'})
                return
            with self.server.lock:
                # Taken before reading: if the transcript grows meanwhile, the list's newer stamp asks again.
                stamp = content_stamp(self.server, dict(self.server.sessions[session_id]))
            data = transcript_since(read_transcript(self.server, session_id),
                                    parse_qs(urlsplit(self.path).query).get('since', [''])[0])
            self.send_json(200, dict(data, stamp=stamp))
        elif (match := IMAGE_PATH_RE.fullmatch(path)):
            (session_id, message_index, image_index) = match.groups()
            with self.server.lock:
                known = session_id in self.server.sessions
            if not known:
                self.send_error(404)
                return
            image = read_transcript_image(self.server, session_id, int(message_index), int(image_index))
            if image is None:
                self.send_error(404)
                return
            self.send_bytes(200, image[1], image[0])
        elif (match := UPLOADED_IMAGE_PATH_RE.fullmatch(path)):
            (session_id, image_id) = match.groups()
            with self.server.lock:
                known = (
                    session_id in self.server.sessions
                    or session_id in antigravity_launches(self.server)
                    or any(t.get('launch_id') == session_id for t in self.server.sessions.values())
                )
            if not known:
                self.send_error(404)
                return
            try:
                image_path = uploaded_image_path(session_id, image_id)
                image = image_path.read_bytes()
            except (OSError, ValueError):
                self.send_error(404)
                return
            content_type = {'jpg': 'image/jpeg', 'png': 'image/png', 'webp': 'image/webp', 'gif': 'image/gif'}[image_id.rsplit('.', 1)[1]]
            self.send_bytes(200, image, content_type)
        elif (match := FOLLOWUP_PATH_RE.fullmatch(path)):
            sid = match.group(1)
            with self.server.lock:
                state = self.server.followups.get(sid)
                provider = (self.server.sessions.get(sid) or {}).get('provider')
                if provider == 'claude':
                    state = restore_claude_followup(self.server, sid)
                elif provider == 'antigravity':
                    state = restore_antigravity_followup(self.server, sid)
                if state is None:
                    pending = pending_board_request(sid)
                    if pending and pending.get('phase') == 'awaiting':
                        state = {'status': 'completed', 'confirmation_stage': 'restating',
                                 'confirmation_pending': True, 'original_prompt': editable_prompt(pending['prompt'])}
                        self.server.followups[sid] = state
                known = sid in self.server.sessions
                state_snap = dict(state) if isinstance(state, dict) else None
                public = {key: value for (key, value) in state.items() if key not in {'bridge', 'image_paths', 'dismissed'}} if state else None
            if not known:
                self.send_json(404, {'error': 'task not observed'})
                return
            owner_provider = session_hosts.owner(sid)['provider']
            if owner_provider == 'claude':
                public = self.claude_public_followup(sid, public)
            elif owner_provider == 'antigravity':
                public = self.antigravity_public_followup(sid, public)
            outbox = build_session_outbox(self.server, sid, state_snap)
            self.send_json(200, {'followup': public, 'outbox': outbox})
        elif (match := QUESTIONS_PATH_RE.fullmatch(path)):
            sid = match.group(1)
            with self.server.lock:
                known = sid in self.server.sessions
                state = self.server.followups.get(sid) if known else None
                bridge = state.get('bridge') if state else None
            owner_provider = session_hosts.owner(sid)['provider'] if known else None
            if owner_provider == 'claude':
                groups = [claude_queue.question_group(t) for t in claude_waits(self.server).pending(sid, 'question')]
                self.send_json(200, {'connected': True, 'pending': groups})
                return
            if owner_provider == 'antigravity':
                groups = [antigravity_queue.question_group(t) for t in antigravity_waits(self.server).pending(sid, 'question')]
                self.send_json(200, {'connected': True, 'pending': groups})
                return
            if known and _is_app_bridge(bridge):
                bridge_qs = bridge.pending_questions()
                if bridge_qs:
                    self.send_json(200, {'connected': True, 'pending': bridge_qs})
                    return
            self.send_json(200 if known else 404, self.server.questions.get(sid) if known else {'error': 'task not observed'})
        else:
            self.send_error(404)

    def do_POST(self):
        path = urlsplit(self.path).path
        if not self.valid_host():
            self.send_error(403)
            return
        if path == '/api/hook':
            self.handle_hook()
        elif path == '/internal/board-hooks':
            self.handle_board_hook()
        elif path == '/internal/trae-hooks':
            self.handle_trae_hook()
        elif path == '/internal/claude-hooks':
            self.handle_claude_hook()
        elif path == '/internal/claude-hooks/wait':
            self.handle_claude_wait()
        elif path == '/internal/antigravity-hooks':
            self.handle_antigravity_hook()
        elif path == '/internal/antigravity-hooks/wait':
            self.handle_antigravity_wait()
        elif path == '/internal/antigravity-sidecar/poll':
            self.handle_antigravity_sidecar_poll()
        elif path == '/internal/antigravity-sidecar/complete':
            self.handle_antigravity_sidecar_complete()
        elif path == '/api/antigravity-transport':
            self.handle_set_antigravity_transport()
        elif path == '/api/threads':
            self.handle_create_thread()
        elif (match := UPLOAD_PATH_RE.fullmatch(path)):
            self.handle_image_upload(match.group(1))
        elif (match := DRAFT_UPLOAD_PATH_RE.fullmatch(path)):
            self.handle_image_upload(match.group(1), draft=True)
        elif (match := FOLLOWUP_PATH_RE.fullmatch(path)):
            self.handle_followup(match.group(1))
        elif (match := INTERRUPT_PATH_RE.fullmatch(path)):
            self.handle_interrupt(match.group(1))
        elif (match := CONFIRMATION_RESOLVE_PATH_RE.fullmatch(path)):
            self.handle_confirmation_resolve(match.group(1))
        elif (match := APPROVAL_PATH_RE.fullmatch(path)):
            self.handle_approval(match.group(1))
        elif (match := QUESTIONS_PATH_RE.fullmatch(path)):
            self.handle_question_answer(match.group(1))
        elif (match := READ_PATH_RE.fullmatch(path)):
            self.handle_read(match.group(1))
        elif (match := ARCHIVE_PATH_RE.fullmatch(path)):
            self.handle_archive(match.group(1))
        else:
            self.send_error(404)

    def do_PUT(self):
        path = urlsplit(self.path).path
        if not self.valid_host():
            self.send_error(403)
        elif (match := CONFIRMATION_PATH_RE.fullmatch(path)):
            self.handle_confirmation_setting(match.group(1))
        else:
            self.send_error(404)
