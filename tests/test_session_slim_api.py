"""Validate the slim list and full team detail over the standalone board HTTP surface."""
from contextlib import closing
import gzip
import http.client
import json
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import session_hosts
from tatai import paths
from tatai.core import board, goal_ledger, teams
from tatai.remote import routes as remote_routes
from tatai.remote.share_store import ShareScope
from tatai.web import auth, routes
from tatai.web.handler import Handler


ROOT_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a1'
COORD_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a2'
WORKER_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a3'
HISTORY_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a4'
LEDGER_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a5'
PLAIN_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a6'
UNKNOWN_SID = '01a13323-1f19-7ec2-af68-1fe2ce0cd6a7'


class SessionSlimAPITest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        folder = Path(temp.name)
        for stub in (
            patch.object(paths, 'DATA_DIR', folder),
            patch.object(session_hosts, 'observed_sessions', return_value=[]),
            patch.object(session_hosts, 'status', return_value={}),
            patch.object(board, 'observation_boundary', return_value=1),
            patch.object(routes, '_installed_hosts_map', return_value={}),
            patch.object(routes, 'relay_connected', return_value=False),
        ):
            stub.start()
            self.addCleanup(stub.stop)
        self.board = board.Board(('127.0.0.1', 0), Handler)
        self.port = self.board.server_address[1]
        self.cookie = self.board.auth.session_cookie_header().split(';', 1)[0]
        self.server_thread = threading.Thread(target=self.board.serve_forever, daemon=True)
        self.server_thread.start()
        self.addCleanup(self.stop_board)

    def stop_board(self):
        self.board.shutdown()
        self.board.server_close()
        self.server_thread.join(timeout=2)

    def call(self, path, *, method='GET', payload=None, headers=None):
        request_headers = {
            'Origin': f'http://127.0.0.1:{self.port}',
            'Cookie': self.cookie,
            **(headers or {}),
        }
        body = json.dumps(payload).encode() if payload is not None else None
        if body is not None:
            request_headers['Content-Type'] = 'application/json'
        with closing(http.client.HTTPConnection('127.0.0.1', self.port, timeout=3)) as conn:
            conn.request(method, path, body=body, headers=request_headers)
            response = conn.getresponse()
            return response.status, dict(response.getheaders()), response.read()

    def add_session(self, sid, **fields):
        with self.board.lock:
            self.board.sessions[sid] = {
                'session_id': sid, 'provider': 'codex', 'status': 'completed',
                'title': '编队瘦身测试', 'created_by_board': True, 'updated_at': 1,
                **fields,
            }

    def add_team(self, sid):
        cfg = {
            'id': 'slim-fixture', 'name': '编队瘦身测试', 'coordinator_role': 'lead',
            'final_gate': {'enabled': True, 'model': 'gate-model', 'max_rejections': 3},
            'research_route': {'mode': 'custom', 'host': 'claude', 'model': 'research-model'},
            'roles': [
                {'id': 'coordinator', 'mention': 'lead', 'prompt': '协调提示词' * 1000},
                {'id': 'writer', 'host': 'claude', 'prompt': '执行提示词' * 1000},
            ],
        }
        result = teams.enable_team_session(sid, cfg)
        teams.upsert_acceptance_items(sid, [{'text': '验收条件' * 80}], source='user')
        return result

    def list_rows(self, query=''):
        status, _, raw = self.call('/api/sessions' + query)
        self.assertEqual(status, 200, raw)
        return {row['session_id']: row for row in json.loads(raw)['sessions']}, len(raw)

    def test_worktree_and_integrator_keep_list_state_without_duplicate_history(self):
        store = self.board.worktree_store
        repo = Path(self.board.worktree_store.data_dir).resolve() / 'repo'
        self.add_session(PLAIN_SID, cwd=str(repo / 'isolated'))
        handoff = {
            'state': 'settled', 'integrator_session_id': ROOT_SID, 'batch_id': 'batch-19', 'batch_seq': 19,
            'merged_commit': 'commit', 'target_branch': 'main', 'final_answer_summary': '发布说明' * 2000,
            'final_answer_excerpt': '发布摘要', 'error_detail_excerpt': '排查摘要',
        }
        meta = {
            'merged_at': 2, 'merged_head': 'head', 'merged_target': 'main', 'merged_commit': 'commit',
            'default_target_branch': 'main', 'title': '独立任务', 'bound_session_id': PLAIN_SID,
            'auto_merge': {'state': 'merged', 'deploy_handoff': handoff}, 'deploy_handoff': handoff,
            'deploy_session_ids': [{'session_id': WORKER_SID, 'message': '发布历史' * 1500}],
            'deferred_deploy': {'requested': False}, 'gc': {'reason': 'idle'},
        }
        record = store.create_worktree(
            PLAIN_SID, repo_root=str(repo), worktree_path=str(repo / 'isolated'), branch_name='isolated',
            base_ref='main', base_commit='base', host='codex', managed_by_tower=True, status='merged', meta=meta,
        )
        events = [{'at': i + 1, 'kind': 'merge', 'target_branch': 'main', 'message': '历史事件' * 1000}
                  for i in range(20)]
        batches = [{
            'batch_id': f'batch-{i}', 'batch_seq': i, 'batch_size': 0, 'state': 'settled', 'target_branch': 'main',
            'target_commit': 'commit', 'run_session_id': None, 'launch_id': None, 'job_ids': [],
            'source_sessions': [], 'queued_at': i + 21, 'started_at': None, 'completed_at': i + 22,
            'message': '历史批次' * 1000, 'post_deploy_commit': None,
        } for i in range(20)]
        store.upsert_repo_integrator(str(repo), ROOT_SID, title='集成与发布', host='codex', status='idle',
                                     meta={'batches': batches, 'events': events})

        slim, slim_size = self.list_rows()
        full, full_size = self.list_rows('?detail=full')
        self.assertLess(slim_size, full_size // 10)
        slim_worktree, full_worktree = slim[PLAIN_SID]['worktree'], full[PLAIN_SID]['worktree']
        self.assertEqual(full_worktree['meta'], record['meta'])
        self.assertEqual(slim_worktree['meta'], {key: full_worktree['meta'][key] for key in (
            'merged_at', 'merged_head', 'merged_target', 'merged_commit', 'default_target_branch', 'title',
            'bound_session_id',
        )} | {'deploy_session_ids': [{'session_id': WORKER_SID}]})
        self.assertEqual(slim_worktree['auto_merge'], {'state': 'merged'})
        self.assertEqual(full_worktree['auto_merge']['deploy_handoff'], handoff)
        self.assertEqual(slim_worktree['deploy_handoff'], {
            key: value for key, value in handoff.items() if key != 'final_answer_summary'
        })
        for key in full_worktree.keys() - {'meta', 'auto_merge', 'deploy_handoff'}:
            self.assertEqual(slim_worktree[key], full_worktree[key], key)

        slim_integrator, full_integrator = slim[ROOT_SID]['integrator'], full[ROOT_SID]['integrator']
        self.assertEqual(full_integrator['events'], events)
        self.assertEqual(len(full_integrator['batches']), len(batches))
        expected = {key: value for key, value in full_integrator.items() if key not in {'batches', 'events'}}
        self.assertEqual(slim_integrator, dict(expected, slim=True, batch_count=len(batches), event_count=len(events)))
        self.assertEqual(slim[ROOT_SID]['content_stamp'], full[ROOT_SID]['content_stamp'])
        self.assertEqual(routes.serialize_session_by_id(self.board, ROOT_SID)['integrator'], full_integrator)
        self.assertEqual(routes.serialize_session_by_id(self.board, PLAIN_SID)['worktree'], full_worktree)
        messages_status, _, messages = self.call(f'/api/sessions/{ROOT_SID}/messages')
        self.assertEqual(messages_status, 200, messages)
        self.assertEqual(json.loads(messages)['stamp'], slim[ROOT_SID]['content_stamp'])

    def test_default_list_is_slim_and_keeps_context_questions_and_live_state(self):
        self.add_team(ROOT_SID)
        self.add_team(HISTORY_SID)
        self.assertTrue(teams.disable_team_session(HISTORY_SID))
        teams.append_ledger_entry(LEDGER_SID, 'system', '旧编队台账')
        self.add_session(HISTORY_SID)
        self.add_session(LEDGER_SID)
        self.add_session(ROOT_SID, status='running')
        metrics = {
            'context_tokens': 4096, 'context_limit': 120000,
            'compaction_count': 2, 'last_compaction_at': 123,
        }
        self.add_session(COORD_SID, **metrics)
        self.add_session(WORKER_SID, provider='claude', status='running')
        teams.bind_worker_session(ROOT_SID, 'coordinator', COORD_SID, 'codex', COORD_SID)
        teams.bind_worker_session(ROOT_SID, 'writer', WORKER_SID, 'claude', WORKER_SID)
        gate_state = {
            'status': 'checking', 'round': 3, 'max_rejections': 3,
            'accepted_at': 17, 'stagnation_stop_loss': True,
        }
        teams.update_team_state(
            ROOT_SID, status='running', phase_label='核对中', active_role_id='writer',
            active_worker_sid=WORKER_SID, active_roles=[{'role_id': 'writer', 'worker_sid': WORKER_SID}],
            final_gate_state=dict(gate_state, summary='验证说明' * 1000, hard_issues=[{'reason': '待处理'}]),
            revision_count=2, hop_count=4, budget_hop_count=3,
        )
        ticket = routes.claude_waits(self.board).open(WORKER_SID, 'question', 60, {
            'questions': [{'id': 'q1', 'question': '继续验证么？', 'options': [{'label': '继续'}]}],
        })

        with patch.object(goal_ledger, 'list_public_ledger_summaries',
                          wraps=goal_ledger.list_public_ledger_summaries) as summaries, \
             patch.object(goal_ledger, 'serialize_public_ledger',
                          wraps=goal_ledger.serialize_public_ledger) as serialize:
            slim, slim_size = self.list_rows()
            self.assertEqual(summaries.call_count, 1)
            self.assertIn(ROOT_SID, summaries.call_args.args[0])
            explicit_slim, _ = self.list_rows('?detail=slim')
            serialize.assert_not_called()
            full, full_size = self.list_rows('?detail=full')
            self.assertIn(ROOT_SID, [call.args[0] for call in serialize.call_args_list])

        self.assertIs(slim[ROOT_SID]['goal_ledger']['slim'], True)
        self.assertNotIn('items', slim[ROOT_SID]['goal_ledger'])
        self.assertEqual(slim[ROOT_SID]['goal_ledger']['counts']['north_star_open'], 1)
        self.assertEqual(full[ROOT_SID]['goal_ledger']['items'][0]['text'], '验收条件' * 80)
        self.assertNotIn('goal_ledger', slim[LEDGER_SID])

        slim_team = slim[ROOT_SID]['team']
        full_team = full[ROOT_SID]['team']
        self.assertEqual(slim, explicit_slim)
        self.assertLess(slim_size, full_size // 3)
        self.assertIs(slim_team['slim'], True)
        self.assertEqual(slim_team['role_count'], len(slim_team['roles']))
        self.assertEqual(len(slim_team['roles']), len(full_team['roles']))
        role_keys = {'id', 'mention', 'name', 'color', 'host', 'model', 'level', 'enabled', 'optional'}
        for light, role in zip(slim_team['roles'], full_team['roles']):
            self.assertEqual(light, {key: role[key] for key in role_keys})
        self.assertEqual(full_team['roles'][0]['bound_worker_sid'], COORD_SID)
        self.assertTrue(full_team['roles'][0]['prompt'])
        self.assertTrue(full_team['acceptance_items'])
        self.assertNotIn('slim', full_team)
        self.assertEqual(slim_team['final_gate_state'], gate_state)
        self.assertIn('summary', full_team['final_gate_state'])
        for key in ('final_gate', 'research_route', 'acceptance_items', 'goal_ledger'):
            self.assertNotIn(key, slim_team)
            self.assertIn(key, full_team)
        for key in full_team.keys() - {'roles', 'final_gate_state', 'final_gate', 'research_route', 'acceptance_items', 'goal_ledger'}:
            self.assertEqual(slim_team[key], full_team[key], key)
        self.assertEqual({key: slim[ROOT_SID][key] for key in metrics}, metrics)
        self.assertEqual(slim[ROOT_SID]['context_source_role'], 'coordinator')
        self.assertEqual(slim[ROOT_SID]['awaiting_ticket'], ticket['id'])
        self.assertTrue(slim[ROOT_SID]['pending_questions'])
        self.assertEqual({k: v for k, v in slim[ROOT_SID].items() if k not in {'team', 'goal_ledger'}},
                         {k: v for k, v in full[ROOT_SID].items() if k not in {'team', 'goal_ledger'}})
        self.assertIs(slim[HISTORY_SID]['has_team_resume_config'], True)
        self.assertNotIn('team_resume_config', slim[HISTORY_SID])
        self.assertIs(full[HISTORY_SID]['has_team_resume_config'], True)
        self.assertEqual(full[HISTORY_SID]['team_resume_config'], teams.get_team_session(HISTORY_SID)['config'])
        for rows in (slim, full):
            self.assertNotIn('has_team_resume_config', rows[LEDGER_SID])
            self.assertNotIn('team_resume_config', rows[LEDGER_SID])

    def test_full_team_detail_for_unobserved_team_supports_gzip_and_etag(self):
        self.add_team(ROOT_SID)
        path = f'/api/sessions/{ROOT_SID}/team'
        status, headers, body = self.call(path)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {
            'ok': True, 'session_id': ROOT_SID, 'team': teams.public_session_info(ROOT_SID),
            'team_resume_config': None, 'has_team_resume_config': False,
        })
        etag = headers['ETag']
        status, headers, compressed = self.call(path, headers={'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers['ETag'], headers['Content-Encoding']), (200, etag, 'gzip'))
        self.assertEqual(gzip.decompress(compressed), body)
        status, headers, body = self.call(path, headers={'If-None-Match': etag, 'Accept-Encoding': 'gzip'})
        self.assertEqual((status, headers['ETag'], body), (304, etag, b''))

    def test_team_detail_for_disabled_plain_ledger_only_and_unknown_sessions(self):
        self.add_team(HISTORY_SID)
        self.assertTrue(teams.disable_team_session(HISTORY_SID))
        teams.append_ledger_entry(LEDGER_SID, 'system', '旧编队台账')
        self.add_session(PLAIN_SID)
        previous = teams.get_team_session(HISTORY_SID)['config']
        for sid, resume in ((HISTORY_SID, previous), (PLAIN_SID, None), (LEDGER_SID, None)):
            with self.subTest(sid=sid):
                status, _, body = self.call(f'/api/sessions/{sid}/team')
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body), {
                    'ok': True, 'session_id': sid, 'team': None,
                    'team_resume_config': resume, 'has_team_resume_config': bool(resume),
                })
        self.assertEqual(self.call(f'/api/sessions/{UNKNOWN_SID}/team')[0], 404)

    def test_team_update_preserves_omitted_values_and_honors_explicit_changes(self):
        self.add_session(ROOT_SID)
        self.add_team(ROOT_SID)
        original = teams.get_team_session(ROOT_SID)['config']
        submitted = dict(original, roles=[dict(role) for role in reversed(original['roles'])])
        submitted['roles'][0].pop('prompt')
        submitted['roles'][1]['prompt'] = ''
        submitted['roles'].append({'id': 'new-role'})
        submitted.pop('final_gate')
        submitted.pop('research_route')
        path = f'/api/sessions/{ROOT_SID}/team'

        status, _, body = self.call(path, method='POST', payload={'action': 'update', 'team': submitted})
        self.assertEqual(status, 200, body)
        saved = teams.get_team_session(ROOT_SID)['config']
        self.assertEqual(saved['roles'][0]['prompt'], original['roles'][1]['prompt'])
        self.assertEqual([role['prompt'] for role in saved['roles'][1:]], ['', ''])
        self.assertEqual(saved['final_gate'], original['final_gate'])
        self.assertEqual(saved['research_route'], original['research_route'])

        submitted.update(final_gate={}, research_route={})
        status, _, body = self.call(path, method='POST', payload={'action': 'update', 'team': submitted})
        self.assertEqual(status, 200, body)
        saved = teams.get_team_session(ROOT_SID)['config']
        self.assertEqual(saved['final_gate'], teams.normalize_final_gate({}))
        self.assertEqual(saved['research_route'], teams.normalize_research_route({}))

    def test_paired_device_allowed_and_share_guests_use_existing_full_route(self):
        self.add_session(ROOT_SID)
        self.add_team(ROOT_SID)
        path = f'/api/sessions/{ROOT_SID}/team'
        for target in ('/api/sessions', '/api/sessions?detail=slim', '/api/sessions?detail=full', path):
            self.assertTrue(remote_routes.check_request('GET', target, [], 0, {}).allowed, target)
        self.assertEqual(remote_routes.check_request('GET', '/api/sessions?detail=invalid', [], 0, {}).status, 400)
        paired = {
            auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
            auth.HEADER_REMOTE_PRINCIPAL: auth.REMOTE_PRINCIPAL_VALUE,
            auth.HEADER_REMOTE_DEVICE_ID: 'A' * 43,
        }
        self.assertEqual(self.call(path, headers=paired)[0], 200)

        for mode in ('view', 'chat'):
            with self.subTest(mode=mode):
                share = self.board.share_store().create(ROOT_SID, mode=mode)
                scope = ShareScope(share.share_id, ROOT_SID, mode, share.tool_policy, '访客')
                guest = {
                    auth.HEADER_CONNECTOR_TOKEN: self.board.connector_token,
                    auth.HEADER_REMOTE_PRINCIPAL: auth.SHARE_GUEST_PRINCIPAL_VALUE,
                    auth.HEADER_SHARE_ID: share.share_id_str,
                }
                for target in (path, f'/api/sessions/{UNKNOWN_SID}/team', '/api/sessions?detail=full'):
                    self.assertEqual(remote_routes.check_share_request('GET', target, [], 0, scope).status, 403)
                    self.assertEqual(self.call(target, headers=guest)[0], 403)
                self.assertEqual(remote_routes.check_share_request('POST', path, [], 0, scope).status, 403)
                status, _, body = self.call('/api/share/session', headers=guest)
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)['session']['team'], teams.public_session_info(ROOT_SID))
