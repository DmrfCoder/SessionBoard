"""Unified goal-card HTTP surface and guest isolation."""
import json
from types import SimpleNamespace
from unittest.mock import patch

from tests import test_session_slim_api as fixture
PLAIN_SID, UNKNOWN_SID = fixture.PLAIN_SID, fixture.UNKNOWN_SID
from tatai.core import goal_ledger, teams
from tatai.web import routes, auth
from tatai.web.handlers import goals, shares


class GoalLedgerAPITest(fixture.SessionSlimAPITest):
    # Reuse the isolated HTTP fixture, not the inherited suite.
    test_worktree_and_integrator_keep_list_state_without_duplicate_history = None
    test_default_list_is_slim_and_keeps_context_questions_and_live_state = None
    test_full_team_detail_for_unobserved_team_supports_gzip_and_etag = None
    test_team_detail_for_disabled_plain_ledger_only_and_unknown_sessions = None
    test_team_update_preserves_omitted_values_and_honors_explicit_changes = None
    test_paired_device_allowed_and_share_guests_use_existing_full_route = None

    def test_ledger_pool_reuse_and_recreated_database(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tatai.storage.conn_pool import _PooledConnectionProxy
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.addCleanup(goal_ledger.close_pool, root)
            goal_ledger.add_item(PLAIN_SID, 'north_star', 'original', data_dir=root)
            with patch.object(goal_ledger.sqlite3, 'connect', side_effect=AssertionError('cold connect')), \
                 patch.object(_PooledConnectionProxy, 'executescript', side_effect=AssertionError('schema rerun')):
                for _ in range(5):
                    self.assertEqual(goal_ledger.serialize_public_ledger(PLAIN_SID, data_dir=root)['items'][0]['text'], 'original')
                    self.assertTrue(goal_ledger.list_public_ledger_summaries([PLAIN_SID], data_dir=root))
            # Move the inode and its WAL files together, leaving the old pooled handle stale.
            db = root / 'goal-ledger.sqlite3'
            for suffix in ('', '-wal', '-shm'):
                path = Path(str(db) + suffix)
                if path.exists():
                    path.rename(Path(str(path) + '.old'))
            goal_ledger.add_item(PLAIN_SID, 'north_star', 'replacement', data_dir=root)
            self.assertEqual(goal_ledger.serialize_public_ledger(PLAIN_SID, data_dir=root)['items'][0]['text'], 'replacement')
            self.assertEqual((db.stat().st_mode & 0o777), 0o600)
        with TemporaryDirectory() as directory:
            root = Path(directory)
            self.addCleanup(goal_ledger.close_pool, root)
            self.assertEqual(goal_ledger.serialize_public_ledger(PLAIN_SID, data_dir=root)['items'], [])
            goal_ledger.close_pool(root)

    def request_goals(self, payload=None, sid=PLAIN_SID):
        status, _, raw = self.call('/api/sessions/' + sid + '/goals',
                                   method='POST' if payload is not None else 'GET', payload=payload)
        return status, json.loads(raw)

    def test_single_agent_all_actions(self):
        self.add_session(PLAIN_SID, cwd='/isolated/project')
        self.assertEqual(self.request_goals()[0], 200)
        keys = []
        for kind in ('north_star', 'constraint', 'subtask'):
            status, body = self.request_goals(dict(action='add', kind=kind, text=kind, requires_human=True))
            self.assertEqual(status, 200, body)
            self.assertIn('team', body)
            keys.append(body['goal_ledger']['items'][-1]['item_key'])
        key = keys[0]
        for action, extra in (('edit', {'text': '人工新要求'}), ('waive', {'reason': '用户豁免'}),
                              ('reopen', {}), ('delete', {})):
            status, body = self.request_goals(dict(action=action, item_key=key, **extra))
            self.assertEqual(status, 200, body)
        with patch.object(goal_ledger, 'schedule_distill', return_value=True) as schedule:
            self.assertEqual(self.request_goals({'action': 'retry_distill'})[0], 200)
            self.assertEqual(schedule.call_args.kwargs['cwd'], '/isolated/project')
            self.assertIsNone(schedule.call_args.kwargs['team_cfg'])
        status, body = self.request_goals({'action': 'archive_epoch'})
        self.assertEqual(status, 200)
        self.assertEqual(body['goal_ledger']['epoch'], 2)
        self.assertEqual(body['goal_ledger']['items'], [])
        self.assertFalse(teams.is_team_session(PLAIN_SID))

    def test_invalid_parameters_and_unknown_sessions(self):
        self.assertEqual(self.request_goals(sid=UNKNOWN_SID)[0], 404)
        self.assertEqual(self.request_goals({'action': 'add', 'text': '不存在'}, sid=UNKNOWN_SID)[0], 404)
        self.add_session(PLAIN_SID)
        for payload in ({'action': 'unknown'}, {'action': 'add'}, {'action': 'add', 'text': 1},
                        {'action': 'add', 'text': '目标', 'kind': 'bad'},
                        {'action': 'add', 'text': '目标', 'requires_human': 1},
                        {'action': 'edit', 'text': '目标'}, {'action': 'waive'},
                        {'action': 'waive', 'item_key': 'x', 'reason': 1}):
            with self.subTest(payload=payload):
                self.assertEqual(self.request_goals(payload)[0], 400)
        for action in ('edit', 'waive', 'reopen', 'delete'):
            self.assertEqual(self.request_goals(dict(action=action, item_key='missing', text='文本'))[0], 404)
        status, _, _ = self.call('/api/sessions/' + PLAIN_SID + '/goals', method='POST',
                                 payload={'action': 'add', 'text': '目标'}, headers={'Origin': 'https://evil.invalid'})
        self.assertEqual(status, 403)

    def test_ledger_only_session_and_list_mounts(self):
        goal_ledger.add_item(UNKNOWN_SID, 'north_star', '账本历史')
        self.assertEqual(self.request_goals(sid=UNKNOWN_SID)[0], 200)
        self.add_session(PLAIN_SID)
        goal_ledger.add_item(PLAIN_SID, 'north_star', '统一目标')
        for query, slim in (('?slim=1', True), ('?detail=full', False)):
            rows, _ = self.list_rows(query)
            value = rows[PLAIN_SID]['goal_ledger']
            self.assertEqual(value['counts']['north_star_open'], 1)
            self.assertEqual(value.get('slim', False), slim)
        self.request_goals({'action': 'add', 'kind': 'constraint', 'text': '新红线'})
        rows, _ = self.list_rows('?slim=1')
        self.assertEqual(rows[PLAIN_SID]['goal_ledger']['counts']['constraints_active'], 1)

    def test_messages_mount(self):
        self.add_session(PLAIN_SID)
        goal_ledger.add_item(PLAIN_SID, 'north_star', '消息目标卡')
        with patch.object(routes, 'read_transcript', return_value={'messages': [], 'total': 0}):
            status, _, raw = self.call('/api/sessions/' + PLAIN_SID + '/messages')
        self.assertEqual(status, 200, raw)
        self.assertIn('messages', json.loads(raw))
        self.assertEqual(json.loads(raw)['goal_ledger']['items'][0]['text'], '消息目标卡')

    def test_legacy_alias(self):
        self.add_session(PLAIN_SID)
        self.add_team(PLAIN_SID)
        status, _, raw = self.call('/api/sessions/' + PLAIN_SID + '/team', method='POST',
                                   payload={'action': 'acceptance_add', 'text': '兼容旧入口'})
        self.assertEqual(status, 200, raw)
        body = json.loads(raw)
        self.assertTrue(any(i['text'] == '兼容旧入口' for i in body['goal_ledger']['items']))
        key = next(i['item_key'] for i in body['goal_ledger']['items'] if i['text'] == '兼容旧入口')
        for action in ('acceptance_waive', 'acceptance_reopen', 'acceptance_delete'):
            status, _, raw = self.call('/api/sessions/' + PLAIN_SID + '/team', method='POST',
                                       payload={'action': action, 'item_key': key})
            self.assertEqual(status, 200, raw)
            self.assertIn('goal_ledger', json.loads(raw))

    def test_guest_view_and_write_denial(self):
        self.add_session(PLAIN_SID)
        goal_ledger.add_item(PLAIN_SID, 'north_star', '访客只读目标')
        principal = SimpleNamespace(kind='share_guest', share_session_id=PLAIN_SID,
                                    share_id='share', share_guest_name='访客')
        record = SimpleNamespace(share_id_str='share', mode='view', tool_policy='readonly',
                                 label='', expires_at=None)
        handler = SimpleNamespace(server=self.board, current_principal=lambda: principal,
                                  _share_link_context=lambda: (None, None, None, None, '主人'))
        result = []
        handler.send_json = lambda status, body: result.append((status, body))
        with patch.object(self.board, 'share_store', return_value=SimpleNamespace(get_active_by_id_str=lambda _: record)):
            shares.ShareHandlers.handle_guest_share_session(handler)
        self.assertEqual(result[-1][0], 200)
        self.assertEqual(result[-1][1]['goal_ledger']['items'][0]['text'], '访客只读目标')
        self.assertNotIn('raw_index_path', result[-1][1]['goal_ledger'])
        goals.post_session_goals(handler, '', routes.GOALS_SESSION_PATH_RE.fullmatch('/api/sessions/' + PLAIN_SID + '/goals'))
        self.assertEqual(result[-1][0], 403)
        guest = auth.Principal(kind='share_guest', authenticated=True, is_local=False, via='share',
                               share_session_id=PLAIN_SID, share_mode='chat')
        self.assertIsNotNone(auth.authorize_request('POST', '/api/sessions/' + PLAIN_SID + '/goals', guest, False))
