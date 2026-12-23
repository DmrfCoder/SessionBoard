"""Run Tower UI fixtures against a disposable Board and an independent headless browser."""

import argparse
import atexit
import base64
from contextlib import ExitStack, contextmanager, redirect_stdout
from datetime import datetime, timezone
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import urlsplit
import uuid

if __package__:
    from .isolate import build_env
else:
    from isolate import build_env


REPO = Path(__file__).resolve().parents[2]
SCRIPT = Path(__file__).resolve()
SCENARIOS = ('basic', 'convergence-pause', 'question-card', 'completion-race', 'schedules')
VIEWPORTS = {'desktop': (1280, 800, False), 'mobile': (390, 844, True)}
RACE_FINAL = '完成态竞态验收终答'
ROW_SELECTOR = '.task-swipe[data-session-id] a.task'
TIMEOUT = 12


def _terminate(signum, _frame):
    raise SystemExit(128 + signum)


@contextmanager
def _cleanup_on_exit(close):
    atexit.register(close)
    try:
        with ExitStack() as stack:
            if threading.current_thread() is threading.main_thread():
                previous = signal.signal(signal.SIGTERM, _terminate)
                stack.callback(signal.signal, signal.SIGTERM, previous)
            try:
                yield
            finally:
                close()
    finally:
        atexit.unregister(close)


def _http(url, method='GET', *, headers=None, payload=None, timeout=TIMEOUT):
    parsed = urlsplit(url)
    data = None
    headers = dict(headers or {})
    if payload is not None:
        data = json.dumps(payload).encode()
        headers['Content-Type'] = 'application/json'
    conn = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=timeout)
    try:
        conn.request(method, parsed.path + ('?' + parsed.query if parsed.query else ''), data, headers)
        response = conn.getresponse()
        return response.status, response.headers, response.read()
    finally:
        conn.close()


class IsolatedBoardAuditServer:
    """Own a real Board subprocess; use its control pipe for fixture writes."""

    def __init__(self):
        self.process = None
        self._rpc_lock = threading.Lock()
        self._lifecycle = None

    def __enter__(self):
        if self._lifecycle is not None:
            raise RuntimeError('验收服务上下文已进入')
        with ExitStack() as stack:
            stack.enter_context(_cleanup_on_exit(self.close))
            self.root = Path(tempfile.mkdtemp(prefix='tower-ui-', dir='/tmp')).resolve()
            self.home = self.root / 'home'
            self.data_dir = self.root / 'board-data'
            self.workspace = self.root / 'workspace'
            for directory in (self.home, self.data_dir, self.workspace):
                directory.mkdir()
            env = build_env(self.root)
            self._owns_guard = not os.environ.get('TATAI_TEST_GUARD_LOG')
            if self._owns_guard:
                Path(env['TATAI_TEST_GUARD_LOG']).touch()
            else:
                # Send violations to the outer suite's existing guard.
                env.update({key: value for key, value in os.environ.items() if key.startswith('TATAI_TEST_')})
            env.update(BOARD_DATA_DIR=str(self.data_dir), BOARD_PORT='0', BOARD_AUTH_ENFORCE='1',
                       TATAI_HOST_PROBE='0', TMPDIR=str(self.root))
            self._guard_log = Path(env['TATAI_TEST_GUARD_LOG'])
            self.process = subprocess.Popen(
                [sys.executable, '-B', str(SCRIPT), '_board', str(self.root)],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=self.workspace, env=env,
            )
            ready = self._read_reply()
            self.base_url = ready['base_url']
            self._token = ready['token']
            self._lifecycle = stack.pop_all()
        return self

    def __exit__(self, *exc):
        lifecycle, self._lifecycle = self._lifecycle, None
        lifecycle.close()

    def close(self):
        process, self.process = self.process, None
        try:
            if process is not None:
                try:
                    process.stdin.close()
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                finally:
                    process.stdout.close()
        finally:
            violation = ''
            if hasattr(self, 'root') and self.root.exists():
                if getattr(self, '_owns_guard', False):
                    violation = self._guard_log.read_text(encoding='utf-8')
                shutil.rmtree(self.root)
            if violation.strip():
                raise RuntimeError(f'隔离守卫捕获到外部访问\n{violation.strip()}')

    def _read_reply(self):
        stream = self.process.stdout
        if not select.select([stream], [], [], TIMEOUT)[0]:
            raise TimeoutError('隔离 Board 响应超时')
        line = stream.readline()
        if not line:
            raise RuntimeError('隔离 Board 已退出，请查看 stderr')
        reply = json.loads(line)
        if 'error' in reply:
            raise ValueError(reply['error'])
        return reply['value']

    def _rpc(self, operation, **arguments):
        with self._rpc_lock:
            if self.process is None:
                raise RuntimeError('隔离 Board 尚未启动')
            self.process.stdin.write(json.dumps([operation, arguments]).encode() + b'\n')
            self.process.stdin.flush()
            return self._read_reply()

    def bootstrap_auth_url(self, next_path='/'):
        status, _, data = _http(
            self.base_url + '/internal/auth/bootstrap-ticket', 'POST',
            headers={'X-Board-Token': self._token}, payload={'next': next_path},
        )
        if status != 200:
            raise RuntimeError(f'申请验收票据失败 HTTP {status}')
        return json.loads(data)['url']

    def fetch_auth_cookie(self):
        status, headers, _ = _http(self.bootstrap_auth_url())
        if status != 302 or not headers.get('Set-Cookie'):
            raise RuntimeError(f'交换验收 Cookie 失败 HTTP {status}')
        return headers['Set-Cookie'].split(';', 1)[0]

    def seed_single_session(self, *, provider='codex', title='单模型验收', status='completed', messages=None):
        return self._rpc('seed_single_session', provider=provider, title=title, status=status, messages=messages)

    def seed_team_session(self, *, title='多 Agent 验收', status='completed', prompt='验收多 Agent 会话',
                          config=None, checkpoint=None, final_gate_state=None, acceptance_items=None):
        return self._rpc('seed_team_session', title=title, status=status, prompt=prompt, config=config,
                         checkpoint=checkpoint, final_gate_state=final_gate_state, acceptance_items=acceptance_items)

    def add_coordinator_reply(self, sid, text, *, intermediate=False, delegated_to=None):
        return self._rpc('add_reply', sid=sid, text=text, coordinator=True,
                         intermediate=intermediate, delegated_to=delegated_to)

    def add_worker_reply(self, sid, text, *, role_id=None):
        return self._rpc('add_reply', sid=sid, text=text, role_id=role_id)

    def mark_session_completed(self, sid, *, final_text=RACE_FINAL, role_id=None):
        return self._rpc('mark_session_completed', sid=sid, final_text=final_text, role_id=role_id)

    def seed_scenario(self, name):
        """Return a mapping of fixture keys to public session IDs."""
        return self._rpc('seed_scenario', name=name)

    def captured_prompts(self):
        return self._rpc('captured_prompts')


def _iso_time():
    return datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')


class _Fixtures:
    """Runs exclusively inside the isolated Board subprocess."""

    def __init__(self, board, workspace):
        import session_hosts
        from tatai.core import teams
        from tatai.hosts.claude.state import claude_waits

        self.board = board
        self.workspace = workspace
        self.hosts = session_hosts
        self.teams = teams
        self.claude_waits = claude_waits(board)
        self.transcripts = {}
        self._captured_prompts = []
        self.project = {'id': str(uuid.uuid4()), 'name': workspace.name, 'roots': [{'path': str(workspace)}]}
        self.question_tickets = {}
        self.scenarios = {}
        self.lock = board.lock

    def query_projects(self, requests, **_options):
        results = []
        for method, params in requests:
            if method == 'project/list':
                results.append({'data': [self.project]})
            elif method == 'project/read' and params.get('projectId') == self.project['id']:
                results.append({'project': self.project})
            else:
                results.append({'error': f'无对应的隔离项目请求：{method}'})
        return results

    def captured_prompts(self):
        with self.lock:
            return [dict(row) for row in self._captured_prompts]

    def record_codex_turn(self, sid, prompt, reply, *, new_thread):
        with self.lock:
            if new_thread:
                path, path_map = self._host_path('codex', sid)
                path.parent.mkdir(parents=True, exist_ok=True)
                path_map[sid] = path
                self.transcripts[sid] = ('codex', path)
            self._captured_prompts.append({'session_id': sid, 'prompt': prompt})
            provider, path = self.transcripts.get(sid, (None, None))
            if provider == 'codex':
                self._append_host(provider, path, [
                    {'role': 'user', 'text': prompt},
                    {'role': 'assistant', 'text': reply, 'phase': 'final_answer'},
                ])

    def _task(self, sid, title, status, *, provider='codex', native=None):
        if status not in ('running', 'completed'):
            raise ValueError('夹具状态须为 running 或 completed')
        now = time.time()
        task = {
            'session_id': sid, 'native_session_id': native or sid, 'provider': provider,
            'title': title, 'cwd': str(self.workspace), 'project_name': self.workspace.name,
            'created_at': now, 'updated_at': now, 'last_activity_at': now, 'status': status,
            'created_by_board': True, 'origin': 'cli', 'endpoint': provider + '_cli',
        }
        if status == 'running':
            task['turn_started_at'] = now
        else:
            task['completed_at'] = now
        return task

    def _host_path(self, provider, native):
        import antigravity_sessions
        import claude_sessions
        from tatai import paths

        if provider == 'codex':
            date = datetime.now(timezone.utc).strftime('%Y/%m/%d')
            return paths.SESSIONS_DIR / date / f'rollout-{native}.jsonl', self.board.rollout_paths
        if provider == 'claude':
            project = str(self.workspace).replace('/', '-')
            return claude_sessions.PROJECTS_DIR / project / f'{native}.jsonl', self.board.claude_transcripts
        logs = antigravity_sessions.GEMINI_HOME / antigravity_sessions.APP_DIRS[0] / 'brain' / native
        return logs / '.system_generated' / 'logs' / 'transcript.jsonl', self.board.antigravity_transcripts

    def _append_host(self, provider, path, messages):
        records = []
        for message in messages:
            role, text = message['role'], message['text']
            if role not in ('user', 'assistant') or not isinstance(text, str):
                raise ValueError('消息须包含 user/assistant 角色及文本')
            timestamp = message.get('timestamp') or _iso_time()
            if provider == 'codex':
                part = 'input_text' if role == 'user' else 'output_text'
                payload = {'type': 'message', 'role': role, 'content': [{'type': part, 'text': text}]}
                if role == 'assistant' and message.get('phase'):
                    payload['phase'] = message['phase']
                records.append({'type': 'response_item', 'timestamp': timestamp, 'payload': payload})
            elif provider == 'claude':
                records.append({
                    'type': role, 'timestamp': timestamp, 'entrypoint': 'cli', 'cwd': str(self.workspace),
                    'message': {'role': role, 'id': uuid.uuid4().hex,
                                'content': [{'type': 'text', 'text': text}]},
                })
            else:
                user = role == 'user'
                records.append({
                    'type': 'USER_INPUT' if user else 'PLANNER_RESPONSE',
                    'source': 'USER_EXPLICIT' if user else 'MODEL',
                    'created_at': timestamp, 'content': text,
                })
        with path.open('a', encoding='utf-8') as stream:
            stream.writelines(json.dumps(record, ensure_ascii=False) + '\n' for record in records)

    def seed_single_session(self, *, provider, title, status, messages, native=None):
        if provider not in ('codex', 'claude', 'antigravity'):
            raise ValueError(f'不支持的夹具宿主 {provider}')
        native = native or str(uuid.uuid4())
        sid = self.hosts.canonical(provider, native)
        task = self._task(sid, title, status, provider=provider, native=native)
        path, path_map = self._host_path(provider, native)
        if messages is None:
            messages = [{'role': 'user', 'text': '请核对隔离验收。'}]
            if status == 'completed':
                messages.append({'role': 'assistant', 'text': '单模型验收通过。', 'phase': 'final_answer'})
        with self.lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._append_host(provider, path, messages)
            self.hosts.register(provider, native, str(self.workspace))
            path_map[sid] = path
            self.transcripts[sid] = (provider, path)
            self.board.sessions[sid] = task
            self.board.bump_event_seq()
        return sid

    def seed_team_session(self, *, title='多 Agent 验收', status='completed', prompt='验收多 Agent 会话',
                          config=None, checkpoint=None, final_gate_state=None, acceptance_items=None, sid=None):
        sid = sid or str(uuid.uuid4())
        task = self._task(sid, title, status)
        task['is_team_root'] = True
        if config is None:
            config = {
                'id': 'ui-audit',
                'name': '浏览器验收编队',
                'coordinator_role': 'lead',
                'roles': [
                    {'id': 'lead', 'name': '主控', 'can_delegate': True},
                    {'id': 'worker', 'name': '操作员', 'permission_mode': 'read_only'},
                ],
            }
        with self.lock:
            self.teams.enable_team_session(sid, config, virtual_root=True)
            seq = self.teams.append_ledger_entry(sid, 'user', prompt)
            if acceptance_items:
                self.teams.upsert_acceptance_items(sid, acceptance_items, turn_start_seq=seq)
            if checkpoint:
                self.teams.append_ledger_entry(
                    sid, 'checkpoint', checkpoint['reason'],
                    role_id=checkpoint.get('next_role_id'), meta=checkpoint,
                )
            self.teams.update_team_state(
                sid, status='paused_checkpoint' if checkpoint else status,
                checkpoint=checkpoint, final_gate_state=final_gate_state,
            )
            self.board.sessions[sid] = task
            self.board.bump_event_seq()
        return sid

    def _reply(self, sid, text, *, role_id=None, coordinator=False, intermediate=None, delegated_to=None):
        info = self.teams.get_team_session(sid)
        if info is None:
            raise ValueError(f'未知团队会话 {sid}')
        config = info['config']
        lead = self.teams.coordinator_role_id(config)
        roles = {role['id']: role for role in config['roles']}
        if role_id is None:
            role_id = lead if coordinator else next((key for key in roles if key != lead), None)
        if role_id not in roles or (coordinator and role_id != lead) or (not coordinator and role_id == lead):
            raise ValueError(f'无效的回复角色 {role_id}')
        role = roles[role_id]
        meta = {key: role[key] for key in ('mention', 'color', 'host', 'harness', 'model', 'permission_mode')}
        meta.update(role_name=role['name'], is_coordinator=coordinator,
                    is_intermediate=not coordinator if intermediate is None else intermediate)
        if delegated_to is not None:
            meta['delegated_to'] = delegated_to
        return self.teams.append_ledger_entry(sid, 'role_reply', text, role_id=role_id, meta=meta)

    def add_reply(self, sid, text, **options):
        with self.lock:
            seq = self._reply(sid, text, **options)
            self.board.bump_event_seq()
        return seq

    def mark_session_completed(self, sid, *, final_text, role_id):
        with self.lock:
            task = self.board.sessions.get(sid)
            if not task or task['status'] != 'running':
                raise ValueError(f'会话未处于运行态 {sid}')
            if task.get('is_team_root'):
                info = self.teams.get_team_session(sid)
                lead = self.teams.coordinator_role_id(info['config'])
                self._reply(sid, final_text, role_id=role_id, coordinator=role_id in (None, lead),
                            intermediate=False)
                self.teams.update_team_state(
                    sid, status='completed', checkpoint=None, active_roles=[], active_role_id=None,
                    active_worker_sid=None, active_harness=None, active_task_brief=None,
                )
            else:
                if role_id is not None:
                    raise ValueError('单模型会话没有团队角色')
                provider, path = self.transcripts[sid]
                self._append_host(provider, path, [
                    {'role': 'assistant', 'text': final_text, 'phase': 'final_answer'},
                ])
                ticket = self.question_tickets.pop(sid, None)
                if ticket:
                    self.claude_waits.close(ticket)
            now = time.time()
            task.update(status='completed', status_pending=False, completed_at=now,
                        updated_at=now, last_activity_at=now, app_unread=True)
            task.pop('turn_started_at', None)
            self.board.bump_event_seq()
            return self.board.event_seq

    def seed_scenario(self, name):
        if name not in self.scenarios:
            self.scenarios[name] = self._build_scenario(name)
        return self.scenarios[name]

    def _build_scenario(self, name):
        def fixture_id(key):
            return str(uuid.uuid5(uuid.NAMESPACE_URL, f'tower-ui-audit/{name}/{key}'))

        if name == 'schedules':
            from tatai.core import schedule_store
            sid = self.seed_single_session(provider='codex', title='定时任务关联会话', status='completed', messages=None,
                                           native=fixture_id('scheduled-session'))
            job = schedule_store.create_job({
                'name': '隔离定时提醒示例', 'schedule_kind': 'interval', 'interval_seconds': 86400,
                'target_kind': 'session_followup', 'target_config': {'session_id': sid,
                'prompt': '汇总隔离会话结果'}, 'notify_policy': 'never',
            })
            run = schedule_store.create_manual_run(job['job_id'])
            schedule_store.finish_run(run['run_id'], status='succeeded', summary='预置运行完成',
                                      target_session_id=sid, notify_status='skipped')
            script = schedule_store.create_job({
                'name': '隔离托管脚本示例', 'schedule_kind': 'interval', 'interval_seconds': 86400,
                'target_kind': 'script_check', 'target_config': {'script_type': 'py', 'timeout_seconds': 5},
                'script_content': 'print("isolated schedule check")\n', 'notify_policy': 'never',
            })
            self.board.bump_event_seq()
            return {'session': sid, 'job': job['job_id'], 'script_job': script['job_id'], 'run': run['run_id']}
        if name == 'basic':
            single = self.seed_single_session(provider='codex', title='单模型验收', status='completed',
                                              messages=None, native=fixture_id('single'))
            team = self.seed_team_session(
                sid=fixture_id('team'),
                final_gate_state={'status': 'pass', 'gate_verdict': 'PASS', 'round': 1},
                acceptance_items=['详情外露主控终答'],
            )
            self.add_reply(team, '先检查现场。', coordinator=True, intermediate=True, delegated_to=['worker'])
            self.add_reply(team, '桌面和移动端检查通过。')
            self.add_reply(team, '多 Agent 验收通过，主控终答已展示。', coordinator=True)
            self.teams.apply_gate_acceptance_updates(team, [
                {'item_key': item['item_key'], 'status': 'passed', 'evidence': '浏览器验收通过'}
                for item in self.teams.list_acceptance_items(team)
            ])
            return {'single': single, 'team': team}
        if name == 'convergence-pause':
            checkpoint = {
                'kind': 'convergence_guard', 'checkpoint_id': uuid.uuid4().hex[:12],
                'next_role_id': 'worker', 'next_role_name': '操作员', 'next_role_mention': 'worker',
                'dynamic_resume_role_id': 'worker', 'dynamic_coordinator_role_id': 'lead',
                'next_stage_index': 0, 'stall_count': 3, 'stall_limit': 3,
                'stall_kind': 'no_progress', 'reason': '操作员连续无进展',
                'pending_instruction': '重测列表完成后立即进入详情',
                'stall_trace': [
                    {'round': index, 'role_id': 'worker', 'role_mention': 'worker',
                     'outcome': outcome, 'summary': summary}
                    for index, (outcome, summary) in enumerate([
                        ('fail', '初始化夹具缺字段'), ('pass', '重测通过，产出截图'), ('fail', '等待最新终答超时'),
                    ], 1)
                ],
            }
            return {'pause': self.seed_team_session(title='暂停轨迹验收', checkpoint=checkpoint,
                                                    sid=fixture_id('pause'))}
        if name == 'question-card':
            sid = self.seed_single_session(
                provider='claude', title='待回答问题卡验收', status='running',
                native=fixture_id('question'),
                messages=[{'role': 'user', 'text': '请先确认验收范围。'},
                          {'role': 'assistant', 'text': '确认范围后继续验收。'}],
            )
            with self.lock:
                ticket = self.claude_waits.open(sid, 'question', 3600, {'questions': [
                    {'question': '本轮验收哪些视口？', 'options': [
                        {'label': '桌面与移动端', 'description': '同时保留两端截图'},
                        {'label': '仅桌面', 'description': '验收桌面视口'},
                    ]},
                ]})
                self.question_tickets[sid] = ticket['id']
                self.board.bump_event_seq()
            return {'question': sid}
        if name == 'completion-race':
            sid = self.seed_team_session(title='完成态竞态验收', status='running', sid=fixture_id('race'))
            self.add_reply(sid, '正在核对终答渲染。')
            self.seed_single_session(provider='codex', title='竞态对照会话', status='completed',
                                     messages=None, native=fixture_id('comparison'))
            return {'race': sid}
        raise ValueError(f'未知验收场景 {name}')


def _board_child(root):
    if (Path(os.environ.get('BOARD_DATA_DIR', '')).resolve() != root / 'board-data'
            or Path.home().resolve() != root / 'home' or not os.environ.get('TATAI_TEST_GUARD_LOG')):
        raise RuntimeError('请通过 IsolatedBoardAuditServer 启动验收服务')
    sys.path[:0] = [str(REPO), str(REPO / 'scripts')]
    wire = sys.stdout

    def send(value):
        print(json.dumps(value, ensure_ascii=False), file=wire, flush=True)

    with redirect_stdout(sys.stderr):
        import server  # Initialize the same runtime identity reported by /health.
        from tatai import paths
        from tatai.core.board import Board
        from tatai.hosts.codex import turns
        from tatai.web import routes
        from tatai.web.handler import Handler
        from tatai.web.handlers import codex, followups, sessions
        from tatai.web.handlers.admin import write_app_prefs

        class AuditHandler(Handler):
            def log_message(self, _format, *args):
                pass

        # Keep installed-app lookups and external host calls inside the fixture.
        icon = (paths.ASSETS_DIR / 'apple-touch-icon.png').read_bytes()
        routes.host_app_icon = lambda *_: icon
        for adapter in (routes.claude_statusline, routes.antigravity_statusline):
            adapter.trigger_background_sample = lambda *_: False
            adapter.sample_now = lambda *_, **__: {'windows': []}

        write_app_prefs({'onboarding_completed': True})
        board = Board(('127.0.0.1', 0), AuditHandler)
        paths.PORT = board.server_port
        board.permissions.update(configured=True)
        board.available_models = lambda: []
        board.available_usage_limits = lambda **_: {'windows': []}
        board.available_aiden_usage_limits = lambda **_: {'windows': [], 'installed': False}
        fixtures = _Fixtures(board, root / 'workspace')

        class AuditProceed(threading.Event):
            def __init__(self, finish):
                super().__init__()
                self.finish = finish

            def set(self):
                if not self.is_set():
                    self.finish()
                    super().set()

        class AuditCodexBridge:
            def __init__(self, thread_id, prompt, on_update, _log_path, *, root_session_id=None,
                         on_complete=None, **_options):
                self.new_thread = thread_id is None
                self.task_id = thread_id or str(uuid.uuid4())
                self.root_session_id = root_session_id or self.task_id
                self.prompt = prompt
                self.on_update = on_update
                self.on_complete = on_complete
                self.start_error = None
                self.thread_ready = threading.Event()
                self.proceed = AuditProceed(self._finish)
                self.completed = False
                self.steered_prompts = []
                self.latest_agent_text = '隔离桩已收到消息。'

            def start(self):
                if self.new_thread:
                    # The create handler sets the final prompt and registers the task
                    # before it signals proceed. Finish at that point without a worker thread.
                    self.thread_ready.set()
                else:
                    self._finish()

            def _finish(self):
                fixtures.record_codex_turn(self.root_session_id, self.prompt, self.latest_agent_text,
                                           new_thread=self.new_thread)
                self.completed = True
                self.on_update(self.root_session_id, status='completed')
                if self.on_complete is not None:
                    self.on_complete(self)
                board.bump_event_seq()

            def interrupt(self):
                return False

            def pending_questions(self):
                return []

            def can_steer(self):
                return False

        sessions.query_app_server = codex.query_app_server = fixtures.query_projects
        turns.AppServerBridge = codex.AppServerBridge = AuditCodexBridge
        followups.read_enabled = lambda _sid: False

        # A real Claude hook polls every few seconds while an AskUserQuestion is open.
        stop = threading.Event()

        def keep_question_tickets_alive():
            while not stop.wait(1):
                with board.lock:
                    for ticket in fixtures.question_tickets.values():
                        fixtures.claude_waits.poll(ticket)

        http = threading.Thread(target=board.serve_forever, kwargs={'poll_interval': 0.05}, daemon=True)
        heartbeat = threading.Thread(target=keep_question_tickets_alive, daemon=True)
        operations = {name: getattr(fixtures, name) for name in (
            'seed_single_session', 'seed_team_session', 'add_reply', 'mark_session_completed', 'seed_scenario',
            'captured_prompts',
        )}

        def close():
            board.stop_scheduler()
            stop.set()
            if http.is_alive():
                board.shutdown()
                http.join()
            board.server_close()
            if heartbeat.is_alive():
                heartbeat.join()

        with _cleanup_on_exit(close):
            http.start()
            heartbeat.start()
            board.start_scheduler()
            send({'value': {'base_url': f'http://127.0.0.1:{board.server_port}', 'token': board.token}})
            for line in sys.stdin:
                try:
                    name, arguments = json.loads(line)
                    value = operations[name](**arguments)
                except (ValueError, TypeError, KeyError) as exc:
                    send({'error': str(exc)})
                else:
                    send({'value': value})


def find_headless_browser(home=None):
    """Prefer an independently installed Playwright browser; never attach to an existing process."""
    home = Path(home) if home is not None else Path.home()
    cache_override = os.environ.get('PLAYWRIGHT_BROWSERS_PATH')
    caches = ([Path(cache_override).expanduser()] if cache_override and cache_override != '0' else [])
    caches.extend([home / 'Library' / 'Caches' / 'ms-playwright', home / '.cache' / 'ms-playwright'])
    for family, executable in (('chromium_headless_shell-', 'chrome-headless-shell'),
                               ('chromium-', 'Chromium'), ('chromium-', 'chrome')):
        for cache in caches:
            builds = sorted(
                (d for d in cache.glob(family + '*') if d.name[len(family):].isdigit()),
                key=lambda d: int(d.name[len(family):]), reverse=True,
            )
            for build in builds:
                for candidate in sorted(build.rglob(executable)):
                    if candidate.is_file() and os.access(candidate, os.X_OK):
                        return candidate
    chrome = Path('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome')
    if chrome.is_file() and os.access(chrome, os.X_OK):
        return chrome
    for name in ('chromium', 'chromium-browser', 'google-chrome'):
        candidate = shutil.which(name)
        if candidate:
            return Path(candidate).resolve()
    raise FileNotFoundError('未找到独立无头浏览器，请安装 Playwright Chromium 或 Google Chrome')


class _WebSocket:
    """RFC 6455 text transport for the loopback DevTools endpoint."""

    def __init__(self, url, *, timeout=TIMEOUT):
        endpoint = urlsplit(url)
        if endpoint.scheme != 'ws' or endpoint.hostname not in ('127.0.0.1', 'localhost'):
            raise ValueError('CDP 端点必须使用本机回环地址')
        self.timeout = timeout
        self.socket = socket.create_connection((endpoint.hostname, endpoint.port), timeout)
        self.socket.settimeout(timeout)
        self._buffer = bytearray()
        self._parts = bytearray()
        self._fragmented = False
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            path = endpoint.path or '/'
            if endpoint.query:
                path += '?' + endpoint.query
            self.socket.sendall((
                f'GET {path} HTTP/1.1\r\nHost: {endpoint.netloc}\r\n'
                'Upgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Version: 13\r\n'
                f'Sec-WebSocket-Key: {key}\r\n\r\n'
            ).encode())
            deadline = time.monotonic() + self.timeout
            header_end = -1
            while header_end < 0:
                header_end = self._buffer.find(b'\r\n\r\n')
                if header_end >= 0:
                    break
                if len(self._buffer) > 64 * 1024:
                    raise RuntimeError('DevTools WebSocket 握手响应过大')
                self._recv_into_buffer(deadline)
            header_block = bytes(self._buffer[:header_end + 4])
            del self._buffer[:header_end + 4]
            status, _, raw_headers = header_block.partition(b'\r\n')
            headers = http.client.parse_headers(io.BytesIO(raw_headers))
            expected = base64.b64encode(hashlib.sha1(
                (key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode(),
            ).digest()).decode()
            if (status.split()[1:2] != [b'101'] or headers.get('Upgrade', '').lower() != 'websocket'
                    or headers.get('Sec-WebSocket-Accept') != expected):
                raise RuntimeError('DevTools WebSocket 握手失败')
        except BaseException:
            self.close()
            raise

    def close(self):
        self.socket.close()

    def _send(self, opcode, payload):
        length = len(payload)
        head = bytearray([0x80 | opcode])
        if length < 126:
            head.append(0x80 | length)
        elif length <= 0xffff:
            head.extend(struct.pack('!BH', 0xfe, length))
        else:
            head.extend(struct.pack('!BQ', 0xff, length))
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index & 3] for index, value in enumerate(payload))
        self.socket.settimeout(self.timeout)
        self.socket.sendall(head + mask + masked)

    def send(self, data):
        self._send(1, json.dumps(data).encode())

    def _recv_into_buffer(self, deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError('等待 CDP 消息超时')
        ready, _, _ = select.select([self.socket], [], [], remaining)
        if not ready:
            raise TimeoutError('等待 CDP 消息超时')
        remaining = max(0.001, deadline - time.monotonic())
        self.socket.settimeout(remaining)
        try:
            chunk = self.socket.recv(65536)
        except TimeoutError as exc:
            raise TimeoutError('等待 CDP 消息超时') from exc
        finally:
            self.socket.settimeout(self.timeout)
        if not chunk:
            raise ConnectionError('DevTools WebSocket 已断开')
        self._buffer.extend(chunk)

    def _ensure(self, size, deadline):
        while len(self._buffer) < size:
            self._recv_into_buffer(deadline)

    def receive(self, deadline):
        while True:
            self._ensure(2, deadline)
            flags, length = self._buffer[0], self._buffer[1]
            opcode, final = flags & 0xf, bool(flags & 0x80)
            if flags & 0x70 or length & 0x80:
                raise RuntimeError('无效的 DevTools WebSocket 帧')
            offset = 2
            if length == 126:
                self._ensure(4, deadline)
                length = struct.unpack_from('!H', self._buffer, 2)[0]
                offset = 4
            elif length == 127:
                self._ensure(10, deadline)
                length = struct.unpack_from('!Q', self._buffer, 2)[0]
                offset = 10
            if length + len(self._parts) > 64 * 1024 * 1024:
                raise ValueError('CDP 消息超过 64 MiB')
            self._ensure(offset + length, deadline)
            payload = bytes(self._buffer[offset:offset + length])
            del self._buffer[:offset + length]
            if opcode == 8:
                raise ConnectionError('DevTools WebSocket 已关闭')
            if opcode == 9:
                self._send(10, payload)
            elif opcode in (0, 1):
                if (opcode == 0) != self._fragmented:
                    raise RuntimeError('无效的 DevTools WebSocket 分片')
                self._parts.extend(payload)
                self._fragmented = not final
                if final:
                    message = bytes(self._parts)
                    self._parts.clear()
                    return json.loads(message)
            elif opcode != 10:
                raise RuntimeError('DevTools WebSocket 返回了未知帧')


class _CDP:
    def __init__(self, transport, on_event):
        self.transport = transport
        self.on_event = on_event
        self.request_id = 0

    def call(self, method, _timeout=TIMEOUT, **params):
        self.request_id += 1
        request_id = self.request_id
        self.transport.send({'id': request_id, 'method': method, 'params': params})
        deadline = time.monotonic() + _timeout
        while True:
            reply = self.transport.receive(deadline)
            if 'method' in reply:
                self.on_event(reply['method'], reply.get('params') or {})
            elif reply.get('id') == request_id:
                if 'error' in reply:
                    raise RuntimeError(f"CDP {method} 失败 {reply['error']}")
                return reply.get('result', {})


class BrowserAuditor:
    """One isolated headless profile with CDP reporting and scenario-independent probes."""

    def __init__(self, *, executable=None, allow_http=(), timeout=TIMEOUT):
        self.executable = executable
        self.allow_http = frozenset(allow_http)
        self.timeout = timeout
        self._lifecycle = None
        self.process = None
        self.transport = None
        self.cdp = None
        self.viewport = 'default'
        self.console_errors = []
        self.page_errors = []
        self.http_failures = []
        self.timings = {}
        self.screenshots = {}
        self.errors = []
        self.requests = {}
        self.pending_headers = set()
        self._allowed_failures = set()
        self.event_stream_ready = False

    def __enter__(self):
        if self._lifecycle is not None:
            raise RuntimeError('浏览器验收上下文已进入')
        executable = self.executable or find_headless_browser()
        with ExitStack() as stack:
            stack.enter_context(_cleanup_on_exit(self.close))
            self.root = Path(tempfile.mkdtemp(prefix='tower-browser-', dir='/tmp')).resolve()
            profile = self.root / 'profile'
            home = self.root / 'home'
            profile.mkdir()
            home.mkdir()
            env = {key: os.environ[key] for key in ('PATH', 'LANG', 'TZ') if key in os.environ}
            env.update(HOME=str(home), TMPDIR=str(self.root), XDG_CONFIG_HOME=str(home / '.config'),
                       XDG_CACHE_HOME=str(home / '.cache'))
            log = self.root / 'chrome.log'
            flags = [
                '--headless=new', '--remote-debugging-address=127.0.0.1', '--remote-debugging-port=0',
                f'--user-data-dir={profile}', '--no-first-run', '--no-default-browser-check',
                '--disable-background-networking', '--disable-extensions', '--disable-sync', '--no-proxy-server',
            ]
            if sys.platform == 'darwin':
                flags.append('--use-mock-keychain')
            with log.open('wb') as output:
                self.process = subprocess.Popen([str(executable), *flags, 'about:blank'], cwd=self.root,
                                                env=env, stdout=output, stderr=output, start_new_session=True)
            active = profile / 'DevToolsActivePort'
            target = None
            deadline = time.monotonic() + self.timeout
            while time.monotonic() < deadline:
                if self.process.poll() is not None:
                    break
                try:
                    lines = active.read_text().splitlines()
                    port = int(lines[0])
                    status, _, body = _http(f'http://127.0.0.1:{port}/json/list', timeout=1)
                    pages = json.loads(body) if status == 200 else []
                    target = next((p for p in pages if p.get('type') == 'page'), None)
                    if target:
                        break
                except (OSError, ValueError, IndexError, http.client.HTTPException):
                    pass
                time.sleep(0.04)
            if self.process.poll() is not None or not target:
                excerpt = log.read_text(encoding='utf-8', errors='replace')[-1500:].strip()
                raise RuntimeError(f'无头浏览器 CDP 启动失败\n{excerpt}')
            self.transport = _WebSocket(target['webSocketDebuggerUrl'], timeout=self.timeout)
            self.cdp = _CDP(self.transport, self._event)
            for domain in ('Runtime', 'Log', 'Network', 'Page'):
                self.command(domain + '.enable')
            self._lifecycle = stack.pop_all()
        return self

    def __exit__(self, *exc):
        lifecycle, self._lifecycle = self._lifecycle, None
        lifecycle.close()

    @staticmethod
    def _wait_pgid_exit(pgid, *, timeout):
        deadline = time.monotonic() + timeout
        while True:
            try:
                os.killpg(pgid, 0)
            except (ProcessLookupError, PermissionError):
                return False
            if time.monotonic() >= deadline:
                return True
            time.sleep(0.02)

    def _terminate_process_group(self, process, *, wait_graceful):
        if wait_graceful:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        # Always tear down the dedicated browser process group so macOS helpers
        # (such as chrome_crashpad_handler) cannot outlive Browser.close or race rmtree.
        pgid_alive = True
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pgid_alive = False
        except PermissionError:
            if process.poll() is None:
                process.send_signal(signal.SIGTERM)
            pgid_alive = False
        if process.poll() is None:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        if pgid_alive:
            pgid_alive = self._wait_pgid_exit(process.pid, timeout=0.5)
        if process.poll() is None or pgid_alive:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pgid_alive = False
            except PermissionError:
                if process.poll() is None:
                    process.send_signal(signal.SIGKILL)
                pgid_alive = False
            if process.poll() is None:
                process.wait(timeout=2)
            if pgid_alive:
                self._wait_pgid_exit(process.pid, timeout=0.5)

    def close(self):
        try:
            process, self.process = self.process, None
            transport, self.transport = self.transport, None
            cdp, self.cdp = self.cdp, None
            browser_close_sent = False
            if transport is not None:
                try:
                    if cdp is not None:
                        transport.send({'id': cdp.request_id + 1, 'method': 'Browser.close'})
                        browser_close_sent = True
                except OSError:
                    pass
                finally:
                    transport.close()
            if process is not None:
                self._terminate_process_group(process, wait_graceful=browser_close_sent)
        finally:
            if hasattr(self, 'root') and self.root.exists():
                shutil.rmtree(self.root)

    def command(self, method, **params):
        return self.cdp.call(method, _timeout=self.timeout, **params)

    def evaluate(self, expression):
        result = self.command('Runtime.evaluate', expression=expression, returnByValue=True, awaitPromise=True)
        if result.get('exceptionDetails'):
            details = result['exceptionDetails']
            raise RuntimeError(details.get('exception', {}).get('description') or details.get('text'))
        return result.get('result', {}).get('value')

    def wait_for(self, expression, description):
        deadline = time.monotonic() + self.timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                value = self.cdp.call('Runtime.evaluate', _timeout=remaining,
                                      expression=expression, returnByValue=True)
            except TimeoutError:
                break
            if value.get('result', {}).get('value'):
                return
            pause = min(0.02, deadline - time.monotonic())
            if pause <= 0:
                break
            time.sleep(pause)
        raise TimeoutError(f'等待{description}超时')

    def set_viewport(self, name):
        width, height, mobile = VIEWPORTS[name]
        self.command('Emulation.setDeviceMetricsOverride', width=width, height=height,
                     deviceScaleFactor=1, mobile=mobile, screenWidth=width, screenHeight=height)
        self.command('Emulation.setTouchEmulationEnabled', enabled=mobile)
        # A mobile viewport is emulated within Chromium.
        self.viewport = name

    def _event(self, method, params):
        if method == 'Runtime.consoleAPICalled' and params.get('type') in ('error', 'assert'):
            message = ' '.join(str(arg.get('value', arg.get('description', ''))) for arg in params.get('args', []))
            self.console_errors.append(message)
        elif method == 'Runtime.exceptionThrown':
            info = params['exceptionDetails']
            self.page_errors.append(info.get('exception', {}).get('description') or info['text'])
        elif method == 'Log.entryAdded':
            entry = params['entry']
            if entry.get('level') == 'error':
                text = entry.get('text', '')
                if entry.get('source') == 'network':
                    url = entry.get('url') or self.requests.get(entry.get('networkRequestId'), '')
                    self.console_errors.append({'url': url, 'text': text})
                else:
                    self.console_errors.append(text)
        elif method == 'Network.requestWillBeSent':
            request_id = params['requestId']
            redirect = params.get('redirectResponse')
            if redirect and redirect['status'] >= 400:
                self._http_failure(redirect['url'], status=redirect['status'])
            self.requests[request_id] = params['request']['url']
            self.pending_headers.add(request_id)
        elif method == 'Network.responseReceived':
            request_id = params['requestId']
            self.pending_headers.discard(request_id)
            response = params['response']
            url, status = response['url'], response['status']
            if url:
                self.requests[request_id] = url
            if status >= 400:
                self._http_failure(url, status=status)
        elif method == 'Network.eventSourceMessageReceived':
            url = self.requests.get(params['requestId'], '')
            if urlsplit(url).path == '/api/events' and params.get('eventName') == 'message':
                self.event_stream_ready = True
        elif method in ('Network.loadingFailed', 'Network.loadingFinished'):
            request_id = params['requestId']
            self.pending_headers.discard(request_id)
            if method == 'Network.loadingFailed' and not params.get('canceled'):
                url = self.requests.get(request_id, '')
                self._http_failure(url, error=params.get('errorText', ''))

    def _http_failure(self, url, **detail):
        if url in self.allow_http or urlsplit(url).path in self.allow_http:
            self._allowed_failures.add(url)
            return
        entry = {'url': url, **detail}
        if entry not in self.http_failures:
            self.http_failures.append(entry)

    def navigate(self, board):
        started = time.monotonic()
        result = self.command('Page.navigate', url=board.bootstrap_auth_url())
        if result.get('errorText'):
            raise RuntimeError(result['errorText'])
        self.wait_for(f"document.querySelector({json.dumps(ROW_SELECTOR)}) !== null", '会话列表首屏就绪')
        self.timings['list_ready_ms'] = _elapsed(started)

    def _row(self, sid):
        sid = str(uuid.UUID(sid))
        return f'.task-swipe[data-session-id="{sid}"] a.task'

    def select_session(self, sid, *, expected_text=None):
        row = json.dumps(self._row(sid))
        self.wait_for(f'document.querySelector({row}) !== null', '目标会话出现')
        started = time.monotonic()
        self.evaluate(f'document.querySelector({row}).click()')
        document_ready = f"""document.querySelector({row})?.classList.contains('selected')
          && document.querySelector('#messages .bubble') !== null"""
        if expected_text:
            document_ready += f" && document.querySelector('#messages').innerText.includes({json.dumps(expected_text)})"
        self.wait_for(document_ready, '会话详情渲染')
        self.timings['select_ms'] = _elapsed(started)

    def complete_and_select(self, board, sid, *, final_text=RACE_FINAL):
        deadline = time.monotonic() + self.timeout
        while not self.event_stream_ready:
            if time.monotonic() >= deadline:
                raise TimeoutError('等待真实 SSE 连接超时')
            self.evaluate('true')
            time.sleep(0.02)

        row = json.dumps(self._row(sid))
        self.wait_for(f"!!document.querySelector({row})?.querySelector('.status-icon.running')", '目标处于运行态')
        # Install the observer before the server emits the completion and click in
        # the same DOM update, before timer-scheduled prefetch can mask the race.
        browser_start = self.evaluate(f"""(() => {{
          const target = {row};
          const text = {json.dumps(final_text)};
          const clock = window.__towerAuditCompletion = {{clicked: null, rendered: null}};
          const observer = new MutationObserver(() => {{
            const row = document.querySelector(target);
            if (clock.clicked === null && row?.querySelector('.status-icon.done, .status-icon.done-unread')) {{
              clock.clicked = performance.now();
              row.click();
            }}
            if (clock.clicked !== null && row?.classList.contains('selected')
                && document.querySelector('#messages')?.innerText.includes(text)) {{
              clock.rendered = performance.now();
              observer.disconnect();
            }}
          }});
          observer.observe(document.body, {{subtree: true, childList: true, attributes: true}});
          return performance.now();
        }})()""")
        board.mark_session_completed(sid, final_text=final_text)
        self.wait_for("window.__towerAuditCompletion?.rendered != null", 'SSE 完成切换后点击并渲染新终答')
        clock = self.evaluate('window.__towerAuditCompletion')
        self.timings['completion_click_ms'] = round(clock['clicked'] - browser_start, 2)
        self.timings['completion_render_ms'] = round(clock['rendered'] - browser_start, 2)
        self.timings['click_to_final_ms'] = round(clock['rendered'] - clock['clicked'], 2)

    def settle(self):
        # Keep listening through late boot. Some fetch callers only read headers,
        # so Chromium may retain their body without a loadingFinished event.
        deadline = time.monotonic() + self.timeout
        quiet_since = None
        while time.monotonic() < deadline:
            self.evaluate('true')
            now = time.monotonic()
            quiet_since = None if self.pending_headers else (quiet_since or now)
            if quiet_since is not None and now - quiet_since >= 0.3:
                return
            time.sleep(0.04)
        raise TimeoutError('等待首屏 HTTP 请求收尾超时')

    def capture(self, destination, *, name=None):
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        image = self.command('Page.captureScreenshot', format='png', captureBeyondViewport=False)
        destination.write_bytes(base64.b64decode(image['data'], validate=True))
        self.screenshots[name or self.viewport] = str(destination.resolve())

    def report(self):
        # Chromium emits a duplicate generic console diagnostic for HTTP errors.
        # Suppress it only when it names a resource on the explicit HTTP allowlist.
        console = [entry for entry in self.console_errors
                   if not isinstance(entry, dict) or entry['url'] not in self._allowed_failures]
        console = [entry['text'] if isinstance(entry, dict) else entry for entry in console]
        return {
            'console_errors': console, 'page_errors': list(self.page_errors),
            'http_failures': list(self.http_failures), 'timings': dict(self.timings),
            'screenshots': dict(self.screenshots), 'errors': list(self.errors),
            'passed': not (console or self.page_errors or self.http_failures or self.errors),
        }


def _elapsed(started):
    return round((time.monotonic() - started) * 1000, 2)


def _write_json(path, value):
    output = json.dumps(value, indent=2, ensure_ascii=False)
    if path is not None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(output + '\n')
                stream.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)
    print(output, flush=True)


def _serve(scenario, out_info):
    with IsolatedBoardAuditServer() as board:
        sessions = board.seed_scenario(scenario)
        _write_json(out_info, {'base_url': board.base_url, 'auth_url': board.bootstrap_auth_url(),
                               'sessions': sessions})
        threading.Event().wait()


def _audit(args):
    viewports = dict.fromkeys(args.viewports.split(','))
    bad = set(viewports) - VIEWPORTS.keys()
    if bad:
        raise ValueError(f'未知视口 {", ".join(sorted(bad))}')
    report = {'scenario': args.scenario, 'console_errors': [], 'page_errors': [], 'http_failures': [],
              'timings': {}, 'screenshots': {}, 'errors': [], 'passed': True}
    for name in viewports:
        with IsolatedBoardAuditServer() as board, BrowserAuditor(allow_http=args.allow_http) as auditor:
            sessions = board.seed_scenario(args.scenario)
            default = 'team' if args.scenario == 'basic' else 'session' if args.scenario == 'schedules' else next(iter(sessions))
            target = args.select or default
            sid = sessions.get(target, target)
            try:
                auditor.set_viewport(name)
                auditor.navigate(board)
                if args.scenario == 'completion-race' and sid == sessions['race']:
                    auditor.complete_and_select(board, sid)
                else:
                    auditor.select_session(sid)
                auditor.settle()
                if args.probe:
                    if auditor.evaluate(args.probe) is not True:
                        raise AssertionError('自定义 JS 探针须返回 true')
                    auditor.settle()
            except (AssertionError, OSError, ValueError, RuntimeError) as exc:
                auditor.errors.append(str(exc))
            try:
                auditor.capture(Path(args.out_dir) / f'{args.scenario}-{name}.png', name=name)
            except (OSError, ValueError, RuntimeError) as exc:
                auditor.errors.append(str(exc))
            current = auditor.report()
            report['timings'][name] = current['timings']
            report['screenshots'].update(current['screenshots'])
            for category in ('console_errors', 'page_errors', 'http_failures', 'errors'):
                report[category].extend({'viewport': name, 'detail': item} for item in current[category])
            report['passed'] &= current['passed']
    _write_json(args.report, report)
    return 0 if report['passed'] else 1


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) == 2 and argv[0] == '_board':
        _board_child(Path(argv[1]))
        return 0
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='mode', required=True)
    serve = commands.add_parser('serve', help='启动隔离 Board 并提供一次性认证入口')
    serve.add_argument('--scenario', choices=SCENARIOS, required=True)
    serve.add_argument('--out-info')
    audit = commands.add_parser('audit', help='运行独立浏览器验收并输出截图与审计报告')
    audit.add_argument('--scenario', choices=SCENARIOS, required=True)
    audit.add_argument('--out-dir', required=True)
    audit.add_argument('--viewports', default='desktop,mobile')
    audit.add_argument('--select', metavar='SID_OR_KEY')
    audit.add_argument('--report')
    audit.add_argument('--probe', metavar='JS', help='详情加载后求值，必须返回 true')
    audit.add_argument('--allow-http', action='append', default=[], metavar='URL_OR_PATH')
    args = parser.parse_args(argv)
    try:
        if args.mode == 'serve':
            _serve(args.scenario, args.out_info)
            return 0
        return _audit(args)
    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, RuntimeError) as exc:
        print(f'验收失败 {exc}', file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
