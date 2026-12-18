"""AcpTurnRunner (tatai/hosts/antigravity/acp.py) driven by a fake `agy acp`.

The fake is a script named `agy` that each test writes into its own temporary
directory; it speaks the ACP messages recorded in approval-feasibility.md 4.1
(A1-A8) and follows a JSON scenario the test writes next to it. No real agy runs.
"""
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
sys.path.insert(0, str(ROOT))

from tatai.core import approvals  # noqa: E402
from tatai.core.approvals import model as amodel  # noqa: E402
from tatai.hosts.antigravity import acp  # noqa: E402

FAKE_AGY = r'''#!{python}
import json, os, sys, time
sc = json.load(open(os.environ['FAKE_AGY_SCENARIO'], encoding='utf-8'))
log = open(sc['log'], 'a', encoding='utf-8')
def rec(kind, value):
    log.write(json.dumps({'k': kind, 'v': value}, ensure_ascii=False) + '\n'); log.flush()
rec('start', {'argv': sys.argv[1:], 'cwd': os.getcwd(), 'runner': os.environ.get('SESSION_BOARD_CLI_RUNNER'),
              'pgid': os.getpgrp(), 'pid': os.getpid()})
skip = '--dangerously-skip-permissions' in sys.argv
state = {'mode': 'default', 'sid': None, 'n': 0}
def out(obj):
    obj = dict(obj, jsonrpc='2.0'); sys.stdout.write(json.dumps(obj, ensure_ascii=False) + '\n'); sys.stdout.flush()
def raw(line):
    sys.stdout.write(line + '\n'); sys.stdout.flush()
def read():
    line = sys.stdin.readline()
    if not line:
        rec('eof', None); sys.exit(0)
    msg = json.loads(line); rec('in', msg); return msg
def update(u):
    out({'method': 'session/update', 'params': {'sessionId': state['sid'], 'update': u}})
def session_result(sid):
    return {'sessionId': sid,
            'modes': {'currentModeId': 'default', 'availableModes': [{'id': m, 'name': m} for m in sc.get('modes', ['default', 'accept-edits', 'auto', 'plan'])]},
            'models': {'currentModelId': 'gemini-4-neon-high', 'availableModels': [{'modelId': 'gemini-3.8-flash-low'}, {'modelId': 'gemini-4-neon-high'}]},
            'configOptions': [{'id': 'thought_level', 'category': 'thought_level', 'type': 'select', 'currentValue': 'low',
                               'options': [{'value': 'low'}, {'value': 'medium'}, {'value': 'high'}]}]}
DEFAULT_OPTIONS = [{'optionId': 'allow', 'name': 'Allow', 'kind': 'allow_once'}, {'optionId': 'deny', 'name': 'Deny', 'kind': 'reject_once'}]
def tool_update(step, status, first=False):
    u = {'sessionUpdate': 'tool_call' if first else 'tool_call_update', 'toolCallId': step['id'], 'name': step['name'],
         'status': status, 'kind': step['kind'], 'title': step.get('title', step['name']), 'rawInput': step.get('rawInput', {})}
    if step.get('locations'):
        u['locations'] = step['locations']
    update(u)
def auto_ok(step):
    if skip:
        return True
    if state['mode'] in step.get('auto_in_modes', ()):
        cwd = os.getcwd() + os.sep
        return all(loc['path'].startswith(cwd) for loc in step.get('locations', ()))
    return False
def run_steps(steps, prompt_id):
    for step in steps:
        op = step['op']
        if op == 'text':
            update({'sessionUpdate': 'agent_message_chunk', 'content': {'type': 'text', 'text': step['text']}})
        elif op == 'garbage':
            raw(step['line'])
        elif op == 'usage':
            update({'sessionUpdate': 'usage_update', 'used': step.get('used', 10), 'size': 100})
        elif op == 'title':
            update({'sessionUpdate': 'session_info_update', 'title': step['title']})
        elif op == 'crash':
            sys.stderr.write(step.get('stderr', 'fake agy crashed') + '\n'); sys.stderr.flush(); os._exit(step.get('code', 3))
        elif op == 'client_request':
            out({'id': 'c1', 'method': step['method'], 'params': {'path': '/etc/hosts'}})
            while True:
                msg = read()
                if msg.get('id') == 'c1' and 'method' not in msg:
                    break
        elif op == 'tool':
            tool_update(step, 'in_progress', first=True)
            if auto_ok(step):
                tool_update(step, 'completed'); rec('auto', step['id'])
                if run_steps(step.get('after_allow', []), prompt_id) == 'cancelled':
                    return 'cancelled'
                continue
            tool_update(step, 'pending')
            state['n'] += 1
            pid = 'p%d' % state['n']
            tc = {'sessionUpdate': 'tool_call', 'toolCallId': step['id'], 'name': step['name'], 'status': 'pending',
                  'kind': step['kind'], 'title': step.get('title', step['name']), 'rawInput': step.get('rawInput', {})}
            for key in ('locations', 'content'):
                if step.get(key):
                    tc[key] = step[key]
            out({'id': pid, 'method': 'session/request_permission',
                 'params': {'sessionId': state['sid'], 'toolCall': tc, 'options': step.get('options', DEFAULT_OPTIONS)}})
            if step.get('crash_after_request'):
                time.sleep(0.2); sys.stderr.write('fake agy died while waiting\n'); sys.stderr.flush(); os._exit(5)
            if step.get('withdraw'):
                tool_update(step, 'failed'); continue
            while True:
                msg = read()
                if msg.get('method') == 'session/cancel':
                    if step.get('ignore_cancel'):
                        continue
                    tool_update(step, 'failed')
                    out({'id': prompt_id, 'result': {'stopReason': 'cancelled'}})
                    return 'cancelled'
                if msg.get('id') == pid and 'method' not in msg:
                    outcome = msg['result']['outcome']
                    picked = [o for o in step.get('options', DEFAULT_OPTIONS) if o['optionId'] == outcome.get('optionId')]
                    if outcome.get('outcome') == 'selected' and picked and picked[0]['kind'].startswith('allow'):
                        tool_update(step, 'completed')
                        if run_steps(step.get('after_allow', []), prompt_id) == 'cancelled':
                            return 'cancelled'
                    else:
                        tool_update(step, 'failed')
                        if run_steps(step.get('after_reject', []), prompt_id) == 'cancelled':
                            return 'cancelled'
                    break
    return None
while True:
    msg = read()
    method, rid = msg.get('method'), msg.get('id')
    params = msg.get('params') or {}
    if method == 'initialize':
        caps = {'loadSession': not sc.get('no_load'), 'promptCapabilities': {'image': True},
                'sessionCapabilities': {} if sc.get('no_resume') else {'resume': {}, 'load': {}, 'additionalDirectories': {}}}
        out({'id': rid, 'result': {'protocolVersion': 1, 'agentCapabilities': caps, 'agentInfo': {'name': 'Fake ACP', 'version': '0.0'}}})
    elif method == 'session/new':
        if sc.get('new_error'):
            out({'id': rid, 'error': {'code': -32603, 'message': sc['new_error']}}); continue
        state['sid'] = sc.get('new_sid', 'aaaa0000-1111-4222-8333-444444444444')
        out({'id': rid, 'result': session_result(state['sid'])})
    elif method in ('session/resume', 'session/load'):
        err = sc.get('resume_error') if method == 'session/resume' else sc.get('load_error')
        if err:
            out({'id': rid, 'error': {'code': -32002, 'message': err}}); continue
        state['sid'] = params['sessionId']
        out({'id': rid, 'result': session_result(state['sid'])})
    elif method == 'session/set_mode':
        if params.get('modeId') in sc.get('refuse_modes', []):
            out({'id': rid, 'error': {'code': -32602, 'message': 'unknown mode'}}); continue
        state['mode'] = params['modeId']
        out({'id': rid, 'result': {}})
        update({'sessionUpdate': 'current_mode_update', 'currentModeId': state['mode']})
    elif method == 'session/set_model':
        if params.get('modelId') in sc.get('refuse_models', []):
            out({'id': rid, 'error': {'code': -32602, 'message': 'unknown model'}}); continue
        out({'id': rid, 'result': {}})
    elif method == 'session/set_config_option':
        out({'id': rid, 'result': {}})
    elif method == 'session/prompt':
        if sc.get('prompt_error'):
            out({'id': rid, 'error': {'code': -32603, 'message': sc['prompt_error']}}); continue
        if run_steps(sc.get('steps', []), rid) != 'cancelled':
            out({'id': rid, 'result': {'stopReason': sc.get('stop_reason', 'end_turn'),
                                       'usage': {'inputTokens': 100, 'outputTokens': 7, 'totalTokens': 107}}})
    elif method == 'session/cancel':
        pass
    elif rid is not None and method:
        out({'id': rid, 'error': {'code': -32601, 'message': 'method not found'}})
'''

RUN_PY = {'CommandLine': 'python3 -c "print(42)"', 'IsDaemon': False, 'toolSummary': 'Run python print command'}


def command_tool(call_id='call_1', command='python3 -c "print(42)"', **extra):
    step = {'op': 'tool', 'id': call_id, 'name': 'run_command', 'kind': 'execute', 'title': command,
            'rawInput': dict(RUN_PY, CommandLine=command)}
    step.update(extra)
    return step


def write_tool(path, call_id='call_w', **extra):
    step = {'op': 'tool', 'id': call_id, 'name': 'write_file', 'kind': 'edit', 'title': 'File ' + os.path.basename(path),
            'rawInput': {'Content': 'hi', 'Overwrite': True, 'Path': path},
            'locations': [{'path': path}], 'content': [{'type': 'diff', 'path': path, 'newText': 'hi'}],
            'auto_in_modes': ['accept-edits']}
    step.update(extra)
    return step


class AcpRunnerTestBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin_dir = self.root / 'bin'
        self.bin_dir.mkdir()
        self.agy = self.bin_dir / 'agy'
        self.agy.write_text(FAKE_AGY.replace('{python}', sys.executable), encoding='utf-8')
        self.agy.chmod(self.agy.stat().st_mode | stat.S_IXUSR)
        self.work = self.root / 'work'
        self.work.mkdir()
        self.log = self.root / 'fake.jsonl'
        self.scenario_path = self.root / 'scenario.json'
        self.changes = []
        self.bound = []
        self.completed_texts = []
        self.done = threading.Event()
        self.ticket_opened = threading.Event()
        self.store = approvals.ApprovalStore()
        self.events = []
        self.store.subscribe(self._on_event)

    def _on_event(self, event):
        self.events.append(event)
        if event['type'] == 'approval.created':
            self.ticket_opened.set()

    def scenario(self, **values):
        values['log'] = str(self.log)
        self.scenario_path.write_text(json.dumps(values, ensure_ascii=False), encoding='utf-8')

    def on_change(self, sid, **vals):
        self.changes.append((sid, vals))
        if vals.get('status') in ('completed', 'failed'):
            self.done.set()

    def runner(self, tier='ask', store='default', cwd=None, **kwargs):
        env = dict(os.environ, FAKE_AGY_SCENARIO=str(self.scenario_path), SESSION_BOARD_CLI_RUNNER='1')
        params = dict(
            root_session_id='root-1', cwd=str(cwd or self.work), prompt='请运行一个命令', tier=tier,
            agy_bin=str(self.agy), env=env, turn_id='turn-1', store=self.store if store == 'default' else store,
            on_change=self.on_change, on_session_id=lambda nid, _r: self.bound.append(nid),
            on_complete=lambda r: self.completed_texts.append(r.latest_text), setup_timeout=10, cancel_grace=2.0,
            exit_grace=2.0,
        )
        params.update(kwargs)
        return acp.AcpTurnRunner(**params)

    def received(self, method=None):
        if not self.log.is_file():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]
        msgs = [r['v'] for r in rows if r['k'] == 'in']
        return [m for m in msgs if method is None or m.get('method') == method]

    def responses(self):
        return [m for m in self.received() if 'method' not in m]

    def start_info(self):
        rows = [json.loads(line) for line in self.log.read_text(encoding='utf-8').splitlines()]
        return next(r['v'] for r in rows if r['k'] == 'start')

    def wait_ticket(self, timeout=10.0):
        self.assertTrue(self.ticket_opened.wait(timeout), 'no ticket was opened')
        self.ticket_opened.clear()
        return self.store.pending()[0]

    def finish(self, runner, timeout=15.0):
        self.assertTrue(self.done.wait(timeout), 'the turn did not finish')
        deadline = time.monotonic() + 5
        while runner.process is not None and runner.process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.05)
        return self.changes[-1][1]


class AcpTierTests(AcpRunnerTestBase):
    def test_ask_tier_opens_a_ticket_and_an_approval_runs_the_command(self):
        self.scenario(steps=[{'op': 'text', 'text': '我先运行命令。'},
                             command_tool(after_allow=[{'op': 'text', 'text': '输出是 '}, {'op': 'text', 'text': '42'}]),
                             {'op': 'usage', 'used': 321}, {'op': 'title', 'title': 'Run Python'}])
        with patch.object(acp.cli_turn_runner.antigravity_statusline, 'trigger_background_sample') as sample:
            r = self.runner('ask', data_dir=self.root, model='gemini-3.8-flash-low', effort='low').start()
            ticket = self.wait_ticket()
            self.assertEqual(ticket['channel'], 'agy_acp')
            self.assertEqual(ticket['endpoint'], 'antigravity_cli')
            self.assertEqual(ticket['kind'], 'command')
            self.assertEqual(ticket['tool'], 'run_command')
            self.assertEqual(ticket['title'], 'python3 -c "print(42)"')
            self.assertEqual(ticket['summary'], 'Run python print command')
            self.assertEqual(ticket['detail']['command'], 'python3 -c "print(42)"')
            self.assertEqual(ticket['detail']['cwd'], os.path.realpath(self.work))
            self.assertEqual(ticket['session_id'], 'root-1')
            self.assertEqual(ticket['turn_id'], 'turn-1')
            self.assertEqual(ticket['options'], ['allow_once', 'allow_session', 'deny', 'deny_and_stop'])
            self.assertFalse(ticket['resumable'])
            full = self.store.get(ticket['id'], include_host_ref=True)
            self.assertEqual(full['host_ref']['rpc_id'], 'p1')
            self.assertEqual(full['host_ref']['tool_call_id'], 'call_1')
            self.assertEqual(r.pending_tickets(), [ticket['id']])
            res = self.store.decide(ticket['id'], 'allow_once', decided_by={'via': 'local'})
            self.assertTrue(res.ok and res.delivered)
            final = self.finish(r)
            sample.assert_called_once_with(self.root)

        self.assertEqual(final['status'], 'completed')
        self.assertEqual(final['model'], 'gemini-3.8-flash-low')
        self.assertEqual(self.bound, ['aaaa0000-1111-4222-8333-444444444444'])
        self.assertEqual(r.native_session_id, 'aaaa0000-1111-4222-8333-444444444444')
        self.assertEqual(self.completed_texts, ['输出是 42'])
        self.assertEqual(r.full_text, '我先运行命令。输出是 42')
        self.assertEqual(r.stop_reason, 'end_turn')
        self.assertEqual(r.usage['totalTokens'], 107)
        self.assertEqual(r.context_usage, {'used': 321, 'size': 100})
        self.assertEqual(r.title, 'Run Python')
        self.assertTrue(r.effort_applied)
        self.assertTrue(r.completed)
        info = self.start_info()
        self.assertEqual(info['argv'], ['acp'])
        self.assertEqual(info['runner'], '1')
        self.assertEqual(self.received('session/set_mode')[0]['params']['modeId'], 'default')
        self.assertEqual(self.received('session/set_model')[0]['params']['modelId'], 'gemini-3.8-flash-low')
        self.assertEqual(self.received('session/set_config_option')[0]['params'],
                         {'sessionId': r.native_session_id, 'configId': 'thought_level', 'value': 'low'})
        self.assertEqual(self.received('initialize')[0]['params']['clientCapabilities']['terminal'], False)
        answer = next(m for m in self.responses() if m.get('id') == 'p1')
        self.assertEqual(answer['result'], {'outcome': {'outcome': 'selected', 'optionId': 'allow'}})
        self.assertEqual(self.store.get(ticket['id'])['state'], 'approved')
        self.assertTrue(all(sid == 'root-1' for sid, _ in self.changes))
        self.assertEqual(self.changes[0][1]['status'], 'running')

    def test_auto_edit_tier_uses_accept_edits_with_the_real_cwd_and_still_asks_for_commands(self):
        link = self.root / 'link-to-work'
        link.symlink_to(self.work, target_is_directory=True)
        real = os.path.realpath(self.work)
        self.scenario(steps=[write_tool(os.path.join(real, 'a.txt')),
                             command_tool(after_reject=[{'op': 'text', 'text': '命令被拒绝了'}])])
        r = self.runner('auto_edit', cwd=link).start()
        ticket = self.wait_ticket()
        self.assertEqual(ticket['kind'], 'command')
        self.assertTrue(self.store.decide(ticket['id'], 'deny').ok)
        final = self.finish(r)

        self.assertEqual(final['status'], 'completed')
        self.assertEqual(self.completed_texts, ['命令被拒绝了'])
        self.assertEqual(self.received('session/set_mode')[0]['params']['modeId'], 'accept-edits')
        self.assertEqual(self.received('session/new')[0]['params']['cwd'], real)
        self.assertEqual(os.path.realpath(self.start_info()['cwd']), real)
        self.assertEqual(len(self.store.list()), 1)  # the in-workspace write was approved by the agent itself
        answer = next(m for m in self.responses() if m.get('id') == 'p1')
        self.assertEqual(answer['result']['outcome']['optionId'], 'deny')
        self.assertEqual(self.store.get(ticket['id'])['state'], 'denied')

    def test_turbo_tier_skips_permissions_and_works_without_a_store(self):
        self.scenario(steps=[command_tool(after_allow=[{'op': 'text', 'text': '42'}])])
        r = self.runner('turbo', store=None).start()
        final = self.finish(r)
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(self.start_info()['argv'], ['acp', '--dangerously-skip-permissions'])
        self.assertEqual(self.received('session/set_mode')[0]['params']['modeId'], 'default')
        self.assertEqual(self.received('session/request_permission'), [])
        self.assertEqual(self.completed_texts, ['42'])

    def test_turbo_without_store_still_answers_an_unexpected_request_once(self):
        # A turbo process that asks anyway (it should not): approve once, never "always".
        self.scenario(steps=[command_tool(after_allow=[{'op': 'text', 'text': 'ok'}],
                                          options=[{'optionId': 'a', 'kind': 'allow_once'},
                                                   {'optionId': 'aa', 'kind': 'allow_always'},
                                                   {'optionId': 'd', 'kind': 'reject_once'}])])
        with patch.object(acp, 'build_acp_command', return_value=[str(self.agy), 'acp']):
            r = self.runner('turbo', store=None).start()
            final = self.finish(r)
        self.assertEqual(final['status'], 'completed')
        answer = next(m for m in self.responses() if m.get('id') == 'p1')
        self.assertEqual(answer['result']['outcome']['optionId'], 'a')

    def test_ask_and_auto_edit_need_a_store_and_tiers_are_validated(self):
        with self.assertRaises(ValueError):
            self.runner('ask', store=None)
        with self.assertRaises(ValueError):
            self.runner('yolo')
        with self.assertRaises(ValueError):
            self.runner('ask', model='bad model!')
        with patch.object(acp.antigravity_launch, 'resolve_agy', return_value=None):
            with self.assertRaises(RuntimeError):
                acp.build_acp_command('ask')
        with patch.object(acp.antigravity_launch, 'resolve_agy', return_value='/opt/x/agy'):
            self.assertEqual(acp.build_acp_command('turbo'), ['/opt/x/agy', 'acp', '--dangerously-skip-permissions'])
            self.assertEqual(acp.build_acp_command('auto_edit'), ['/opt/x/agy', 'acp'])


    def test_optional_isolation_flags_and_ephemeral_environment(self):
        app_data = str(self.work / 'isolated data')
        inherited = {
            f'{prefix}_{suffix}': 'old'
            for prefix in ('SESSION_BOARD', 'TATAI', 'TOWER')
            for suffix in ('CLI_RUNNER', 'ROOT_SESSION', 'AGY_LAUNCH_ID')
        }
        ignore = {'TOWER_IGNORE_SESSION': '1', 'SESSION_BOARD_IGNORE': '1', 'LARKAI_HOOK_BRIDGE_DISABLED': '1'}
        with patch.dict('os.environ', inherited):
            default = self.runner('turbo', env=None)
            isolated = self.runner('turbo', env=None, ephemeral=True, app_data_dir=app_data,
                                   include_default_customizations=False)
        self.assertEqual(default.command, [str(self.agy), 'acp', '--dangerously-skip-permissions'])
        self.assertEqual(default.env[acp.identity.ENV_CLI_RUNNER], '1')
        self.assertEqual(default.env[acp.identity.ENV_ROOT_SESSION], 'root-1')
        self.assertEqual(isolated.command, default.command + [
            '--app-data-dir', app_data, '--include-default-customizations=false',
        ])
        self.assertTrue(inherited.keys().isdisjoint(isolated.env))
        self.assertEqual({key: isolated.env[key] for key in ignore}, ignore)
        self.assertEqual(self.runner('turbo', env=inherited, ephemeral=True).env, inherited)


class AcpDecisionTests(AcpRunnerTestBase):
    def test_deny_and_stop_cancels_the_turn(self):
        self.scenario(steps=[command_tool(after_allow=[{'op': 'text', 'text': 'never'}])])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        self.assertTrue(self.store.decide(ticket['id'], 'deny_and_stop').ok)
        final = self.finish(r)
        self.assertEqual(final['status'], 'failed')
        self.assertTrue(final['stopped'])
        self.assertEqual(final['error'], acp.DENY_STOPPED_ERROR)
        received = self.received()
        cancel_at = next(i for i, m in enumerate(received) if m.get('method') == 'session/cancel')
        answer_at = next(i for i, m in enumerate(received) if m.get('id') == 'p1' and 'method' not in m)
        self.assertLess(cancel_at, answer_at)  # ACP: cancel first, then answer pending requests "cancelled"
        self.assertEqual(received[answer_at]['result'], {'outcome': {'outcome': 'cancelled'}})
        snap = self.store.get(ticket['id'])
        self.assertEqual((snap['state'], snap['decision']), ('denied', 'deny_and_stop'))

    def test_a_long_pending_request_can_still_be_answered(self):
        self.scenario(steps=[command_tool(after_allow=[{'op': 'text', 'text': '45'}])])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        time.sleep(1.5)  # nothing times out on the board side while the ticket waits
        self.assertEqual(self.store.get(ticket['id'])['state'], 'pending')
        self.assertTrue(r.process.poll() is None)
        self.store.decide(ticket['id'], 'allow_once')
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertEqual(self.completed_texts, ['45'])

    def test_expiry_answers_the_agent_with_a_reject(self):
        now = [1000.0]
        self.store = approvals.ApprovalStore(clock=lambda: now[0], default_ttl=60)
        self.store.subscribe(self._on_event)
        self.scenario(steps=[command_tool(after_reject=[{'op': 'text', 'text': '超时被拒绝'}])])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        now[0] += 61
        self.assertEqual(self.store.sweep(), [ticket['id']])
        self.assertEqual(self.finish(r)['status'], 'completed')
        answer = next(m for m in self.responses() if m.get('id') == 'p1')
        self.assertEqual(answer['result']['outcome']['optionId'], 'deny')
        snap = self.store.get(ticket['id'])
        self.assertEqual((snap['state'], snap['message'], snap['delivery']), ('expired', amodel.REASON_EXPIRED, 'sent'))

    def test_allow_session_remembers_the_command_for_the_rest_of_the_session(self):
        cmd = 'python3 -c "print(1)"'
        self.scenario(steps=[command_tool('call_1', cmd), command_tool('call_2', cmd),
                             command_tool('call_3', 'rm -rf build'), {'op': 'text', 'text': 'done'}])
        r = self.runner('ask').start()
        first = self.wait_ticket()
        self.store.decide(first['id'], 'allow_session')
        second = self.wait_ticket()  # the different command is asked again
        self.assertEqual(second['detail']['command'], 'rm -rf build')
        self.store.decide(second['id'], 'allow_once')
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertEqual(len(self.store.list()), 2)
        self.assertEqual(r.auto_approvals[0]['cause'], 'session_rule')
        answers = {m['id']: m['result']['outcome'] for m in self.responses() if str(m.get('id')).startswith('p')}
        self.assertEqual(answers, {'p1': {'outcome': 'selected', 'optionId': 'allow'},
                                   'p2': {'outcome': 'selected', 'optionId': 'allow'},
                                   'p3': {'outcome': 'selected', 'optionId': 'allow'}})

    def test_native_allow_always_option_is_used_for_allow_session_when_offered(self):
        options = [{'optionId': 'once', 'kind': 'allow_once'}, {'optionId': 'always', 'kind': 'allow_always'},
                   {'optionId': 'no', 'kind': 'reject_once'}, {'optionId': 'never', 'kind': 'reject_always'}]
        self.scenario(steps=[command_tool(options=options)])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        self.store.decide(ticket['id'], 'allow_session')
        self.finish(r)
        answer = next(m for m in self.responses() if m.get('id') == 'p1')
        self.assertEqual(answer['result']['outcome']['optionId'], 'always')

    def test_without_a_reject_option_deny_is_not_offered_and_expiry_stops_the_turn(self):
        now = [0.0]
        self.store = approvals.ApprovalStore(clock=lambda: now[0], default_ttl=10)
        self.store.subscribe(self._on_event)
        self.scenario(steps=[command_tool(options=[{'optionId': 'ok', 'kind': 'allow_once'}])])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        self.assertNotIn('deny', ticket['options'])
        self.assertEqual(self.store.decide(ticket['id'], 'deny').code, 'not_offered')
        now[0] = 11
        self.store.sweep()
        final = self.finish(r)
        self.assertTrue(final['stopped'])
        self.assertEqual(self.store.get(ticket['id'])['decision'], 'deny_and_stop')
        self.assertTrue(self.received('session/cancel'))

    def test_host_withdrawal_supersedes_the_ticket(self):
        self.scenario(steps=[command_tool(withdraw=True), {'op': 'text', 'text': '工具被宿主撤回'}])
        r = self.runner('ask').start()
        self.assertEqual(self.finish(r)['status'], 'completed')
        tickets = self.store.list()
        self.assertEqual(len(tickets), 1)
        self.assertEqual((tickets[0]['state'], tickets[0]['state_reason']), ('superseded', amodel.REASON_WITHDRAWN))
        self.assertEqual(self.store.decide(tickets[0]['id'], 'allow_once').code, 'closed')


class AcpStopAndFailureTests(AcpRunnerTestBase):
    def test_interrupt_sends_session_cancel_and_supersedes_open_tickets(self):
        self.scenario(steps=[command_tool()])
        r = self.runner('ask').start()
        ticket = self.wait_ticket()
        t0 = time.monotonic()
        self.assertTrue(r.interrupt())
        final = self.finish(r)
        self.assertLess(time.monotonic() - t0, 3.0)
        self.assertEqual(final, {'status': 'failed', 'stopped': True, 'error': acp.STOPPED_ERROR})
        self.assertTrue(self.received('session/cancel'))
        snap = self.store.get(ticket['id'])
        self.assertEqual((snap['state'], snap['state_reason']), ('superseded', amodel.REASON_STOPPED))
        self.assertFalse(r.interrupt())  # already finished

    def test_interrupt_kills_the_process_group_when_the_agent_ignores_cancel(self):
        self.scenario(steps=[command_tool(ignore_cancel=True)])
        r = self.runner('ask', cancel_grace=0.5).start()
        self.wait_ticket()
        r.interrupt()
        final = self.finish(r, timeout=10)
        self.assertTrue(final['stopped'])
        self.assertIsNotNone(r.process.poll())

    def test_interrupt_before_the_prompt_kills_the_process(self):
        self.scenario(steps=[])
        r = self.runner('ask')
        r.interrupt()
        r.start()
        final = self.finish(r)
        self.assertTrue(final['stopped'])
        self.assertEqual(self.received('session/prompt'), [])

    def test_a_crash_while_waiting_cancels_the_ticket_and_reports_stderr(self):
        self.scenario(steps=[command_tool(crash_after_request=True)])
        r = self.runner('ask').start()
        final = self.finish(r)
        self.assertEqual(final['status'], 'failed')
        self.assertIn('fake agy died while waiting', final['error'])
        ticket = self.store.list()[0]
        self.assertEqual((ticket['state'], ticket['state_reason']), ('cancelled', acp.PROCESS_GONE_REASON))
        self.assertEqual(r.returncode, 5)

    def test_a_crash_mid_turn_without_stderr_reports_the_exit_code(self):
        self.scenario(steps=[{'op': 'text', 'text': 'half'}, {'op': 'crash', 'code': 7, 'stderr': ''}])
        r = self.runner('turbo', store=None).start()
        final = self.finish(r)
        self.assertEqual(final['status'], 'failed')
        self.assertIn('code 7', final['error'])
        self.assertEqual(self.completed_texts, [])

    def test_malformed_output_and_unsupported_agent_requests_do_not_break_the_turn(self):
        self.scenario(steps=[{'op': 'garbage', 'line': 'this is not json {'}, {'op': 'garbage', 'line': '[1, 2]'},
                             {'op': 'garbage', 'line': '{"jsonrpc": "2.0", "id": 999, "result": {}}'},
                             {'op': 'client_request', 'method': 'fs/read_text_file'},
                             {'op': 'text', 'text': '仍然完成'}])
        r = self.runner('turbo', store=None).start()
        final = self.finish(r)
        self.assertEqual(final['status'], 'completed')
        self.assertEqual(len(r.protocol_errors), 2)
        reply = next(m for m in self.responses() if m.get('id') == 'c1')
        self.assertEqual(reply['error']['code'], -32601)
        self.assertEqual(self.completed_texts, ['仍然完成'])

    def test_protocol_errors_on_prompt_and_unknown_stop_reasons_fail_the_turn(self):
        self.scenario(prompt_error='quota exhausted')
        r = self.runner('turbo', store=None).start()
        self.assertIn('quota exhausted', self.finish(r)['error'])

        self.done.clear()
        self.scenario(stop_reason='refusal', steps=[])
        r = self.runner('turbo', store=None).start()
        self.assertEqual(self.finish(r)['error'], '模型拒绝了这次请求')

    def test_a_refused_model_fails_the_turn_before_the_prompt(self):
        self.scenario(refuse_models=['gemini-9'])
        r = self.runner('turbo', store=None, model='gemini-9').start()
        self.assertIn('设置模型 gemini-9 失败', self.finish(r)['error'])
        self.assertEqual(self.received('session/prompt'), [])

    def test_mode_refusal_never_runs_looser_than_the_tier(self):
        self.scenario(refuse_modes=['default'], steps=[])
        r = self.runner('ask').start()
        self.assertIn('无法设置会话模式 default', self.finish(r)['error'])
        self.assertEqual(self.received('session/prompt'), [])

        self.done.clear()
        self.scenario(refuse_modes=['accept-edits'], steps=[{'op': 'text', 'text': 'ok'}])
        r = self.runner('auto_edit').start()
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertEqual((r.session_mode, r.mode_fallback), ('default', 'default'))

    def test_missing_cwd_fails_cleanly(self):
        self.scenario()
        r = self.runner('turbo', store=None, cwd=self.root / 'missing').start()
        self.assertIn('工作目录不存在', self.finish(r)['error'])
        self.assertIsNone(r.process)

    def test_unavailable_effort_is_noted_not_fatal(self):
        self.scenario(steps=[{'op': 'text', 'text': 'ok'}])
        r = self.runner('turbo', store=None, effort='xhigh').start()
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertFalse(r.effort_applied)
        self.assertEqual(self.received('session/set_config_option'), [])


class AcpResumeTests(AcpRunnerTestBase):
    TARGET = 'bbbb0000-1111-4222-8333-444444444444'

    def test_resume_uses_session_resume_and_keeps_the_bound_id(self):
        self.scenario(steps=[{'op': 'text', 'text': 'resumed'}])
        r = self.runner('turbo', store=None, target_native_id=self.TARGET, extra_dirs=[str(self.root / 'up')]).start()
        self.assertTrue(r.session_ready.is_set())
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertTrue(r.resumed)
        self.assertEqual(self.bound, [])  # the id was known from the start, as with CliTurnRunner
        resume = self.received('session/resume')[0]['params']
        self.assertEqual(resume['sessionId'], self.TARGET)
        self.assertEqual(resume['additionalDirectories'], [os.path.realpath(self.root / 'up')])
        self.assertEqual(self.received('session/new'), [])
        self.assertEqual(self.received('session/prompt')[0]['params']['sessionId'], self.TARGET)

    def test_resume_falls_back_to_load_then_to_a_new_session_with_the_handoff_prompt(self):
        self.scenario(resume_error='Resource not found', steps=[{'op': 'text', 'text': 'loaded'}])
        r = self.runner('turbo', store=None, target_native_id=self.TARGET).start()
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertTrue(r.resumed)
        self.assertEqual(len(self.received('session/load')), 1)

        self.done.clear()
        self.log.unlink()
        self.scenario(resume_error='Resource not found', load_error='Resource not found',
                      new_sid='cccc0000-1111-4222-8333-444444444444', steps=[{'op': 'text', 'text': 'new'}])
        r = self.runner('turbo', store=None, target_native_id=self.TARGET,
                        resume_fallback_prompt='【交接】之前的对话摘要……\n\n请运行一个命令').start()
        self.assertEqual(self.finish(r)['status'], 'completed')
        self.assertTrue(r.resume_failed)
        self.assertIn('Resource not found', r.resume_error)
        self.assertEqual(r.native_session_id, 'cccc0000-1111-4222-8333-444444444444')
        self.assertEqual(self.bound, ['cccc0000-1111-4222-8333-444444444444'])
        prompt = self.received('session/prompt')[0]['params']['prompt'][0]['text']
        self.assertTrue(prompt.startswith('【交接】'))

    def test_resume_failure_without_a_fallback_fails_with_the_reason(self):
        self.scenario(no_resume=True, no_load=True)
        r = self.runner('turbo', store=None, target_native_id=self.TARGET).start()
        final = self.finish(r)
        self.assertEqual(final['status'], 'failed')
        self.assertIn('无法通过 ACP 恢复这个 Antigravity 会话', final['error'])
        self.assertEqual(self.received('session/new'), [])

    def test_bind_external_native_id_follows_cli_runner_rules(self):
        self.scenario()
        r = self.runner('turbo', store=None)
        self.assertFalse(r.bind_external_native_id('not-a-uuid'))
        self.assertTrue(r.bind_external_native_id('DDDD0000-1111-4222-8333-444444444444'))
        self.assertEqual(r.native_session_id, 'dddd0000-1111-4222-8333-444444444444')
        self.assertFalse(r.bind_external_native_id('eeee0000-1111-4222-8333-444444444444'))


@unittest.skipUnless(os.environ.get('TATAI_REAL_HOST_TESTS') == '1',
                     'runs the real agy acp: opt in with TATAI_REAL_HOST_TESTS=1 outside `make test`')
class RealAgyAcpContractTests(unittest.TestCase):
    """Real-host check (agent-rules.md section 4); see tools/acp_real_check.py for the full script."""

    def test_real_agy_acp_initializes(self):
        import antigravity_launch
        agy = antigravity_launch.resolve_agy()
        self.assertTrue(agy, 'agy not found')
        import subprocess
        proc = subprocess.Popen([agy, 'acp'], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
                                start_new_session=True)
        try:
            proc.stdin.write(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {
                'protocolVersion': 1, 'clientCapabilities': {'fs': {'readTextFile': False, 'writeTextFile': False},
                                                             'terminal': False}}}) + '\n')
            proc.stdin.flush()
            reply = json.loads(proc.stdout.readline())
            self.assertIn('sessionCapabilities', reply['result']['agentCapabilities'])
        finally:
            proc.terminate()


if __name__ == '__main__':
    unittest.main()
