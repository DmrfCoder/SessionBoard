"""Offline regression coverage for the per-device team Gemini gateway switch."""
from copy import deepcopy
from http.client import HTTPConnection
import json
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch

from tests import test_team_aiden_61_routing_and_eval as fixtures

import app_server_bridge as bridge
from tatai import storage
from tatai.core import events, final_gate, team_orchestrator as orchestrator, teams
from tatai.hosts.antigravity import state


ENDPOINT = '/api/teams/aiden-gemini'
MODEL = 'aiden_gw/gemini-4-neon'
WIRE_MODEL = 'gemini-4-neon'


class StateTests(unittest.TestCase):
    def test_retired_switch_ignores_historical_true_and_does_not_read_storage(self):
        with tempfile.TemporaryDirectory() as temp:
            data = Path(temp)
            storage.set_kv(data, state.TEAM_AIDEN_GEMINI_KV_KEY, {'enabled': True})
            with patch.object(state, '_read_kv', side_effect=AssertionError('retired switch must not read')):
                self.assertFalse(state.get_team_aiden_gemini_enabled(data))


class HttpTests(fixtures._IsolatedAidenTestCase):
    def setUp(self):
        super().setUp()
        self.thread = Thread(target=self.board.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.board.shutdown()
        self.thread.join(timeout=2)
        super().tearDown()

    def request(self, method='GET', path=ENDPOINT, payload=None, *, remote=False, origin=None):
        headers = {'Content-Type': 'application/json'}
        if remote:
            headers.update({
                'X-Tatai-Principal': 'remote-device', 'X-Tatai-Device-Id': 'A' * 43,
                'X-Tatai-Connector-Token': self.board.connector_token,
            })
        else:
            headers['X-Board-Token'] = self.board.token
        if origin:
            headers['Origin'] = origin
        conn = HTTPConnection(*self.board.server_address, timeout=5)
        try:
            conn.request(method, path, json.dumps(payload).encode() if payload is not None else None, headers)
            response = conn.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw.startswith(b'{') else {}
        finally:
            conn.close()

    def test_removed_local_endpoint_returns_404_and_summary_omits_switch(self):
        for method in ('GET', 'POST'):
            self.assertEqual(self.request(method, payload={} if method == 'POST' else None)[0], 404)
        from tatai.web import summary
        self.assertNotIn('team_aiden_gemini', Path(summary.__file__).read_text())

    def test_removed_remote_endpoint_is_not_allowlisted(self):
        from tatai.remote import routes
        self.assertNotIn(ENDPOINT, Path(routes.__file__).read_text())


class OrchestratorTests(fixtures._IsolatedAidenTestCase):
    def test_historical_switch_never_reroutes_private_neon(self):
        cfg = teams.validate_team_config(teams.tiered_dev_preset())
        storage.set_kv(self.data, state.TEAM_AIDEN_GEMINI_KV_KEY, {'enabled': True})
        for rid in ('3-1', '2-2'):
            role = next(r for r in cfg['roles'] if r['id'] == rid)
            with patch.object(orchestrator, '_execute_role_step_once', return_value={'ok': True}) as execute, \
                 patch.object(bridge, 'resolve_aiden_gemini_route', side_effect=AssertionError('private Neon')):
                orchestrator._execute_role_step(self.board, 'private-neon', cfg, role, '任务')
                effective = execute.call_args.args[3]
                self.assertEqual(effective['host'], 'antigravity')
                self.assertEqual(effective['model'], role['model'])
                self.assertNotIn('aiden_gemini_origin_host', effective)
