"""Isolated dispatch storage, inheritance and public HTTP contract regression tests."""
import copy
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from tatai import paths
from tatai.core import dispatch_provenance as provenance, teams
from tatai.core import events
from tatai.web import routes
from tatai.web.handlers import codex as codex_handler, sessions
from tests import test_board_http as board_http

ROOT = '11111111-1111-4111-8111-111111111111'
WORKER = '22222222-2222-4222-8222-222222222222'
CHILD = '33333333-3333-4333-8333-333333333333'
TARGET = '44444444-4444-4444-8444-444444444444'


class DispatchProvenanceTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(paths, 'DATA_DIR', self.data))
        self.addCleanup(teams._invalidate_cache)
        self.board = SimpleNamespace(lock=threading.RLock(), sessions={}, followups={},
                                     custom_titles={}, archived_sessions={}, bump_event_seq=Mock())
        self.handler = SimpleNamespace(server=self.board, headers={},
                                       current_principal=lambda: SimpleNamespace(kind='local_tool'))
        self.cfg = teams.load_default_team_catalog()['presets'][2]

    def resolve(self, **payload):
        return provenance.resolve_thread_dispatch(self.handler, payload)

    def enable(self):
        self.board.sessions[ROOT] = {'session_id': ROOT, 'title': '原主会话', 'provider': 'codex'}
        teams.enable_team_session(ROOT, self.cfg)
        teams.bind_worker_session(ROOT, '1-2#research#codex:aiden_gw:', WORKER, 'codex')

    def test_team_root_worker_history_and_cli_child_inherit_full_config(self):
        self.enable()
        info = teams.get_team_session(ROOT)
        for sid in (ROOT, WORKER, CHILD):
            with self.subTest(sid=sid), patch.object(provenance.cli_continuations, 'root_for_child',
                    side_effect=lambda value: WORKER if value == CHILD else None):
                payload = self.resolve(source_session_id=sid)
                source = payload['_resolved_dispatch_source']
                self.assertEqual(source['source_session_id'], ROOT)
                self.assertEqual(source['source_worker_session_id'], sid if sid != ROOT else None)
                self.assertEqual(source['channel_resolution'], 'inherited_team')
                self.assertEqual(payload['host'], 'team')
                self.assertEqual(payload['team'], info['config'])
                self.assertEqual(payload['team']['channel_policy'], self.cfg['channel_policy'])
                if sid != ROOT:
                    self.assertEqual(source['source_role_id'], '1-2')
                payload['team']['roles'][0]['model'] = 'modified'
                self.assertEqual(teams.get_team_session(ROOT)['config'], info['config'])
        # Retiring the live binding retains its origin in the durable history.
        with closing(teams._open_db(write=True)) as db, db:
            db.execute('DELETE FROM team_workers WHERE worker_session_id=?', (WORKER,))
        self.assertEqual(teams.resolve_worker_session_origin(WORKER)['root_session_id'], ROOT)
        self.assertEqual(self.resolve(source_session_id=WORKER)['_resolved_dispatch_source']['source_role_id'], '1-2')

    def test_native_uuid_canonical_mapping_to_team_worker_and_root(self):
        import session_hosts
        self.enable()
        for provider in ('antigravity', 'claude'):
            with self.subTest(provider=provider):
                canonical = session_hosts.canonical(provider, CHILD)
                teams.bind_worker_session(ROOT, '2-1', canonical, provider, CHILD)
                source = self.resolve(source_session_id=CHILD)['_resolved_dispatch_source']
                self.assertEqual(source['source_session_id'], ROOT)
                self.assertEqual(source['source_worker_session_id'], CHILD)
                self.assertEqual(source['source_role_id'], '2-1')
                with closing(teams._open_db(write=True)) as conn, conn:
                    conn.execute('DELETE FROM team_workers WHERE worker_session_id=?', (canonical,))
                    conn.execute('DELETE FROM team_worker_history WHERE worker_session_id=?', (canonical,))
        # A direct native_session_id match is also a deterministic source.
        self.board.sessions[TARGET] = dict(native_session_id=CHILD, provider='claude', model='opus')
        payload = self.resolve(source_session_id=CHILD)
        self.assertEqual(payload['host'], 'claude')
        self.assertEqual(payload['_resolved_dispatch_source']['source_session_id'], TARGET)

    def test_unknown_uuid_never_guesses_from_workspace_or_time(self):
        self.enable()
        self.board.sessions[ROOT].update(cwd='/same/path', created_at=1)
        source = self.resolve(source_session_id=TARGET)['_resolved_dispatch_source']
        self.assertEqual(source['source_session_id'], TARGET)
        self.assertEqual(source['kind'], 'api')

    def test_clear_data_and_guest_share_contracts_include_dispatch_sources(self):
        from tatai.web.handlers import admin, shares
        self.assertIn('session-dispatch-sources.json', admin._CLEARABLE_LEGACY_FILES)
        self.assertIn('dispatch_source', shares._STRIPPED_GUEST_FIELDS)
        import inspect
        self.assertIn("'session_dispatch_sources'", inspect.getsource(admin.AdminHandlers))

    def test_role_alias_headers_and_payload_precedence(self):
        self.enable()
        self.handler.headers = {'X-Tower-Source-Session': WORKER,
                                'X-Tower-Source-Role': '1-2', 'X-Tower-Caller': 'header'}
        payload = self.resolve(dispatched_from_session_id=ROOT, dispatched_by_role='@2-1',
                               dispatched_by='  test\x00\ncaller' + 'x' * 80)
        source = payload['_resolved_dispatch_source']
        self.assertEqual(source['source_session_id'], ROOT)
        self.assertEqual(source['source_role_id'], '2-1')
        self.assertEqual(len(source['caller']), 60)
        self.assertNotIn('\x00', source['caller'])
        self.assertEqual(self.resolve()['_resolved_dispatch_source']['source_role_id'], '1-2')
        with self.assertRaisesRegex(ValueError, 'source_role_id'):
            self.resolve(source_role_id='missing')

    def test_single_agent_inherits_latest_channel_without_overriding_explicit_model(self):
        for provider in ('codex', 'claude', 'antigravity'):
            with self.subTest(provider=provider):
                self.board.sessions[ROOT] = dict(provider=provider, model='old-model', effort='medium',
                                                model_provider='aiden_gw', codex_profile='ark', endpoint='antigravity_app')
                self.board.followups[ROOT] = {'model': 'aiden_gw/gpt-6.1-sol', 'effort': 'high'}
                result = self.resolve(source_session_id=ROOT)
                self.assertEqual(result['host'], provider)
                self.assertEqual(result['model'], 'aiden_gw/gpt-6.1-sol')
                self.assertEqual(result['effort'], 'high')
                self.assertEqual(result['_resolved_dispatch_source']['channel_resolution'], 'inherited_single')
                if provider == 'codex':
                    self.assertEqual(result['model_provider'], 'aiden_gw')
                    self.assertEqual(result['codex_profile'], 'ark')
                if provider == 'antigravity':
                    self.assertEqual(result['antigravity_transport'], 'app')
                self.assertEqual(self.resolve(source_session_id=ROOT, model='explicit-model')['model'], 'explicit-model')

    def test_bare_local_api_uses_remembered_team_without_mutating_preferences(self):
        presets = teams.load_catalog()['presets']
        for remembered, expected in ((presets[2]['id'], presets[2]), ('deleted', presets[0]), ('', presets[0])):
            with self.subTest(remembered=remembered):
                sessions.save_ui_preferences(self.board, last_team_preset_id=remembered)
                before = sessions.load_ui_preferences(self.board)
                payload = self.resolve()
                self.assertEqual(payload['team'], expected)
                self.assertEqual(payload['_resolved_dispatch_source']['kind'], 'api')
                self.assertEqual(payload['_resolved_dispatch_source']['channel_resolution'], 'default_team_fallback')
                self.assertEqual(sessions.load_ui_preferences(self.board), before)
        with patch.object(teams, 'load_catalog', return_value={'presets': []}):
            self.assertNotIn('host', self.resolve())
        self.board.sessions[ROOT] = {'provider': 'trae'}
        self.assertEqual(self.resolve(source_session_id=ROOT)['host'], 'team')

    def test_explicit_override_and_team_host_without_config(self):
        self.enable()
        for extra in ({'host': 'claude'}, {'team': {'id': 'explicit'}}, {'presetId': 'explicit'}):
            payload = self.resolve(source_session_id=ROOT, **extra)
            self.assertEqual(payload['_resolved_dispatch_source']['kind'], 'team')
            self.assertEqual(payload['_resolved_dispatch_source']['channel_resolution'], 'explicit')
            for key, value in extra.items():
                self.assertEqual(payload[key], value)
        self.assertEqual(self.resolve(source_session_id=ROOT, host='team')['_resolved_dispatch_source']
                         ['channel_resolution'], 'inherited_team')

    def test_human_creation_and_unverified_legacy_are_distinct(self):
        for kind in ('browser', 'remote_device', 'legacy'):
            with self.subTest(kind=kind):
                self.handler.current_principal = lambda: SimpleNamespace(kind=kind)
                self.handler.headers = {'Origin': 'http://127.0.0.1'}
                payload = self.resolve(prompt='human')
                self.assertNotIn('_resolved_dispatch_source', payload)
                self.assertNotIn('host', payload)
        self.handler.headers = {}
        self.assertEqual(self.resolve()['_resolved_dispatch_source']['kind'], 'api')
        self.handler.current_principal = lambda: None
        self.assertEqual(self.resolve()['_resolved_dispatch_source']['kind'], 'api')
        self.handler.current_principal = lambda: SimpleNamespace(kind='legacy')
        self.handler.headers = {'Origin': 'https://invalid.example'}
        self.handler.valid_write_origin = lambda: False
        self.assertEqual(self.resolve()['_resolved_dispatch_source']['kind'], 'api')

    def test_invalid_uuid_internal_field_stripping_and_idempotence(self):
        for sid in ('bad', 4, [], '11111111-1111-4111-8111-11111111111z'):
            with self.subTest(sid=sid), self.assertRaisesRegex(ValueError, 'source_session_id'):
                self.resolve(source_session_id=sid)
        payload = dict(_dispatch_resolved=True, _resolved_dispatch_source={'kind': 'forged'})
        provenance.strip_internal_dispatch_fields(payload)
        self.assertEqual(payload, {})
        provenance.resolve_thread_dispatch(self.handler, payload)
        before = copy.deepcopy(payload)
        provenance.resolve_thread_dispatch(self.handler, payload)
        self.assertEqual(payload, before)

    def test_dispatch_storage_restart_enrichment_symlink_and_atomic_failure(self):
        self.enable()
        source = self.resolve(source_session_id=ROOT)['_resolved_dispatch_source']
        self.assertTrue(provenance.set_session_dispatch_source(self.board, TARGET, source))
        self.assertFalse(provenance.set_session_dispatch_source(self.board, TARGET, source))
        fresh = SimpleNamespace(lock=threading.RLock())
        self.assertEqual(provenance.load_session_dispatch_sources(fresh)[TARGET], source)
        self.board.custom_titles[ROOT] = '最新自定义标题'
        self.board.archived_sessions[ROOT] = 10
        enriched = provenance.enrich_dispatch_source(self.board, source)
        self.assertEqual(enriched['source_title'], '最新自定义标题')
        self.assertTrue(enriched['source_exists'])
        self.assertTrue(enriched['source_archived'])
        self.board.sessions.clear()
        self.board.custom_titles.clear()
        self.assertEqual(provenance.enrich_dispatch_source(self.board, source)['source_title'], '原主会话')
        self.assertFalse(provenance.enrich_dispatch_source(self.board, source)['source_exists'])
        with patch.object(sessions.os, 'replace', side_effect=OSError('fail')), self.assertRaises(OSError):
            provenance.set_session_dispatch_source(self.board, WORKER, source)
        self.assertNotIn(WORKER, provenance.load_session_dispatch_sources(self.board))
        path = self.data / provenance.SESSION_DISPATCH_SOURCES_FILENAME
        path.unlink()
        target = self.data / 'target.json'
        target.write_text(json.dumps({TARGET: source}))
        path.symlink_to(target)
        self.assertEqual(provenance.load_session_dispatch_sources(SimpleNamespace(lock=threading.RLock())), {})
        with self.assertRaises(PermissionError):
            provenance.set_session_dispatch_source(self.board, WORKER, source)

    def test_corrupt_oversize_and_foreign_owner_files_are_ignored(self):
        path = self.data / provenance.SESSION_DISPATCH_SOURCES_FILENAME
        for text in ('{bad', '[]', json.dumps({TARGET: {'kind': 'bad'}})):
            path.write_text(text)
            self.assertEqual(provenance.load_session_dispatch_sources(SimpleNamespace(lock=threading.RLock())), {})
        path.write_text(json.dumps({TARGET: {'kind': 'api', 'dispatched_at': 1}}))
        real_stat = provenance.os.fstat
        def wrong_owner(fd):
            value = real_stat(fd)
            return SimpleNamespace(st_mode=value.st_mode, st_uid=value.st_uid + 1, st_size=value.st_size)
        with patch.object(provenance.os, 'fstat', side_effect=wrong_owner):
            self.assertEqual(provenance.load_session_dispatch_sources(SimpleNamespace(lock=threading.RLock())), {})
        with patch.object(provenance, '_MAX_BYTES', 1):
            self.assertEqual(provenance.load_session_dispatch_sources(SimpleNamespace(lock=threading.RLock())), {})

    def test_team_serialization_is_lossless_and_detached(self):
        self.enable()
        info = teams.get_team_session(ROOT)
        serialized = teams.serialize_team_session(info)
        self.assertEqual(teams.validate_team_config(serialized), info['config'])
        serialized['channel_policy']['allowed_providers'].clear()
        self.assertEqual(info['config']['channel_policy'], self.cfg['channel_policy'])
        self.assertEqual(teams.serialize_team_session(info, slim=True)['id'], self.cfg['id'])

    def test_standard_dispatch_prompt_is_short_and_serialization_preserves_optional_fields(self):
        self.enable()
        for role_id in ('3-1', '2-2'):
            role = next(r for r in self.cfg['roles'] if r['id'] == role_id)
            prompt, _ = teams.build_worker_prompt_with_delta(ROOT, self.cfg, role, 'task',
                allow_delegation=True, is_coordinator=True)
            self.assertEqual(prompt.count('${TOWER_DISPATCH_SCRIPT:-scripts/tower_dispatch.py}'), 1)
            self.assertEqual(sum('跨会话派发用' in line for line in prompt.splitlines()), 1)
        info = teams.get_team_session(ROOT)
        info['config'].update(auto_chain=False, proposal_review={'enabled': True, 'max_rejections': 2})
        self.assertEqual(teams.validate_team_config(teams.serialize_team_session(info)), info['config'])

    def test_schedule_metadata_and_event_signatures(self):
        self.enable()
        source = provenance.build_schedule_dispatch_source(self.board, {'job_id': 'job1', 'name': 'daily',
                                                                       'created_by_session_id': ROOT})
        self.assertEqual((source['kind'], source['source_session_id'], source['schedule_job_id']),
                         ('schedule', ROOT, 'job1'))


class DispatchHttpTests(unittest.TestCase):
    setUp = board_http.BoardHTTPTest.setUp
    stop = board_http.BoardHTTPTest.stop
    call = board_http.BoardHTTPTest.call

    def test_http_invalid_source_and_forged_internal_fields_are_rejected_or_resolved(self):
        handler = SimpleNamespace(server=self.board, headers={}, current_principal=lambda: SimpleNamespace(kind='local_tool'),
                                  read_browser_json=Mock(return_value={'source_session_id': 'invalid'}), send_json=Mock())
        routes.post_threads(handler, '', None)
        self.assertEqual(handler.send_json.call_args.args[0], 400)
        payload = {'worktree_mode': 'direct', '_dispatch_resolved': True,
                   '_resolved_dispatch_source': {'kind': 'forged'}}
        handler.read_browser_json.return_value = payload
        handler.launch_thread = Mock()
        routes.post_threads(handler, '', None)
        self.assertEqual(handler.launch_thread.call_args.args[0]['host'], 'team')
        self.assertEqual(handler.launch_thread.call_args.args[0]['_resolved_dispatch_source']['kind'], 'api')

    def test_get_sessions_and_messages_enrich_owner_but_hide_guest(self):
        sid = board_http.SID
        self.board.sessions[ROOT] = dict(self.board.sessions[sid], session_id=ROOT, title='source')
        source = {'kind': 'session', 'source_session_id': ROOT, 'source_title': 'snapshot', 'dispatched_at': 1,
                  'channel_resolution': 'inherited_single'}
        provenance.set_session_dispatch_source(self.board, sid, source)
        owner = {'Cookie': self.board.auth.session_cookie_header().split(';', 1)[0]}
        for title in ('first title', 'latest title'):
            sessions.set_custom_session_title(self.board, ROOT, title)
            status, raw = self.call('/api/sessions', extra_headers=owner)
            self.assertEqual(status, 200)
            row = next(r for r in json.loads(raw)['sessions'] if r['session_id'] == sid)
            self.assertEqual(row['dispatch_source']['source_title'], title)
        with patch.object(routes, 'read_transcript', return_value={'messages': [], 'total_messages': 0}):
            status, raw = self.call(f'/api/sessions/{sid}/messages?include_meta=1', extra_headers=owner)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw)['session_meta']['dispatch_source']['source_title'], 'latest title')
        guest = SimpleNamespace(kind='share_guest', authenticated=True, is_local=False)
        handler = SimpleNamespace(server=self.board, path='/api/sessions', current_principal=lambda: guest,
                                  from_local_browser=lambda: False, send_json=Mock())
        with patch.object(routes, 'can_sync_private_ui_preferences', return_value=False):
            routes.get_sessions(handler, '', None)
        rows = handler.send_json.call_args.args[1]['sessions']
        self.assertTrue(rows)
        self.assertTrue(all('dispatch_source' not in row for row in rows))

    def test_guest_messages_never_return_dispatch_source(self):
        from tatai.web import auth, handler as web_handler
        sid = board_http.SID
        provenance.set_session_dispatch_source(self.board, sid, dict(kind='api', dispatched_at=1,
            source_session_id=ROOT, source_title='private source title', channel_resolution='explicit'))
        guest = auth.Principal(kind='share_guest', is_local=False, via='remote', device_id=None,
                               authenticated=True, share_session_id=sid, share_mode='view')
        with patch.object(web_handler.Handler, '_resolve_current_principal', return_value=(guest, None)), \
             patch.object(routes, 'read_transcript', return_value={'messages': [], 'total_messages': 0}):
            status, raw = self.call(f'/api/sessions/{sid}/messages?include_meta=1')
        self.assertEqual(status, 200)
        self.assertNotIn('dispatch_source', json.loads(raw).get('session_meta', {}))
        self.assertNotIn('private source title', raw.decode() if isinstance(raw, bytes) else raw)

    def test_create_team_uses_default_preference_and_returns_lossless_source(self):
        sid = board_http.SID
        cfg = teams.load_default_team_catalog()['presets'][2]
        teams.enable_team_session(sid, cfg)
        with patch.object(board_http.team_orchestrator, 'start_team_turn'):
            status, raw = self.call('/api/threads', 'POST', {'source_session_id': sid, 'prompt': 'task',
                'chat': True, 'worktree_mode': 'direct'})
        self.assertEqual(status, 201, raw)
        body = json.loads(raw)
        self.assertEqual(body['dispatch_source']['channel_resolution'], 'inherited_team')
        self.assertEqual(body['team']['id'], cfg['id'])
        self.assertEqual(body['team']['channel_policy'], cfg['channel_policy'])
        self.assertEqual(teams.validate_team_config(body['team']), cfg)
        sessions.save_ui_preferences(self.board, last_team_preset_id=cfg['id'])
        with patch.object(board_http.team_orchestrator, 'start_team_turn'):
            status, raw = self.call('/api/threads', 'POST', {'host': 'team', 'prompt': 'remembered',
                'chat': True, 'worktree_mode': 'direct'})
        self.assertEqual(status, 201, raw)
        body = json.loads(raw)
        self.assertEqual(body['team']['id'], cfg['id'])
        self.assertNotIn('dispatch_source', body)

    def test_create_codex_inherits_provider_profile_and_persists_response_source(self):
        sid = board_http.SID
        self.board.sessions[sid].update(provider='codex', model='aiden_gw/gpt-6.1-sol', effort='high',
                                        model_provider='aiden_gw', codex_profile='test-profile')
        bridge = Mock(task_id=TARGET, start_error=None)
        with (patch.object(codex_handler, 'AppServerBridge', return_value=bridge) as factory,
              patch.object(codex_handler, 'wait_for_bridge_thread_ready', return_value=True),
              patch.object(codex_handler, 'query_app_server', return_value=[{'project': {
                  'name': 'test', 'roots': [{'path': str(self.folder)}]}}]),
              patch.object(codex_handler, 'resolve_codex_profile', return_value=None)):
            status, raw = self.call('/api/threads', 'POST', {'source_session_id': sid, 'prompt': 'task',
                                                           'projectId': ROOT, 'worktree_mode': 'direct'})
        self.assertEqual(status, 201, raw)
        body = json.loads(raw)
        self.assertEqual(body['dispatch_source']['channel_resolution'], 'inherited_single')
        self.assertEqual(body['session']['dispatch_source']['source_session_id'], sid)
        self.assertEqual(factory.call_args.kwargs['model_provider'], 'aiden_gw')
        self.assertEqual(factory.call_args.kwargs['codex_profile'], 'test-profile')
        self.assertEqual(provenance.load_session_dispatch_sources(self.board)[TARGET]['source_session_id'], sid)
