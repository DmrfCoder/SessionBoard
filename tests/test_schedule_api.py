"""Exercise scheduling through the real authenticated loopback Board handler."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(1, str(ROOT / 'scripts'))

import session_hosts
from tatai import identity, paths
from tatai.core import board as core_board, schedule_store, teams
from tatai.remote.routes import check_request, check_share_request
from tatai.web import auth, summary
from tatai.web.handler import Handler

SID = 'aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee'
CHILD_SID = 'bbbbbbbb-cccc-4ddd-8eee-ffffffffffff'
MISSING_JOB = 'sched_0123456789ab'
MISSING_RUN = 'srun_0123456789abcdef'
BASE = '/api/schedules'


def _operations(job_id, run_id):
    root = f'{BASE}/{job_id}'
    return (
        ('GET', BASE), ('GET', f'{BASE}/runs'), ('GET', root), ('GET', f'{root}/runs'),
        ('POST', BASE), ('POST', f'{BASE}/preview'), ('PUT', root),
        ('POST', f'{root}/delete'), ('POST', f'{root}/pause'), ('POST', f'{root}/resume'),
        ('POST', f'{root}/run-now'), ('POST', f'{root}/extend'),
        ('POST', f'{root}/redeliver'), ('POST', f'{root}/transfer'), ('POST', f'{BASE}/runs/{run_id}/cancel'),
    )


class ScheduleHTTPTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.data = Path(temp.name)
        values = {
            'DATA_DIR': self.data,
            'READ_MARKERS_FILE': self.data / 'read-markers.json',
            'ARCHIVED_FILE': self.data / 'archived-sessions.json',
            'CREATED_THREADS_FILE': self.data / 'created-threads.json',
            'FOLLOWUP_REQUESTS_FILE': self.data / 'followup-requests.json',
            'UPLOADS_DIR': self.data / 'uploads',
            'DRAFTS_DIR': self.data / 'uploads' / '.drafts',
        }
        for key, value in values.items():
            self.use_patch(paths, key, value)
        self.use_patch(session_hosts, 'DATA_DIR', self.data)
        self.use_patch(session_hosts, 'DB', self.data / 'hosts.sqlite3')
        self.use_patch(session_hosts, 'observed_sessions', Mock(return_value=[]))
        self.use_patch(core_board, 'observation_boundary', Mock(return_value=1))
        auth.set_auth_enforce(True, data_dir=self.data)
        self.board = core_board.Board(('127.0.0.1', 0), Handler)
        # macOS can assign one of the real Tower ports even when requesting an ephemeral port.
        while self.board.server_address[1] in {50542, 50543, 50544}:
            self.board.server_close()
            self.board = core_board.Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        self.use_patch(self.board, 'feishu_service', Mock(return_value=None))
        self.board.sessions[SID] = {
            'session_id': SID, 'provider': 'codex', 'status': 'running',
            'title': '隔离测试会话', 'created_by_board': True, 'cwd': str(self.data),
        }
        self.origin = f'http://127.0.0.1:{self.port}'
        self.tool = {'X-Board-Token': self.board.token}
        self.browser = {
            'Cookie': f'{identity.COOKIE_SESSION}={self.board.auth.issue_session_cookie_value()}',
            'Origin': self.origin,
        }
        device_id = base64.urlsafe_b64encode(b'd' * 32).decode('ascii').rstrip('=')
        self.remote = {
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: device_id,
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
        }
        self.thread = threading.Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()
        self.addCleanup(self.close_board)

    def use_patch(self, obj, key, value):
        item = patch.object(obj, key, value)
        item.start()
        self.addCleanup(item.stop)

    def close_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.thread.join(timeout=2)

    def request(self, method, path, body=None, *, headers=None):
        request_headers = dict(self.tool if headers is None else headers)
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode('utf-8') if not isinstance(body, bytes) else body
            request_headers.setdefault('Content-Type', 'application/json')
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=5)) as connection:
            connection.request(method, path, body=raw, headers=request_headers)
            response = connection.getresponse()
            data = response.read()
            content_type = response.getheader('Content-Type', '')
            if content_type.startswith('application/json'):
                data = json.loads(data)
            return response.status, data

    def payload(self, **fields):
        payload = {
            'name': '会话回访', 'schedule_kind': 'interval', 'interval_seconds': 3600, 'timezone': 'UTC',
            'target_kind': 'session_followup', 'target_config': {'session_id': SID, 'prompt': '检查本轮'},
        }
        payload.update(fields)
        if payload['schedule_kind'] != 'interval':
            payload.pop('interval_seconds')
        return payload

    def create(self, **fields):
        status, response = self.request('POST', BASE, self.payload(**fields))
        self.assertEqual(status, 201, response)
        self.assertIsInstance(response['next_runs'], list)
        return response['job']

    def test_callback_actions_validate_before_engine_and_return_ack(self):
        job = self.create()
        root = f'{BASE}/{job["job_id"]}'
        engine = SimpleNamespace(notify_changed=Mock(), redeliver_watch_callback=Mock(return_value=job),
                                 transfer_watch_callback=Mock(return_value=job))
        with patch.object(self.board, 'scheduler_engine', return_value=engine):
            for payload in ({'unknown': True}, {'allow_unarchive': 1}, {'allow_restore_worktree': None}):
                self.assertEqual(self.request('POST', root + '/redeliver', payload)[0], 400)
            for payload in ({}, {'new_session': 1}, {'new_session': False}, {'target_session_id': 'bad'},
                            {'target_session_id': SID, 'new_session': True}, {'new_session': True, 'host': []},
                            {'new_session': True, 'cwd': 'relative'}, {'new_session': True, 'cwd': '/bad\npath'},
                            {'new_session': True, 'extra': 'ignored'}):
                self.assertEqual(self.request('POST', root + '/transfer', payload)[0], 400)
            engine.redeliver_watch_callback.assert_not_called()
            engine.transfer_watch_callback.assert_not_called()
            for payload in ({}, {'allow_unarchive': True}, {'allow_restore_worktree': True},
                            {'allow_unarchive': False, 'allow_restore_worktree': False}):
                code, body = self.request('POST', root + '/redeliver', payload)
                self.assertEqual(code, 202, body)
                self.assertIn('event', body)
                engine.redeliver_watch_callback.assert_called_with(job['job_id'], **payload)
            for payload in ({'target_session_id': SID}, {'new_session': True},
                            {'new_session': True, 'host': 'claude', 'cwd': str(self.data)}):
                code, body = self.request('POST', root + '/transfer', payload)
                self.assertEqual(code, 202, body)
                engine.transfer_watch_callback.assert_called_with(job['job_id'], **payload)

    def test_real_callback_api_rearms_and_transfers_persisted_outbox(self):
        from tatai.core.schedule_engine import _Execution
        engine = self.board.scheduler_engine()
        job = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120)
        run = schedule_store.create_manual_run(job['job_id'])
        body = engine._build_watch_callback_payload(_Execution(job, run))
        _, event = schedule_store.enqueue_watch_callback(job['job_id'], run_id=run['run_id'],
            trigger='relay', target_session_id=SID, payload=body)
        schedule_store.dead_letter_watch_callback(event['event_id'], wait_reason='checkpoint_blocked', error='blocked')
        root = f'{BASE}/{job["job_id"]}'
        # Real engine/store; target remains normally busy, so no host process is launched.
        code, response = self.request('POST', root + '/redeliver', {})
        self.assertEqual(code, 202, response)
        self.assertEqual(response['job']['job_id'], job['job_id'])
        self.assertEqual(response['event']['event_id'], event['event_id'])
        def parked():
            return schedule_store.get_callback_event(event['event_id'])['wait_reason'] == 'session_busy'
        deadline = time.monotonic() + 3
        while not parked() and time.monotonic() < deadline:
            threading.Event().wait(.01)
        self.assertTrue(parked())
        self.assertEqual(schedule_store.get_callback_event(event['event_id'])['status'], 'pending')
        self.board.sessions[CHILD_SID] = dict(self.board.sessions[SID], session_id=CHILD_SID)
        code, response = self.request('POST', root + '/transfer', {'target_session_id': CHILD_SID})
        self.assertEqual(code, 202, response)
        self.assertEqual(response['job']['job_id'], job['job_id'])
        self.assertEqual(response['event']['event_id'], event['event_id'])
        deadline = time.monotonic() + 3
        while not parked() and time.monotonic() < deadline:
            threading.Event().wait(.01)
        self.assertTrue(parked())
        transferred = schedule_store.get_callback_event(event['event_id'])
        self.assertEqual(transferred['target_session_id'], CHILD_SID)
        self.assertEqual(transferred['idempotency_key'], event['idempotency_key'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['wakeup_count'], 0)

    def test_pause_and_delete_cancel_inflight_callbacks(self):
        for action in ('pause', 'delete'):
            job = self.create()
            engine = SimpleNamespace(cancel_pending_job_runs=Mock(), cancel_job_callbacks=Mock(), notify_changed=Mock())
            with patch.object(self.board, 'scheduler_engine', return_value=engine):
                self.assertEqual(self.request('POST', f'{BASE}/{job["job_id"]}/{action}', {})[0], 200)
            engine.cancel_pending_job_runs.assert_called_once_with(job['job_id'])
            engine.cancel_job_callbacks.assert_called_once_with(job['job_id'])

    def test_callback_pending_filter_and_remote_action_parity(self):
        with patch.object(schedule_store, 'list_jobs', return_value=[]) as listing:
            self.assertEqual(self.request('GET', BASE + '?status=callback_pending')[0], 200)
            listing.assert_called_with(status='callback_pending')
        self.assertTrue(check_request('GET', BASE + '?status=callback_pending', [], 0, {}).allowed)
        for action in ('redeliver', 'transfer'):
            path = f'{BASE}/{MISSING_JOB}/{action}'
            self.assertTrue(check_request('POST', path, [('Content-Type', 'application/json')], 2, {}).allowed)
            self.assertFalse(check_share_request('POST', path, [('Content-Type', 'application/json')], 2, {}).allowed)

    def await_run(self, job_id, *, status):
        deadline = time.monotonic() + 4
        while time.monotonic() < deadline:
            _, data = self.request('GET', f'{BASE}/{job_id}/runs')
            if data['runs'] and data['runs'][0]['status'] == status:
                return data['runs'][0]
            threading.Event().wait(0.01)
        self.fail(f'运行记录未达到状态 {status}')

    def test_local_browser_tool_and_remote_device_authenticate_writes_and_reads(self):
        for principal in (self.browser, self.tool, self.remote):
            with self.subTest(principal=next(iter(principal))):
                status, data = self.request('POST', BASE, self.payload(), headers=principal)
                self.assertEqual(status, 201, data)
                status, detail = self.request('GET', f'{BASE}/{data["job"]["job_id"]}', headers=principal)
                self.assertEqual(status, 200)
                self.assertEqual(detail['job'], data['job'])
        self.assertEqual(self.request('GET', BASE)[1]['summary']['active'], 3)

    def test_share_guest_and_unauthenticated_requests_cannot_reach_any_schedule_route(self):
        job = self.create()
        run = schedule_store.create_manual_run(job['job_id'])
        share = self.board.share_store().create(SID, mode='chat', tool_policy='trusted')
        scope = {
            auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
            auth.HEADER_SHARE_ID: share.share_id_str,
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
        }
        for method, path in _operations(job['job_id'], run['run_id']):
            with self.subTest(method=method, path=path):
                payload = None if method == 'GET' else {}
                status, data = self.request(method, path, payload, headers=scope)
                self.assertEqual((status, data['error']), (403, 'forbidden'))
                status, data = self.request(method, path, payload, headers={})
                self.assertEqual((status, data['error']), (401, 'authentication_required'))
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'active')
        self.assertEqual(schedule_store.get_run(run['run_id'])['status'], 'running')
        auth.set_auth_enforce(False, data_dir=self.data)
        self.assertEqual(self.request('GET', BASE, headers={})[0], 401)
        self.assertEqual(self.request('GET', BASE, headers=scope)[0], 403)

    def test_schedule_reads_update_pause_resume_and_delete(self):
        job = self.create(created_by_session_id=CHILD_SID)
        self.create(name='其他任务', target_config={'session_id': CHILD_SID, 'prompt': '检查其他会话'})
        path = f'{BASE}/{job["job_id"]}'
        status, data = self.request('GET', f'{BASE}?session_id={SID}&status=active')
        self.assertEqual(status, 200)
        self.assertEqual(data['jobs'], [job])
        self.assertTrue(data['timezone'])
        self.assertEqual((data['summary']['active'], data['summary']['running']), (2, 0))

        status, changed = self.request('PUT', path, {'name': '更新回访', 'interval_seconds': 7200})
        self.assertEqual(status, 200)
        self.assertEqual(changed['job']['name'], '更新回访')
        first = changed['next_runs'][0]['scheduled_for']
        self.assertEqual(first, changed['job']['next_run_at'])
        self.assertAlmostEqual(changed['next_runs'][1]['scheduled_for'] - first, 7200)
        before_events = self.board.event_seq
        engine = self.board.scheduler_engine()

        with patch.object(engine, 'notify_changed', wraps=engine.notify_changed) as wake:
            status, paused = self.request('POST', f'{path}/pause', {'reason': '例行维护'}, headers=self.browser)
            self.assertEqual(status, 200)
            self.assertEqual((paused['job']['status'], paused['job']['last_error']), ('paused', '例行维护'))
            status, resumed = self.request('POST', f'{path}/resume', headers=self.remote)
            self.assertEqual(status, 200)
            self.assertEqual(resumed['next_runs'][0]['scheduled_for'], resumed['job']['next_run_at'])
            status, deleted = self.request('POST', f'{path}/delete', {})
            self.assertEqual(status, 200)
            self.assertEqual(deleted, {'ok': True, 'deleted': True, 'job_id': job['job_id']})
        self.assertEqual(wake.call_count, 3)
        self.assertGreaterEqual(self.board.event_seq, before_events + 3)
        self.assertEqual(self.request('GET', path), (404, {'error': '定时任务不存在'}))
        self.assertEqual(self.request('POST', f'{path}/delete'), (404, {'error': '定时任务不存在'}))

    def test_http_pause_and_delete_discard_queued_watch_wakeups(self):
        engine = self.board.scheduler_engine()
        dispatcher = Mock()
        notices = Mock()
        self.use_patch(engine, 'followup_dispatcher', dispatcher)
        self.use_patch(self.board, 'feishu_service', Mock(return_value=SimpleNamespace(send_schedule_notice=notices)))
        for action in ('pause', 'delete'):
            with self.subTest(action=action):
                with self.board.lock:
                    self.board.sessions[SID]['status'] = 'running'
                job = self.create(job_kind='async_watch', schedule_kind='interval', target_kind='script_check',
                                  max_wakeups=1, target_config={
                                      'script_type': 'py', 'script_content': 'print("就绪")',
                                      'condition': 'exit_zero', 'escalate_target': {
                                          'target_kind': 'session_followup',
                                          'target_config': {'session_id': SID, 'prompt': '获取产物'},
                                      },
                                  })
                path = f'{BASE}/{job["job_id"]}'
                status, data = self.request('POST', f'{path}/run-now')
                self.assertEqual(status, 202, data)
                rid = data['run']['run_id']
                deadline = time.monotonic() + 4
                while time.monotonic() < deadline:
                    current = schedule_store.get_job(job['job_id'])
                    callback = current.get('pending_callback')
                    if callback and callback['wait_reason'] == 'session_busy':
                        break
                    threading.Event().wait(0.01)
                else:
                    self.fail('守望未进入持久化待投递队列')
                self.assertEqual(schedule_store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
                status, response = self.request('POST', f'{path}/{action}')
                self.assertEqual(status, 200, response)
                self.assertEqual(schedule_store.get_callback_event(callback['event_id'])['status'], 'canceled')
                with self.board.lock:
                    self.board.sessions[SID]['status'] = 'completed'
                engine.notify_session_idle(SID)
                engine.tick_once()
                self.assertEqual(schedule_store.watch_chain_state(job['root_run_id'])['wakeup_count'], 0)
                dispatcher.assert_not_called()
                notices.assert_not_called()
                if action == 'pause':
                    self.assertEqual(response['job']['status'], 'paused')
                    run = schedule_store.get_run(rid)
                    self.assertFalse(run['request_id'])
                    status, resumed = self.request('POST', f'{path}/resume')
                    self.assertEqual(status, 200, resumed)
                    self.assertEqual(resumed['job']['status'], 'active')
                else:
                    self.assertTrue(response['deleted'])
                    self.assertIsNone(schedule_store.get_run(rid))

    def test_preview_normalizes_at_timezone_quiet_hours_and_bounds(self):
        status, data = self.request('POST', f'{BASE}/preview', {
            'schedule_kind': 'cron', 'cron_expr': '0 2 * * *', 'timezone': 'Asia/Shanghai', 'count': 20,
            'quiet_hours': {'start': '22:00', 'end': '07:30', 'action': 'defer'},
        })
        self.assertEqual(status, 200)
        self.assertEqual(data['timezone'], 'Asia/Shanghai')
        self.assertEqual(len(data['next_runs']), 20)
        self.assertTrue(all(r['local_iso'].endswith('T07:30:00+08:00') for r in data['next_runs']))
        status, data = self.request('POST', f'{BASE}/preview', {
            'schedule_kind': 'once', 'run_at': '2099-01-01T03:30:00+02:00', 'timezone': 'UTC',
        })
        self.assertEqual(status, 200)
        self.assertEqual(data['next_runs'], [{
            'scheduled_for': datetime(2099, 1, 1, 1, 30, tzinfo=timezone.utc).timestamp(),
            'local_iso': '2099-01-01T01:30:00+00:00',
        }])
        for invalid in ({'count': 21}, {'count': True}, {'timezone': 'no-such-zone'}, {'interval_seconds': 1},
                        {'run_at': 'bad'}, {'name': '未知参数'}, {'quiet_hours': {}}, {'schedule_kind': 'instant'}):
            with self.subTest(invalid=invalid):
                status, error = self.request('POST', f'{BASE}/preview', {
                    'schedule_kind': 'interval', 'interval_seconds': 60, **invalid,
                })
                self.assertEqual(status, 400, error)
                self.assertTrue(error['error'])
        self.assertIsNone(self.board.scheduler)

    def test_script_content_requires_opt_in_on_detail(self):
        job = self.create(target_kind='script_check', target_config={
            'script_type': 'py', 'script_content': 'print("ok")\n',
        })
        url = f'{BASE}/{job["job_id"]}'
        self.assertNotIn('script_content', self.request('GET', url)[1]['job'])
        self.assertEqual(self.request('GET', f'{url}?include_script=1')[1]['job']['script_content'], 'print("ok")\n')
        self.assertEqual(self.request('GET', f'{url}?include_script=2')[0], 400)

    def test_watch_preflight_admits_only_healthy_pending_probes(self):
        target = {'script_type': 'sh', 'condition': 'exit_zero', 'escalate_target': {
            'target_kind': 'session_followup', 'target_config': {'session_id': SID, 'prompt': '核对原作业'},
        }}
        payload = self.payload(job_kind='async_watch', target_kind='script_check',
                               target_config=target, preflight=True)
        for source, expected, outcome in (
            ('echo "ssh: Connection refused" >&2; exit 255', 422, 'probe_error'),
            ('echo "already ready"; exit 0', 409, 'triggered'),
        ):
            with self.subTest(outcome=outcome):
                status, body = self.request('POST', BASE, {**payload, 'script_content': source})
                self.assertEqual(status, expected, body)
                self.assertEqual(body['preflight']['outcome'], outcome)
                self.assertEqual(schedule_store.list_jobs(), [])
                self.assertEqual(schedule_store.list_runs(), [])
                if status == 422:
                    self.assertEqual(body['preflight']['exit_code'], 255)
                    self.assertIn('Connection refused', body['preflight']['stderr_tail'])
                else:
                    self.assertIn('--no-preflight', body['error'])
        source = 'echo "still pending"; exit 1'
        status, body = self.request('POST', BASE, {**payload, 'script_content': source})
        self.assertEqual(status, 201, body)
        self.assertEqual(body['preflight']['outcome'], 'pending')
        job = body['job']
        self.assertEqual((job['watch_meta']['check_count'], job['watch_meta']['last_check_excerpt']),
                         (0, 'still pending'))
        self.assertIsNone(job['watch_meta']['last_check_at'])

        url = f'{BASE}/{job["job_id"]}'
        status, body = self.request('PUT', url, {'name': '复用现有脚本', 'preflight': True})
        self.assertEqual(status, 200, body)
        self.assertEqual(body['preflight']['stdout_tail'].strip(), 'still pending')
        status, body = self.request('PUT', url, {'script_content': 'exit 127', 'preflight': True})
        self.assertEqual(status, 422, body)
        self.assertEqual(schedule_store.get_job(job['job_id'], include_script=True)['script_content'], source)
        self.assertEqual(schedule_store.list_runs(), [])
        self.assertEqual(self.request('POST', BASE, {**payload, 'preflight': 1})[0], 400)
        self.assertEqual(self.request('PUT', url, {'preflight': None})[0], 400)

    def observe_payload(self, script):
        return self.payload(
            job_kind='async_watch', target_kind='script_check', preflight=True, script_content=script,
            target_config={'script_type': 'sh', 'condition': 'observe', 'escalate_target': {
                'target_kind': 'session_followup', 'target_config': {'session_id': SID, 'prompt': '读取原查询'},
            }},
        )

    def test_observe_post_and_put_preflight_seed_and_replace_observation_cache(self):
        judge = Mock(return_value={'ok': True, 'verdict': 'running', 'reason': '作业仍在执行'})
        self.use_patch(self.board.scheduler_engine(), 'observation_judge', judge)
        initial = """printf '%s\n' '{"state":"RUNNING","detail":"进度 25%"}'"""
        status, body = self.request('POST', BASE, self.observe_payload(initial))
        self.assertEqual(status, 201, body)
        detail = body['preflight']
        self.assertEqual((detail['outcome'], detail['state_key'], detail['verdict'], detail['reason']),
                         ('pending', 'running', 'running', '作业仍在执行'))
        job = body['job']
        meta = job['watch_meta']
        self.assertEqual((meta['observe_running_states'], meta['observe_baseline_state'], meta['observe_judge_calls']),
                         (['running'], 'running', 1))
        self.assertEqual(meta['last_check_excerpt'], 'RUNNING\n进度 25%')
        self.assertEqual(judge.call_args.kwargs['cwd'], str(self.data))

        url = f'{BASE}/{job["job_id"]}'
        judge.return_value = {'ok': True, 'verdict': 'terminal', 'reason': '外部查询已成功'}
        status, body = self.request('PUT', url, {'preflight': True, 'name': '修改名称'})
        self.assertEqual(status, 409, body)
        self.assertEqual(body['preflight']['verdict'], 'terminal')
        self.assertIn('外部查询已成功', body['error'])
        self.assertEqual(schedule_store.get_job(job['job_id'])['name'], job['name'])
        self.assertIsNone(judge.call_args.args[0]['previous_state'])

        judge.return_value = {'ok': True, 'verdict': 'running', 'reason': '仍在排队'}
        status, body = self.request('PUT', url, {
            'preflight': True, 'script_content': """printf '%s\n' '{"phase":"QUEUED","detail":"位置 2"}'""",
        })
        self.assertEqual(status, 200, body)
        self.assertEqual(body['preflight']['state_key'], 'queued')
        meta = body['job']['watch_meta']
        self.assertEqual((meta['observe_running_states'], meta['observe_baseline_state'], meta['observe_judge_calls']),
                         (['queued'], 'queued', 1))
        self.assertEqual(meta['last_check_excerpt'], 'QUEUED\n位置 2')
        self.assertEqual(schedule_store.list_runs(), [])

    def test_observe_preflight_rejects_terminal_probe_error_and_empty_output(self):
        judge = Mock()
        self.use_patch(self.board.scheduler_engine(), 'observation_judge', judge)
        for script, verdict, reason, expected, outcome in (
            ('echo SUCCESSED', 'terminal', '外部作业已完成', 409, 'triggered'),
            ('echo ERROR_PARSE', 'probe_error', '响应解析失败', 422, 'probe_error'),
            ('exit 0', None, '观测探针未输出状态内容', 422, 'probe_error'),
        ):
            with self.subTest(outcome=outcome, verdict=verdict):
                judge.reset_mock()
                judge.return_value = {'ok': True, 'verdict': verdict, 'reason': reason}
                status, body = self.request('POST', BASE, self.observe_payload(script))
                self.assertEqual(status, expected, body)
                self.assertEqual(body['preflight']['outcome'], outcome)
                self.assertIn(reason, body['error'])
                if verdict is None:
                    judge.assert_not_called()
                    self.assertNotIn('state_key', body['preflight'])
                else:
                    judge.assert_called_once()
                    self.assertEqual(body['preflight']['verdict'], verdict)
                self.assertEqual(schedule_store.list_jobs(), [])
                self.assertEqual(schedule_store.list_runs(), [])

    def test_observe_preflight_admits_unverified_baseline_when_judge_unavailable(self):
        judge = Mock(return_value={'ok': False, 'error': '裁判通道离线'})
        self.use_patch(self.board.scheduler_engine(), 'observation_judge', judge)
        payload = self.observe_payload('echo RUNNING')
        payload['target_config']['cwd'] = str(self.data / 'probe-cwd')
        Path(payload['target_config']['cwd']).mkdir()
        status, body = self.request('POST', BASE, payload)
        self.assertEqual(status, 201, body)
        detail = body['preflight']
        self.assertEqual((detail['outcome'], detail['state_key'], detail['warning']),
                         ('pending_unverified', 'running', '裁判通道离线'))
        meta = body['job']['watch_meta']
        self.assertEqual((meta['observe_baseline_state'], meta['observe_running_states'],
                          meta['observe_last_verdict']), ('running', [], 'unverified'))
        self.assertEqual(judge.call_args.kwargs['cwd'], payload['target_config']['cwd'])
        self.assertEqual(schedule_store.list_runs(), [])

    def test_run_now_runs_listing_and_cancel_owned_queue(self):
        job = self.create()
        job_path = f'{BASE}/{job["job_id"]}'
        before = self.board.event_seq
        status, data = self.request('POST', f'{job_path}/run-now', headers=self.tool)
        self.assertEqual(status, 202, data)
        self.assertEqual(data['job']['job_id'], job['job_id'])
        run = data['run']
        self.assertEqual((run['status'], run['trigger_source']), ('running', 'manual'))
        self.assertRegex(run['run_id'], r'^srun_[0-9a-f]{16}$')
        self.assertEqual(self.request('GET', f'{job_path}/runs?limit=1')[1]['runs'][0]['run_id'], run['run_id'])
        self.assertEqual(self.request('GET', f'{BASE}/runs?limit=200')[1]['runs'][0]['run_id'], run['run_id'])
        self.assertEqual(self.request('GET', f'{BASE}/{job["job_id"]}')[1]['runs'][0]['run_id'], run['run_id'])
        status, data = self.request('POST', f'{BASE}/runs/{run["run_id"]}/cancel', {}, headers=self.remote)
        self.assertEqual(status, 200, data)
        self.assertEqual(data['run']['run_id'], run['run_id'])
        self.assertEqual(self.await_run(job['job_id'], status='canceled')['run_id'], run['run_id'])
        self.assertGreaterEqual(self.board.event_seq, before + 2)

    def test_action_origin_checks_run_for_both_empty_and_json_bodies(self):
        job = self.create()
        run = schedule_store.create_manual_run(job['job_id'])
        actions = [f'{BASE}/{job["job_id"]}/{action}' for action in ('pause', 'resume', 'run-now', 'delete')]
        actions.append(f'{BASE}/runs/{run["run_id"]}/cancel')
        for path in actions:
            for body in (None, {}):
                with self.subTest(path=path, body=body):
                    self.assertEqual(self.request('POST', path, body, headers={**self.browser, 'Origin': 'http://invalid.test'})[0], 403)
        self.assertEqual(self.request('POST', actions[0], {'reason': 1})[0], 400)
        self.assertEqual(self.request('POST', actions[1], {'ignored': True})[0], 400)
        self.assertEqual(self.request('POST', actions[2], b'{')[0], 400)
        self.assertEqual(self.request('POST', actions[2], b'null')[0], 400)
        self.assertIsNotNone(schedule_store.get_job(job['job_id']))

    def test_missing_resources_malformed_ids_and_limits(self):
        for method, path, body in (
            ('GET', f'{BASE}/{MISSING_JOB}', None), ('GET', f'{BASE}/{MISSING_JOB}/runs', None),
            ('PUT', f'{BASE}/{MISSING_JOB}', {}), ('POST', f'{BASE}/{MISSING_JOB}/pause', None),
            ('POST', f'{BASE}/{MISSING_JOB}/resume', None), ('POST', f'{BASE}/{MISSING_JOB}/run-now', None),
            ('POST', f'{BASE}/runs/{MISSING_RUN}/cancel', None),
        ):
            with self.subTest(method=method, path=path):
                status, data = self.request(method, path, body)
                self.assertEqual(status, 404)
                self.assertTrue(data['error'])
        self.assertEqual(self.request('GET', f'{BASE}/sched_ABCDEF123456')[0], 404)
        self.assertEqual(self.request('POST', f'{BASE}/runs/srun_abc/cancel')[0], 404)
        for query in ('limit=0', 'limit=201', 'limit=oops', 'limit=1&limit=2'):
            with self.subTest(query=query):
                self.assertEqual(self.request('GET', f'{BASE}/runs?{query}')[0], 400)
        self.assertEqual(self.request('GET', f'{BASE}?status=unknown')[0], 400)

    def test_spawn_depth_inherited_from_actual_running_parents(self):
        job = self.create()
        parent_run = schedule_store.create_manual_run(job['job_id'])
        schedule_store.update_run(parent_run['run_id'], target_session_id=SID)
        cyclic = self.payload(created_by_session_id=SID, spawn_depth=0)
        status, error = self.request('POST', BASE, cyclic)
        self.assertEqual(status, 400)
        self.assertIn('一次性', error['error'])
        child = self.create(schedule_kind='once', delay_seconds=30, created_by_session_id=SID, spawn_depth=0)
        self.assertEqual(child['spawn_depth'], 1)

        child_run = schedule_store.create_manual_run(child['job_id'])
        schedule_store.update_run(child_run['run_id'], target_session_id=SID)
        grandchild = self.payload(schedule_kind='once', delay_seconds=30, created_by_session_id=SID)
        status, error = self.request('POST', BASE, grandchild)
        self.assertEqual(status, 400)
        self.assertIn('2 层', error['error'])
        schedule_store.finish_run(child_run['run_id'], status='succeeded')
        saved = self.create(schedule_kind='once', delay_seconds=30, created_by_session_id=SID)
        self.assertEqual(saved['spawn_depth'], 1)
        self.assertEqual(self.request('POST', BASE, dict(grandchild, spawn_depth=True))[0], 400)

    def test_watch_inherits_parent_lineage_and_resumes_only_before_deadline(self):
        parent = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=300,
                             spawn_depth=3, max_wakeups=2, ttl_seconds=120, chain_ttl_seconds=120)
        run = schedule_store.create_manual_run(parent['job_id'])
        schedule_store.consume_watch_wakeup(parent['job_id'], run_id=run['run_id'], trigger='relay')
        schedule_store.update_run(run['run_id'], target_session_id=SID, request_id='active-turn')
        queued = schedule_store.create_manual_run(self.create()['job_id'])
        schedule_store.update_run(queued['run_id'], target_session_id=SID)
        with self.board.lock:
            self.board.followups[SID] = {'client_request_id': 'active-turn'}
        job = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=300, root_run_id='ignored')
        self.assertEqual((job['spawn_depth'], job['root_run_id'], job['expires_at'], job['max_wakeups']),
                         (4, parent['root_run_id'], parent['expires_at'], 2))
        self.assertEqual(job['watch_meta']['parent_job_id'], parent['job_id'])
        self.assertEqual(job['watch_meta']['parent_run_id'], run['run_id'])
        url = f'{BASE}?job_kind=async_watch&root_run_id={parent["root_run_id"]}'
        code, data = self.request('GET', url, headers=self.remote)
        self.assertEqual(code, 200)
        self.assertEqual({item['job_id'] for item in data['jobs']}, {job['job_id'], parent['job_id']})
        endpoint = f'{BASE}/{job["job_id"]}/resume'
        schedule_store.pause_session_watches(SID, reason='用户追问')
        code, data = self.request('POST', endpoint, {})
        self.assertEqual(code, 200)
        self.assertIsNone(data['job']['watch_meta']['paused_by_user_at'])
        self.assertIsNone(data['job']['watch_meta']['paused_reason'])
        schedule_store.pause_session_watches(SID, reason='用户停止')
        with patch.object(schedule_store, '_now', return_value=job['expires_at']):
            self.assertEqual(self.request('POST', endpoint, {})[0], 409)
        self.assertEqual(schedule_store.get_job(job['job_id'])['status'], 'paused')

    def test_extend_endpoint_keeps_active_watch_and_rearms_parked_watch(self):
        job = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120)
        endpoint = f'{BASE}/{job["job_id"]}/extend'
        status, payload = self.request('POST', endpoint, headers=self.remote)
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload['extended'], {
            'job_id': job['job_id'], 'status': 'active', 'expires_at': job['expires_at'] + 14400,
            'chain_expires_at': job['created_at'] + 43200, 'max_wakeups': 14,
            'remaining_wakeups': 14, 'stalled_wakeups': 0,
        })
        self.assertEqual(payload['job']['next_run_at'], job['next_run_at'])

        expiring = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=60,
                               ttl_seconds=60, chain_ttl_seconds=60)
        expired_at = expiring['expires_at']
        parked = schedule_store.consume_watch_wakeup(expiring['job_id'], now=expired_at)
        self.assertEqual((parked['status'], parked['watch_meta']['paused_by']), ('paused', 'limit_expired'))
        now = expired_at + 20
        endpoint = f'{BASE}/{expiring["job_id"]}/extend'
        with patch.object(schedule_store, '_now', return_value=now):
            status, payload = self.request('POST', endpoint, {'extend_seconds': 600, 'extend_wakeups': 0},
                                           headers=self.browser)
        self.assertEqual(status, 200, payload)
        active = payload['job']
        self.assertTrue(active['enabled'])
        self.assertNotIn('paused_by', active['watch_meta'])
        self.assertIsNone(active['last_error'])
        self.assertEqual((active['status'], active['run_at'], active['next_run_at']), ('active', now + 600, now + 600))
        self.assertEqual(payload['extended']['remaining_wakeups'], 7)

    def test_list_and_detail_share_live_cross_stage_chain_fields_after_extension(self):
        first = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120,
                            watch_meta={'stage': '查询'})
        schedule_store.consume_watch_wakeup(first['job_id'], now=first['created_at'] + 1)
        second = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120,
                             root_run_id=first['root_run_id'], watch_meta={'stage': '回测'})
        with schedule_store._connection(write=True) as conn:
            conn.execute('UPDATE schedule_watch_chains SET stalled_wakeups = 2 WHERE root_run_id = ?',
                         (first['root_run_id'],))

        def check_reads(deadline, max_wakeups, stalled):
            status, payload = self.request('GET', f'{BASE}?job_kind=async_watch&root_run_id={first["root_run_id"]}')
            self.assertEqual(status, 200, payload)
            jobs = payload['jobs']
            self.assertEqual({job['job_id'] for job in jobs}, {first['job_id'], second['job_id']})
            for source in (first, second):
                status, payload = self.request('GET', f'{BASE}/{source["job_id"]}')
                self.assertEqual(status, 200, payload)
                jobs.append(payload['job'])
            for job in jobs:
                self.assertEqual((job['chain_expires_at'], job['chain_wakeups'], job['stalled_wakeups'],
                                  job['max_wakeups'], job['remaining_wakeups']),
                                 (deadline, 1, stalled, max_wakeups, max_wakeups - 1))
        check_reads(first['created_at'] + 28800, 8, 2)
        status, payload = self.request('POST', f'{BASE}/{second["job_id"]}/extend', {})
        self.assertEqual(status, 200, payload)
        check_reads(first['created_at'] + 43200, 14, 0)
        self.assertEqual(payload['job']['chain_expires_at'], first['created_at'] + 43200)

    def test_extend_endpoint_rejects_invalid_requests_without_changing_state(self):
        job = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120)
        endpoint = f'{BASE}/{job["job_id"]}/extend'
        before = schedule_store.get_job(job['job_id'])
        for payload in ({'extend_seconds': 299}, {'extend_seconds': 86401}, {'extend_wakeups': 21},
                        {'extend_wakeups': -1}, {'extend_wakeups': True}, {'extra': 1}, []):
            with self.subTest(payload=payload):
                self.assertEqual(self.request('POST', endpoint, payload)[0], 400)
        self.assertEqual(schedule_store.get_job(job['job_id']), before)
        schedule_store.consume_watch_wakeup(job['job_id'])
        self.assertEqual(self.request('POST', endpoint, {})[0], 409)
        ordinary = self.create()
        self.assertEqual(self.request('POST', f'{BASE}/{ordinary["job_id"]}/extend', {})[0], 400)
        self.assertEqual(self.request('POST', f'{BASE}/{MISSING_JOB}/extend', {})[0], 404)

    def test_stalled_registration_commits_pause_and_notifies_board_before_returning_conflict(self):
        watch = self.payload(job_kind='async_watch', schedule_kind='once', delay_seconds=120)
        job = self.create(job_kind='async_watch', schedule_kind='once', delay_seconds=120)
        watch['root_run_id'] = job['root_run_id']
        for _ in range(2):
            schedule_store.consume_watch_wakeup(job['job_id'])
            status, payload = self.request('POST', BASE, watch)
            self.assertEqual(status, 201, payload)
            job = payload['job']
        schedule_store.consume_watch_wakeup(job['job_id'])
        before = self.board.event_seq
        status, payload = self.request('POST', BASE, watch)
        self.assertEqual(status, 409, payload)
        self.assertIn('原地续等', payload['error'])
        self.assertGreater(self.board.event_seq, before)
        self.assertEqual(schedule_store.get_job(job['job_id'])['watch_meta']['paused_by'], 'limit_stalled')

    def test_watch_controller_metadata_rejects_external_values(self):
        watch = {'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 300}
        job = self.create(**watch)
        for key, value in (('team_controller_role_id', '3-1'), ('team_escalated_to_coordinator', True)):
            with self.subTest(key=key):
                meta = {'watch_meta': {key: value}}
                for method, path, body in (
                    ('POST', BASE, self.payload(**watch, **meta)),
                    ('PUT', f'{BASE}/{job["job_id"]}', meta),
                ):
                    status, response = self.request(method, path, body)
                    self.assertEqual(status, 400, response)
                    self.assertIn('watch_meta', response['error'])
        self.assertEqual(len(schedule_store.list_jobs()), 1)

    def test_dynamic_watch_controller_is_captured_on_create_and_deduped_rearm(self):
        teams.enable_team_session(SID, teams.tiered_dev_preset(), data_dir=self.data)
        teams.update_team_state(SID, data_dir=self.data, status='running', inflight_checkpoint={
            'dynamic_resume_role_id': '2-2',
        })
        watch = {'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 300,
                 'dedupe_key': 'controller-watch'}
        job = self.create(**watch)
        job_id = job['job_id']
        self.assertEqual(job['watch_meta']['team_controller_role_id'], '2-2')
        self.assertIs(job['watch_meta']['team_escalated_to_coordinator'], False)

        teams.update_team_state(SID, data_dir=self.data, active_role_id='1-2', inflight_checkpoint={
            'dynamic_coordinator_role_id': '3-1', 'dynamic_resume_role_id': '2-2',
            'escalated_to_coordinator': True,
        })
        rearmed = self.create(**watch)
        self.assertEqual(rearmed['job_id'], job_id)
        meta = rearmed['watch_meta']
        self.assertEqual(meta['team_controller_role_id'], '3-1')
        self.assertIs(meta['team_escalated_to_coordinator'], True)

        teams.update_team_state(SID, data_dir=self.data, status='idle', sticky_role_id='2-1')
        status, response = self.request('PUT', f'{BASE}/{job_id}', {'watch_meta': {'summary': '状态更新'}})
        self.assertEqual(status, 200, response)
        updated = response['job']['watch_meta']
        self.assertEqual(updated['team_controller_role_id'], '3-1')
        self.assertIs(updated['team_escalated_to_coordinator'], True)

        reused = schedule_store.create_job(self.payload(**watch))
        self.assertEqual(reused['job_id'], job_id)
        self.assertEqual(reused['watch_meta']['team_controller_role_id'], '3-1')
        self.assertIs(reused['watch_meta']['team_escalated_to_coordinator'], True)

        handoff_at = reused['watch_meta']['handoff_at']
        stamped = schedule_store.mark_watch_handoff(
            job_id, at=handoff_at + 1, update_handoff_at=False, team_controller_role_id='2-2',
        )
        self.assertEqual(stamped['watch_meta']['handoff_at'], handoff_at)
        woke = schedule_store.consume_watch_wakeup(job_id, now=handoff_at + 2)
        self.assertEqual(woke['watch_meta']['team_controller_role_id'], '2-2')
        self.assertIs(woke['watch_meta']['team_escalated_to_coordinator'], False)

        idle = self.create(**dict(watch, dedupe_key='idle-controller-watch'))
        self.assertEqual(idle['watch_meta']['team_controller_role_id'], '2-2')
        self.assertIs(idle['watch_meta']['team_escalated_to_coordinator'], False)

    def test_script_watch_uses_the_target_teams_enabled_controller(self):
        config = teams.tiered_dev_preset()
        teams.enable_team_session(SID, config, data_dir=self.data)
        teams.update_team_state(SID, data_dir=self.data, status='running', sticky_role_id='2-1',
                                inflight_checkpoint={'dynamic_coordinator_role_id': '1-2',
                                                     'escalated_to_coordinator': True})
        watch = self.create(job_kind='async_watch', target_kind='script_check',
                            script_content='print("检查")', target_config={
                                'script_type': 'py', 'condition': 'exit_zero', 'escalate_target': {
                                    'target_kind': 'session_followup',
                                    'target_config': {'session_id': SID, 'prompt': '读取结果'},
                                },
                            })
        self.assertEqual(watch['watch_meta']['team_controller_role_id'], '3-1')
        self.assertIs(watch['watch_meta']['team_escalated_to_coordinator'], True)

    def test_watch_omits_controller_for_single_model_and_pipeline_sessions(self):
        watch = {'job_kind': 'async_watch', 'schedule_kind': 'once', 'delay_seconds': 300}
        for mode in ('single_model', 'pipeline', 'disabled'):
            with self.subTest(mode=mode):
                if mode != 'single_model':
                    config = teams.tiered_dev_preset()
                    config['mode'] = 'pipeline' if mode == 'pipeline' else 'dynamic'
                    teams.enable_team_session(SID, config, data_dir=self.data)
                    if mode == 'disabled':
                        teams.update_team_state(SID, data_dir=self.data, enabled=False)
                job = self.create(**watch, dedupe_key=mode)
                self.assertNotIn('team_controller_role_id', job['watch_meta'])
                self.assertNotIn('team_escalated_to_coordinator', job['watch_meta'])

    def test_remote_watch_filters_match_local_validation_and_stay_owner_only(self):
        url = f'{BASE}?job_kind=async_watch&root_run_id=watch_sched_0123456789ab'
        self.assertTrue(check_request('GET', url, [], 0, {}).allowed)
        for mode in ('read', 'interact'):
            grant = SimpleNamespace(session_id=SID, mode=mode)
            self.assertFalse(check_share_request('GET', url, [], 0, grant).allowed)
        for query in ('job_kind=bogus', 'root_run_id=..', 'root_run_id=', 'job_kind=schedule&job_kind=async_watch'):
            with self.subTest(query=query):
                self.assertEqual(check_request('GET', f'{BASE}?{query}', [], 0, {}).status, 400)
                self.assertEqual(self.request('GET', f'{BASE}?{query}')[0], 400)

    def test_summary_schedule_counts_and_degraded_storage(self):
        job = self.create()
        paused = self.create()
        broken = self.create()
        schedule_store.pause_job(paused['job_id'])
        schedule_store.pause_job(broken['job_id'], is_error=True)
        schedule_store.create_manual_run(job['job_id'])
        status, data = self.request('GET', '/api/summary')
        self.assertEqual(status, 200)
        self.assertEqual(data['schedules'], {'active': 1, 'paused': 1, 'paused_error': 1, 'callback_pending': 0, 'running': 1, 'watching': 0})
        with patch.object(summary.schedule_store, 'summary_counts', side_effect=OSError):
            status, data = self.request('GET', '/api/summary')
            self.assertEqual(status, 200)
            self.assertEqual(data['schedules'], {'active': 0, 'paused': 0, 'paused_error': 0, 'callback_pending': 0, 'running': 0})
            self.assertIn('hosts', data)

    def test_scheduler_is_lazy_thread_safe_and_starts_and_stops(self):
        self.assertIsNone(self.board.scheduler)
        self.assertIsNone(self.board.schedule_engine)
        self.board.stop_scheduler()
        self.assertIsNone(self.board.scheduler)
        with ThreadPoolExecutor(max_workers=6) as pool:
            engines = list(pool.map(lambda _: self.board.scheduler_engine(), range(12)))
        engine = engines[0]
        self.assertTrue(all(item is engine for item in engines))
        self.assertIs(self.board.scheduler, engine)
        self.assertIs(self.board.schedule_engine, engine)
        self.assertIsNone(engine._thread)
        job = self.create(schedule_kind='once', delay_seconds=0)
        self.assertEqual(schedule_store.list_runs(job['job_id']), [])
        self.board.start_scheduler()
        self.board.start_scheduler()
        run = self.await_run(job['job_id'], status='running')
        self.assertEqual(run['trigger_source'], 'scheduled')
        self.assertTrue(engine._thread.is_alive())
        self.request('POST', f'{BASE}/runs/{run["run_id"]}/cancel')
        self.await_run(job['job_id'], status='canceled')
        self.board.stop_scheduler()
        self.assertFalse(engine._thread.is_alive())

    def test_team_workers_get_the_native_scheduling_rule(self):
        team = teams.tiered_dev_preset()
        teams.enable_team_session(SID, team, data_dir=self.data)
        for role_id in ('2-1', '3-1'):
            role = next(role for role in team['roles'] if role['id'] == role_id)
            prompt, _ = teams.build_worker_prompt_with_delta(
                SID, team, role, '设置巡检', is_coordinator=role_id == '3-1', data_dir=self.data,
            )
            self.assertRegex(prompt, r'tower-schedule[^\n]*回传 job_id')
            self.assertRegex(prompt, r'禁(?:手搓|自建) launchd/crontab')

    def test_session_watch_preflight_and_settlement_http_endpoint(self):
        missing_sid = 'cccccccc-dddd-4eee-8fff-000000000000'
        watch_payload = lambda target: {
            'name': '原生会话守望', 'job_kind': 'async_watch', 'target_kind': 'session_watch',
            'preflight': True,
            'target_config': {
                'watch_session_id': target, 'settle_seconds': 0,
                'escalate_target': {
                    'target_kind': 'session_followup',
                    'target_config': {'session_id': SID, 'prompt': '读取回执并继续'},
                },
            },
        }
        # Missing target session -> 422
        code, body = self.request('POST', BASE, watch_payload(missing_sid))
        self.assertEqual(code, 422)
        self.assertIn('不存在', body['error'])

        # Target session exists and is idle -> settlement endpoint reports settled, preflight returns 409
        with self.board.lock:
            self.board.sessions[CHILD_SID] = {
                'session_id': CHILD_SID, 'status': 'idle', 'provider': 'codex', 'updated_at': time.time() - 60,
            }
        code, settle = self.request('GET', f'/api/sessions/{CHILD_SID}/settlement')
        self.assertEqual(code, 200)
        self.assertTrue(settle['settlement']['settled'])
        self.assertEqual(settle['settlement']['state'], 'settled')

        code, body = self.request('POST', BASE, watch_payload(CHILD_SID))
        self.assertEqual(code, 409)
        self.assertEqual(body['preflight']['outcome'], 'triggered')

        # Target session running -> settlement reports not settled, preflight passes and creates watch (201)
        with self.board.lock:
            self.board.sessions[CHILD_SID]['status'] = 'running'
        code, settle = self.request('GET', f'/api/sessions/{CHILD_SID}/settlement')
        self.assertEqual(code, 200)
        self.assertFalse(settle['settlement']['settled'])
        self.assertEqual(settle['settlement']['state'], 'turn_running')

        code, created = self.request('POST', BASE, watch_payload(CHILD_SID))
        self.assertEqual(code, 201)
        self.assertEqual(created['job']['target_kind'], 'session_watch')
        self.assertEqual(created['preflight']['outcome'], 'pending')
        self.assertTrue(check_request('GET', f'/api/sessions/{CHILD_SID}/settlement', [], 0, {}).allowed)
        grant = SimpleNamespace(session_id=CHILD_SID, mode='read_only')
        self.assertFalse(check_share_request('GET', f'/api/sessions/{CHILD_SID}/settlement', [], 0, grant).allowed)


class ScheduleServeLifecycleTests(unittest.TestCase):
    def test_serve_stops_scheduler_before_dependencies_even_on_exit_error(self):
        from tatai.web import app

        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        fake_board = Mock()
        fake_board.__enter__ = Mock(return_value=fake_board)
        fake_board.__exit__ = Mock(return_value=False)
        served = Mock()
        for name in ('start_scheduler', 'serve_forever', 'stop_scheduler', 'stop_feishu', 'stop_relay'):
            served.attach_mock(getattr(fake_board, name), name)
        fake_board.serve_forever.side_effect = RuntimeError('测试退出')
        fake_threads = SimpleNamespace(Thread=Mock(), Timer=Mock(), Lock=threading.Lock, Event=threading.Event,
                                       current_thread=threading.current_thread, main_thread=threading.main_thread)
        with patch.object(paths, 'DATA_DIR', Path(temp.name)), patch.object(app, 'Board', return_value=fake_board), \
                patch.object(app, 'threading', fake_threads), patch.object(app, 'write_private_text'), \
                patch.object(app, 'LogMaintenance'), patch.object(app.signal, 'signal'), \
                patch.object(app.faulthandler, 'register'), patch.object(app.runtime_updater, 'board_runtime_updater'), \
                patch.object(app.runtime_updater, 'clear_pending_switch_if_active'), \
                patch('trae_native_transport.start_worker'):
            with self.assertRaisesRegex(RuntimeError, '测试退出'):
                app.serve()
        self.assertEqual([call[0] for call in served.mock_calls], [
            'start_scheduler', 'serve_forever', 'stop_scheduler', 'stop_feishu', 'stop_relay',
        ])




class PeriodicHostSettlementHTTPTests(unittest.TestCase):
    setUp = ScheduleHTTPTests.setUp
    use_patch = ScheduleHTTPTests.use_patch
    close_board = ScheduleHTTPTests.close_board
    request = ScheduleHTTPTests.request
    payload = ScheduleHTTPTests.payload
    create = ScheduleHTTPTests.create
    def _prepare_periodic_turn(self, *, unread=False):
        from tatai.core import turn_triggers
        self._periodic_counter = getattr(self, '_periodic_counter', 0) + 1
        request_id = f'schedule_periodic_test_{self._periodic_counter}'
        self.board.sessions[SID].update(status='completed', last_activity_at=100, updated_at=100,
                                        app_unread=unread)
        self.board.followups[SID] = dict(provider='codex', status='starting', client_request_id=request_id,
                                        submitted_at=time.time(), baseline_count=0, system_trigger_kind='async_watch')
        turn_triggers.record_turn_trigger(SID, request_id, dict(
            kind='async_watch', watch_trigger='periodic_check'))
        self.board.update_followup(SID, status='running', _cli_request_id=request_id)
        return request_id

    def test_direct_completion_preserves_activity_and_previous_unread_only_for_quiet(self):
        from tatai.core import schedule_engine
        from tatai.core import transcripts
        for quiet in (True, False):
            for unread in (True, False):
                with self.subTest(quiet=quiet, unread=unread):
                    request_id = self._prepare_periodic_turn(unread=unread)
                    text = '<tower-watch-still-waiting summary="审批中"/>' if quiet else '审批通过，已推进。'
                    with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                                      return_value=dict(is_periodic=True, quiet_noop=quiet, done=False)) as settle, \
                         patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(
                             messages=[dict(role='assistant', text=text, is_final=True)])):
                        self.board.update_followup(SID, status='completed', _cli_request_id=request_id)
                    settle.assert_called_once()
                    task = self.board.sessions[SID]
                    self.assertEqual(task['app_unread'], unread if quiet else True)
                    if quiet:
                        self.assertEqual(task['last_activity_at'], 100)
                    else:
                        self.assertGreater(task['last_activity_at'], 100)

    def test_late_transcript_settlement_restores_snapshot_and_is_idempotent(self):
        from tatai.core import schedule_engine, transcripts
        from tatai.web.handlers import worktree
        request_id = self._prepare_periodic_turn(unread=True)
        with patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(messages=[])):
            self.board.update_followup(SID, status='completed', _cli_request_id=request_id)
        self.assertGreater(self.board.sessions[SID]['last_activity_at'], 100)
        with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                          return_value=dict(is_periodic=True, quiet_noop=True)) as settle, \
             patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(
                 messages=[dict(role='assistant', text='<tower-watch-still-waiting/>', is_final=True)])):
            worktree.settle_background_periodic_watch(self.board, SID)
            worktree.settle_background_periodic_watch(self.board, SID)
        settle.assert_called_once()
        self.assertEqual(self.board.sessions[SID]['last_activity_at'], 100)
        self.assertTrue(self.board.sessions[SID]['app_unread'])

    def test_error_completion_is_visible_even_after_prior_quiet_receipt(self):
        from tatai.core import schedule_engine
        from tatai.web.handlers import worktree
        request_id = self._prepare_periodic_turn()
        with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                          side_effect=[dict(is_periodic=True, quiet_noop=True),
                                       dict(is_periodic=True, quiet_noop=False)]) as settle:
            worktree.settle_background_periodic_watch(self.board, SID, final_text='<tower-watch-still-waiting/>')
            worktree.settle_background_periodic_watch(self.board, SID, final_text='失败', has_error=True)
        self.assertEqual(settle.call_count, 2)
        self.assertFalse(self.board.sessions[SID]['_periodic_watch_verdict']['quiet_noop'])

    def test_codex_desktop_unread_does_not_repollute_quiet_check(self):
        from tatai.core import schedule_engine
        from tatai.hosts.codex import watch
        from tatai.web.handlers import worktree
        for quiet in (True, False):
            self._prepare_periodic_turn()
            with patch.object(schedule_engine, 'settle_periodic_watch_turn', create=True,
                              return_value=dict(is_periodic=True, quiet_noop=quiet)):
                worktree.settle_background_periodic_watch(self.board, SID, final_text='检查结果')
            task = self.board.sessions[SID]
            task.update(status='completed', app_unread=False, last_activity_at=100)
            with patch.object(watch, 'app_unread_ids', return_value={SID}):
                watch.sync_codex_app_unread(self.board, state={})
            self.assertEqual(task['app_unread'], not quiet)

    def test_repeated_error_and_human_settlement_does_not_bump_or_read_again(self):
        from tatai.core import transcripts, turn_triggers
        from tatai.web.handlers import worktree
        for flags in ({'has_error': True}, {'needs_human': True}):
            with self.subTest(flags=flags):
                self._prepare_periodic_turn()
                with patch.object(self.board, 'bump_event_seq') as bump, \
                     patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(messages=[
                         dict(role='assistant', phase='final_answer', text='<tower-watch-still-waiting/>')])) as read, \
                     patch.object(turn_triggers, 'load_session_triggers', wraps=turn_triggers.load_session_triggers) as lookup:
                    verdict = worktree.settle_background_periodic_watch(self.board, SID, **flags)
                    self.assertFalse(verdict['quiet_noop'])
                    calls = lookup.call_count
                    for _ in range(3):
                        self.assertEqual(worktree.settle_background_periodic_watch(self.board, SID, **flags), verdict)
                        summary._summary_counts(self.board)
                    self.assertEqual(lookup.call_count, calls)
                bump.assert_called_once()
                read.assert_called_once()

    def test_nonperiodic_request_negative_cache_and_summary_prefilter(self):
        from tatai.core import turn_triggers, transcripts
        from tatai.web.handlers import worktree
        self._prepare_periodic_turn()
        self.board.followups[SID].update(client_request_id='human-request', system_trigger_kind=None)
        with patch.object(turn_triggers, 'load_session_triggers', wraps=turn_triggers.load_session_triggers) as lookup, \
             patch.object(transcripts, 'read_raw_host_transcript') as read:
            for _ in range(3):
                self.assertEqual(worktree.settle_background_periodic_watch(self.board, SID), {})
            lookup.assert_called_once_with(SID, ['human-request'], data_dir=getattr(self.board, 'data_dir', None))
            read.assert_not_called()
        with patch.object(worktree, 'settle_background_periodic_watch') as settle:
            summary._summary_counts(self.board)
            settle.assert_not_called()

    def test_iso_final_answer_and_unsafe_host_events(self):
        from tatai.core import transcripts
        from tatai.web.handlers import worktree
        for event in (None, dict(role='tool', kind='ask_user_question'), dict(role='error', text='failed')):
            with self.subTest(event=event):
                self._prepare_periodic_turn()
                self.board.followups[SID].pop('baseline_count')
                ts = datetime.now(timezone.utc).isoformat()
                messages = [dict(role='assistant', timestamp=ts, phase='final_answer',
                                 text='<tower-watch-still-waiting summary="审批中"/>'),
                            dict(role='assistant', timestamp=ts, channel='final', text='晚到的非正式回复')]
                if event:
                    messages.append(dict(event, timestamp=ts))
                with patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(messages=messages)) as read, \
                     patch.object(self.board, 'bump_event_seq') as bump:
                    verdict = worktree.settle_background_periodic_watch(self.board, SID)
                    self.assertEqual(worktree.settle_background_periodic_watch(self.board, SID), verdict)
                    read.assert_called_once()
                    bump.assert_called_once()
                self.assertEqual(verdict['summary'], '审批中')
                self.assertEqual(verdict['quiet_noop'], event is None)
                self.assertEqual(verdict['settled_needs_human'], event is not None)

    def test_real_periodic_settlement_end_to_end(self):
        from tatai.core import transcripts, turn_triggers
        job = schedule_store.create_job(self.payload(job_kind='async_watch', interval_seconds=180,
            max_wakeups=24, watch_meta=dict(backoff_intervals=[180, 300, 600])))
        request_id = self._prepare_periodic_turn()
        turn_triggers.record_turn_trigger(SID, request_id, turn_triggers.build_async_watch_trigger(
            job, {}, prompt='检查审批', context={'watch_trigger': 'periodic_check'}))
        with patch.object(transcripts, 'read_raw_host_transcript', return_value=dict(messages=[
                dict(role='assistant', phase='final_answer', text='<tower-watch-still-waiting summary="审批中"/>')])):
            self.board.update_followup(SID, status='completed', _cli_request_id=request_id)
        self.assertFalse(self.board.sessions[SID]['app_unread'])
        self.assertEqual(self.board.sessions[SID]['last_activity_at'], 100)
        current = schedule_store.get_job(job['job_id'])
        self.assertEqual(current['watch_meta']['recent_checks'][-1]['summary'], '审批中')
        self.assertTrue(turn_triggers.load_session_triggers(SID, [request_id])[request_id]['quiet_noop'])

    def test_explicit_report_upgrades_cached_quiet_without_error(self):
        from tatai.web.handlers import worktree
        self._prepare_periodic_turn()
        quiet = worktree.settle_background_periodic_watch(self.board, SID,
            final_text='<tower-watch-still-waiting/>')
        self.assertTrue(quiet['quiet_noop'])
        report = worktree.settle_background_periodic_watch(self.board, SID, final_text='已推进下发')
        self.assertFalse(report['quiet_noop'])

    def test_run_now_returns_updated_periodic_public_job(self):
        job = self.create()
        periodic = dict(job, job_kind='async_watch', schedule_kind='interval', watch_meta=dict(
            check_count=3, last_check_at=100, last_check_excerpt='审批中', backoff_intervals=[180, 300, 600],
            recent_checks=[dict(at=100, summary='审批中', outcome='still_waiting', request_id='check')]))
        engine = SimpleNamespace(trigger_now=Mock(return_value=dict(run_id='srun_periodic')))
        with patch.object(self.board, 'scheduler_engine', return_value=engine), \
             patch.object(schedule_store, 'get_job', return_value=periodic):
            status, body = self.request('POST', f'{BASE}/{job["job_id"]}/run-now', {})
        self.assertEqual(status, 202, body)
        engine.trigger_now.assert_called_once_with(job['job_id'])
        self.assertEqual(body['job']['mode'], 'periodic')
        self.assertEqual(body['job']['check_count'], 3)
        self.assertEqual(body['job']['recent_checks'][0]['summary'], '审批中')

    def test_periodic_creation_contract_requires_core_periodic(self):
        status, body = self.request('POST', BASE, self.payload(
            job_kind='async_watch', interval_seconds=180, max_wakeups=24,
            watch_meta=dict(backoff_intervals=[180, 300, 600])))
        self.assertEqual(status, 201, body)
        self.assertEqual(body['job']['mode'], 'periodic')
        self.assertEqual(body['job']['backoff_intervals'], [180, 300, 600])


if __name__ == '__main__':
    unittest.main()
